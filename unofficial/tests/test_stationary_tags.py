"""Script the FM17550 registers only. No serial connection or real spool data."""

from types import SimpleNamespace

import pytest

from unofficial import stack
from unofficial.box import status_report
from unofficial.box.plus4_box_rfid import BoxReader
from unofficial.tests import test_box_klipper
from unofficial.tests.test_box_klipper import Command

bench = test_box_klipper.bench

DEVICE = "/dev/serial/by-id/usb-Klipper_stm32f401xc_DEMO-if00"


class Chip:
    def __init__(self, fault=None):
        self.fault = fault
        self.pending = bytearray()
        self.regs = {0x37: 0xA1}
        self.frames = []

    def get_oid(self):
        return 17

    def setup_shutdown_msg(self, values):
        assert values == [0x28, 0x80]

    def spi_send(self, values):
        address, value = values
        reg = address >> 1
        self.regs[reg] = value
        if reg == 1 and value == 15:
            self.regs[1] = 0
        if reg == 10:
            assert value == 128
            self.pending.clear()
        if reg == 9:
            self.pending.append(value)
        if (reg, value) == (1, 14):
            assert self.pending == bytes.fromhex("60 04 ff ff ff ff ff ff 01 02 03 04")
            self.regs[4] = 16
            self.regs[8] = 0 if self.fault == "auth" else 8
            self.pending.clear()
        if reg == 13 and value & 128:
            assert self.regs[1] == 12
            assert self.regs[20] == 131
            req = self.pending.hex()
            assert value == (135 if req == "26" else 128)
            self.frames.append(req)
            responses = {
                "26": "0400",
                "9320": "0102030404",
                "937001020304048e25": "08b6dd",
                "300426ee": "011801" + "00" * 13 + "5b4a",
            }
            self.pending = bytearray.fromhex(responses[req])
            self.regs[4] = 0 if self.fault == "timeout" else 32
            self.regs[6] = 8 if self.fault == "collision" else 0
            self.regs[12] = int(self.fault == "partial")
            if self.fault == "crc" and req == "300426ee":
                self.pending[-1] ^= 1
            if self.fault == "identity" and req == "9320":
                self.pending[0] ^= 1
            if self.fault == "short":
                self.pending.pop()

    def spi_transfer(self, request):
        addr, dummy = request
        assert addr & 128 and not dummy
        reg = (addr & 127) >> 1
        if reg == 9:
            val = self.pending.pop(0)
        elif reg == 10:
            val = len(self.pending)
        else:
            val = self.regs[reg]
        return {"oid": 17, "response": bytes([0, val])}


def native(b, fault=None):
    b.events["klippy:ready"]()
    b.sample(0, 62)
    b.printer.get_reactor = lambda: SimpleNamespace(
        monotonic=lambda: b.clock.now, pause=lambda t: setattr(b.clock, "now", t)
    )
    cfg = SimpleNamespace(
        get_printer=lambda: b.printer,
        error=ValueError,
        get_name=lambda: "plus4_box_rfid reader1",
        get={"cs_pin": "mcu_box1:PC6", "spi_bus": "spi2"}.get,
        getboolean={"stationary_tags": True}.get,
        getsection=lambda _: {"serial": DEVICE},
        has_section=lambda _: False,
        get_prefix_sections=lambda _: [],
    )
    chip = Chip(fault)
    reader = BoxReader(cfg, SimpleNamespace(MCU_SPI_from_config=lambda *a, **kw: chip))
    return reader, chip, b.commands["PLUS_FOUR_BOX_TAG", "READER", "reader1"]


@pytest.mark.parametrize(
    "fault", ["collision", "partial", "crc", "identity", "timeout", "short", "auth"]
)
def test_reader_fails_closed_and_deenergizes(bench, fault):
    reader, chip, scan = native(bench, fault)
    with pytest.raises(ValueError):
        scan(Command(READER="reader1", CONFIRM="STANDARD_SPOOL"))
    assert chip.regs[20] == 128 and chip.regs[1] == 0 and chip.regs[8] == 0
    assert not chip.pending and reader.get_status(0)["state"] == "failed"
    assert reader.tag is None


def test_stationary_reader_is_explicit_and_invalidates_on_change(bench):
    reader, chip, scan = native(bench)
    for args in ({}, {"CONFIRM": "STANDARD_SPOOL", "BLOCK": "4"}):
        with pytest.raises(ValueError):
            scan(Command(READER="reader1", **args))
    cmd = Command(READER="reader1", CONFIRM="STANDARD_SPOOL")
    bench.states["print_stats"] = "printing"
    with pytest.raises(ValueError):
        scan(cmd)
    assert not chip.frames
    bench.states["print_stats"] = "standby"
    scan(cmd)
    assert chip.frames == ["26", "9320", "937001020304048e25", "300426ee"] * 2
    assert chip.regs[20] == 128 and len(cmd.responses) == 1
    data = reader.get_status(11)
    assert data == {
        "state": "verified",
        "version": 161,
        "stationary_tags": True,
        "material": 1,
        "color": 24,
        "manufacturer": 1,
    }
    result = status_report(
        {"plus4_box_rfid reader1": data, "plus4_box box1": bench.box.get_status(11)}
    )
    assert result["boxes"][0]["readers"][0]["manufacturer"] == 1
    bench.sample(11, 63)
    bench.sample(12, 62)
    assert reader.get_status(13)["material"] is None


@pytest.mark.parametrize("change", ["tag", "material", "switch"])
def test_different_identity_or_unchanged_final_switch_cannot_validate(bench, monkeypatch, change):
    reader, chip, scan = native(bench)

    def sample(engine):
        first = not chip.frames
        chip.frames.append("sample")
        if change == "switch":
            bench.sample(1, 63)
            bench.sample(2, 62)
        return (
            b"first" if first or change != "tag" else b"second",
            bytes([1 if first or change != "material" else 2, 3, 1]) + bytes(13),
        )

    monkeypatch.setattr("unofficial.box.plus4_fm17550.StationaryReader.sample", sample)
    with pytest.raises(ValueError, match="changed|disagree"):
        scan(Command(READER="reader1", CONFIRM="STANDARD_SPOOL"))
    assert reader.get_status(12)["state"] == "failed" and reader.tag is None


def test_new_mode_requires_an_explicit_isolated_profile(tmp_path):
    out = tmp_path / "diag"
    for options in ({}, {"reader_probe": True, "environment": True, "air_test": True}):
        with pytest.raises(ValueError):
            stack.prepare(out, devices=[DEVICE], stationary_tags=True, **options)
    stack.prepare(out, devices=[DEVICE], reader_probe=True, stationary_tags=True)
    assert stack.verify(out)["stationary_tags"]
    assert (out / "box.cfg").read_text().count("stationary_tags: True") == 2
