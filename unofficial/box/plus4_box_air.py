"""Cold Box fan identification. No dryer heater or general output command."""

from .plus4_box import DEVICE, require_idle

FANS = {"A": "PA4", "B": "PA5", "BOARD": "PA6"}


class AirTest:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.box = config.get_name().split()[-1]
        if self.box not in ("box1", "box2", "box3", "box4"):
            raise config.error("Invalid Box for cold airflow test")
        mcu = "mcu_" + self.box
        device = DEVICE.fullmatch(config.getsection("mcu " + mcu).get("serial"))
        if (
            not device
            or device[1] != "stm32f401xc"
            or config.has_section("virtual_sdcard")
            or config.has_section("extruder")
            or config.has_section("heater_bed")
            or config.get_prefix_sections("plus4_box_drive ")
            or config.get_prefix_sections("heater_generic ")
            or not config.has_section("plus4_box " + self.box)
        ):
            raise config.error("Cold airflow tests require isolated independent diagnostics")
        pins = self.printer.lookup_object("pins")
        self.outputs = {}
        for name, pin in FANS.items():
            output = pins.setup_pin("digital_out", f"{mcu}:{pin}")
            output.setup_start_value(0, 0)
            output.setup_max_duration(2.0)
            self.outputs[name] = output
        self.until = 0.0
        self.last = None
        self.printer.lookup_object("gcode").register_mux_command(
            "PLUS_FOUR_BOX_AIR_TEST",
            "BOX",
            self.box,
            self.pulse,
            desc="Pulse one cold Box fan for one second",
        )

    def pulse(self, gcmd):
        if (
            set(gcmd.get_command_parameters()) != {"BOX", "FAN", "CONFIRM"}
            or gcmd.get("CONFIRM") != "COLD_EMPTY"
        ):
            raise gcmd.error("Expected BOX, FAN and CONFIRM=COLD_EMPTY")
        fan = gcmd.get("FAN")
        if fan not in FANS:
            raise gcmd.error("Expected FAN=A, B or BOARD")
        state = require_idle(self.printer, self.box, gcmd)
        if len(state["present"]) != 4 or any(bit is not False for bit in state["present"]):
            raise gcmd.error("Empty all four lanes first")
        now = self.printer.get_reactor().monotonic()
        if now < self.until:
            raise gcmd.error("Wait for the previous fan pulse to finish")
        for side in ("a", "b"):
            obj = self.printer.lookup_object(
                f"temperature_sensor heater_temp_{side}_{self.box}", None
            )
            temp = obj.get_status(now).get("temperature") if obj else None
            if type(temp) not in (int, float) or not 0 < temp < 35:
                raise gcmd.error("Both Box probes must report cold readings")
        output = self.outputs[fan]
        start = output.get_mcu().estimated_print_time(now) + 0.25
        self.until = now + 3.0
        # Schedule both transitions on the same MCU queue. A missing
        # second command trips the MCU duration limit independently.
        output.set_digital(start, 1)
        output.set_digital(start + 1.0, 0)
        self.last = fan
        gcmd.respond_info(f"{self.box} fan {fan} pulse queued. Verify airflow manually.")

    def get_status(self, eventtime):
        return {"last_requested": self.last, "cooldown": eventtime < self.until}


def load_config_prefix(config):
    return AirTest(config)
