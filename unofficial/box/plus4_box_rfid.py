"""FM17550 identity over standard Klipper SPI, or retained-MCU stationary tag reads."""

from __future__ import annotations

import re

from .plus4_box import DEVICE, require_idle
from .plus4_fm17550 import FIELD_OFF, StationaryReader

READ = "fm17550_read_card_cb oid=%c"
REPLY = "fm17550_read_card_return oid=%c status=%c data=%*s"


def version(spi):
    # Fudan FM17550 v1.0 §§3.2.4.8 and 4.2. Read only VersionReg.
    reply = spi.spi_transfer([0x80 | (0x37 << 1), 0])
    if not isinstance(reply, dict) or reply.get("oid") != spi.get_oid():
        raise ValueError("Unexpected SPI response")
    data = reply.get("response")
    if not isinstance(data, (bytes, bytearray)) or len(data) != 2:
        raise ValueError("Incomplete version response")
    if data[1] != 0xA1:
        raise ValueError(f"Unrecognized FM17550 version 0x{data[1]:02x}")
    return data[1]


def decode(oid, reply):
    """Return only the material and palette indices from a valid reply."""
    if not isinstance(reply, dict) or reply.get("oid") != oid or reply.get("status") != 1:
        raise ValueError("RFID reader did not report a tag")
    data = reply.get("data")
    if not isinstance(data, (bytes, bytearray)) or len(data) < 2:
        raise ValueError("Incomplete RFID response")
    if not 1 <= data[0] <= 99 or not 1 <= data[1] <= 24:
        raise ValueError("Unrecognized RFID material or palette index")
    return bytes(data)


class BoxReader:
    def __init__(self, config, bus):
        self.printer = config.get_printer()
        self.name = config.get_name().split()[-1]
        if not re.fullmatch("reader[1-8]", self.name):
            raise config.error("Expected reader1 through reader8")
        index = int(self.name[-1]) - 1
        self.box = f"box{index // 2 + 1}"
        expected_pin = f"mcu_{self.box}:PC{6 + index % 2}"
        if config.get("cs_pin") != expected_pin:
            raise config.error(f"{self.name} requires {expected_pin}")
        if config.get("spi_bus") != "spi2" or config.get("spi_software_sclk_pin", None):
            raise config.error("Box readers require SPI2")
        self.retained = config.getboolean("retained_protocol", False)
        self.native = config.getboolean("stationary_tags", False)
        if self.native:
            device = DEVICE.fullmatch(config.getsection("mcu mcu_" + self.box).get("serial"))
            if (
                self.retained
                or not device
                or device[1] != "stm32f401xc"
                or config.has_section("virtual_sdcard")
                or config.has_section("extruder")
                or config.get_prefix_sections("plus4_box_drive ")
                or config.get_prefix_sections("plus4_box_air ")
            ):
                raise config.error("Stationary tags require isolated independent diagnostics")
        speed = 5_000_000 if self.retained else 1_000_000
        self.spi = bus.MCU_SPI_from_config(config, 0, default_speed=speed)
        if self.retained:
            self.mcu = self.spi.get_mcu()
            self.oid = self.mcu.create_oid()
            self.mcu.register_config_callback(self.configure)
        self.query = None
        self.state = "idle"
        self.tag = None
        if self.native:
            self.spi.setup_shutdown_msg(list(FIELD_OFF))
            self.printer.lookup_object("gcode").register_mux_command(
                "PLUS_FOUR_BOX_TAG",
                "READER",
                self.name,
                self.read_tag,
                desc="Read one stationary standard spool tag",
            )
        self.printer.lookup_object("gcode").register_mux_command(
            "PLUS_FOUR_BOX_RFID" if self.retained else "PLUS_FOUR_BOX_READER_ID",
            "READER",
            self.name,
            self.scan,
            desc="Read a stationary tag" if self.retained else "Read the FM17550 version",
        )

    def configure(self):
        if self.mcu.try_lookup_command(READ) is None or not self.mcu.check_valid_response(REPLY):
            raise self.printer.config_error("Box MCU has no FM17550 read protocol. Disable RFID.")
        self.query = self.mcu.lookup_query_command(
            READ, REPLY, oid=self.oid, cq=self.spi.get_command_queue()
        )
        self.mcu.add_config_cmd(f"config_fm17550 oid={self.oid} spi_oid={self.spi.get_oid()}")
        self.mcu.add_config_cmd(f"query_fm17550 oid={self.oid} rest_ticks=0", on_restart=True)

    def sample(self):
        if self.retained:
            return decode(self.oid, self.query.send([self.oid], retry=False))
        return version(self.spi)

    def scan(self, gcmd):
        if self.state == "reading" or (self.retained and self.query is None):
            raise gcmd.error("RFID reader unavailable")
        require_idle(self.printer, self.box, gcmd)
        self.tag = None
        self.state = "reading"
        try:
            first = self.sample()
            require_idle(self.printer, self.box, gcmd)
            second = self.sample()
            if first != second:
                raise ValueError("RFID samples disagree")
            if not self.retained:
                self.state = "identified"
                gcmd.respond_info(f"{self.name} FM17550 version=0x{first:02x}")
                return
            self.tag = first[:2]
            self.state = "verified"
        except ValueError as exc:
            raise gcmd.error(str(exc)) from exc
        finally:
            if self.state == "reading":
                self.state = "failed"
        gcmd.respond_info(f"{self.name} material={first[0]} color={first[1]}")

    def read_tag(self, gcmd):
        if (
            set(gcmd.get_command_parameters()) != {"READER", "CONFIRM"}
            or gcmd.get("CONFIRM") != "STANDARD_SPOOL"
            or self.state == "reading"
        ):
            raise gcmd.error("Present one standard spool and confirm with CONFIRM=STANDARD_SPOOL")
        self.state, self.tag = "reading", None
        try:
            initial = require_idle(self.printer, self.box, gcmd)
            engine = StationaryReader(self.spi, self.printer.get_reactor())
            samples = []
            for _ in range(2):
                version(self.spi)
                samples.append(engine.sample())
                if initial != require_idle(self.printer, self.box, gcmd):
                    raise ValueError("Box inputs changed during scan")
            if samples[0] != samples[1]:
                raise ValueError("Stationary spool samples disagree")
            data = samples[0][1]
            if not 1 <= data[0] <= 99 or not 1 <= data[1] <= 24:
                raise ValueError("Unrecognized spool indices")
            self.tag = data[:3]
            self.observed = initial
            self.state = "verified"
        except ValueError as exc:
            raise gcmd.error(str(exc)) from exc
        finally:
            if self.state == "reading":
                self.state = "failed"
        gcmd.respond_info(f"{self.name} material={data[0]} color={data[1]} manufacturer={data[2]}")

    def get_status(self, eventtime):
        if self.native:
            if self.tag is not None:
                box = self.printer.lookup_object("plus4_box " + self.box, None)
                if box is None or box.get_status(eventtime) != self.observed:
                    self.state, self.tag = "idle", None
            return {
                "state": self.state,
                "stationary_tags": True,
                "version": 0xA1 if self.state in ("identified", "verified") else None,
                "material": self.tag[0] if self.tag else None,
                "color": self.tag[1] if self.tag else None,
                "manufacturer": self.tag[2] if self.tag else None,
            }
        if not self.retained:
            return {"state": self.state, "version": 0xA1 if self.state == "identified" else None}
        return {
            "state": self.state,
            "material": self.tag[0] if self.tag is not None else None,
            "color": self.tag[1] if self.tag is not None else None,
        }


def load_config_prefix(config):
    from . import bus

    return BoxReader(config, bus)
