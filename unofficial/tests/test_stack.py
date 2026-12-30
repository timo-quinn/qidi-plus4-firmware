"""Cross-component tests for the independent host stack."""

import json

import pytest

from unofficial import moonraker, printer
from unofficial.__main__ import OBJECTS, prepare, summary

DEVICE = "/dev/serial/by-id/usb-Klipper_stm32f401xc_SYNTHETIC-if00"


def test_prepare_is_observation_only_and_reuses_the_printer_profile(tmp_path):
    out = tmp_path / "config"
    prepare(out, probe="beacon", devices=[DEVICE], environment=True, reader_probe=True)
    printer.verify(out / "printer")
    assert (out / "printer.cfg").read_text().splitlines() == [
        "[include printer/printer.cfg]",
        "[print_stats]",
        "[include box.cfg]",
    ]
    assert "host: 127.0.0.1" in (out / "moonraker.conf").read_text()
    box = (out / "box.cfg").read_text()
    assert "[plus4_box box1]" in box and "[plus4_box_rfid reader2]" in box
    assert "i2c_bus: i2c3" in box and DEVICE in box
    all_cfg = box + (out / "printer/printer.cfg").read_text() + (out / "printer.cfg").read_text()
    for unsupported in ("[stepper_", "[heater_", "[output_pin", "[extruder]", "[plus4_box_drive"):
        assert unsupported not in all_cfg
    with pytest.raises(FileExistsError):
        prepare(out)
    assert (out / "box.cfg").read_text() == box


@pytest.mark.parametrize("reader_probe", [False, True])
def test_reader_diagnostics_supply_one_idle_state_without_printing(tmp_path, reader_probe):
    out = tmp_path / "config"
    devices = [DEVICE.replace("SYNTHETIC", f"SYNTHETIC{i}") for i in range(4)]
    prepare(out, devices=devices, reader_probe=reader_probe)
    config = "".join(path.read_text() for path in out.rglob("*.cfg"))
    assert config.count("[plus4_box_rfid ") == (8 if reader_probe else 0)
    assert config.count("[print_stats]") == (1 if reader_probe else 0)
    assert "[virtual_sdcard]" not in config


def test_combined_configuration_rejects_mixed_or_unassigned_hardware(tmp_path):
    out = tmp_path / "config"
    for options in (
        {"reader_probe": True},
        {"environment": True},
        {"devices": [DEVICE, DEVICE]},
        {"devices": [DEVICE.replace("stm32f401xc", "QIDI_BOX_V1_1.1.1")]},
        {"devices": ["/dev/ttyACM0"]},
        {"probe": "unknown"},
    ):
        with pytest.raises(ValueError):
            prepare(out, **options)
        assert not out.exists()


def test_snapshot_queries_only_supported_names_and_does_not_echo_private_data(monkeypatch):
    calls = []
    snapshot = {
        "webhooks": {"state": "ready"},
        "mcu U_1": {"mcu_version": "private serial"},
        "temperature_sensor hotend_probe": {"temperature": 31.25},
        "print_stats": {"filename": "private file.gcode", "state": "standby"},
        "configfile": {"settings": {"secret": "private token"}},
        "plus4_box box1": {"online": True, "present": [True, False, False, True]},
        "aht10 box1": {"temperature": 25.6, "humidity": 37.0},
    }

    def get(url, route, timeout):
        calls.append(route)
        return (
            {"objects": list(snapshot)}
            if route == "list"
            else {"status": snapshot, "eventtime": 123}
        )

    monkeypatch.setattr(moonraker, "_get", get)
    stamp, objects = moonraker.query_timed(OBJECTS)
    assert stamp == 123 and "configfile" not in objects
    assert (
        len(calls) == 2
        and calls[0] == "list"
        and "mcu%20U_1" in calls[1]
        and "configfile" not in calls[1]
    )
    result = summary(objects)
    assert result["box"]["box_count"] == 1 and result["box"]["slots"][0]["present"] is True
    assert result["screen_preview"]["135"]["fields"] == 2
    assert result["screen_preview"]["3"]["fields"] == 1
    assert not result["printer"]["ready"] and "private" not in json.dumps(result)


@pytest.mark.parametrize("stamp", [None, True, -1, float("nan"), float("inf"), "0"])
def test_snapshot_requires_monotonic_timestamp(monkeypatch, stamp):
    def get(*args):
        return {"objects": ["mcu"], "status": {"mcu": {}}, "eventtime": stamp}

    monkeypatch.setattr(moonraker, "_get", get)
    with pytest.raises(ValueError, match="event time"):
        moonraker.query(["mcu"])


@pytest.mark.parametrize(
    "url", ["file:///tmp", "http://who:secret@host/", "http://host/path", "http://host/?token=x"]
)
def test_unexpected_url_is_not_requested(url):
    with pytest.raises(ValueError):
        moonraker.query(["webhooks"], url=url)


def test_query_does_not_follow_redirects(monkeypatch):
    calls = []

    class Redirect:
        status = 302

        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, headers):
            calls.append((method, path))

        def getresponse(self):
            return self

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(moonraker.http.client, "HTTPConnection", Redirect)
    with pytest.raises(ValueError, match="302"):
        moonraker.query(OBJECTS)
    assert calls == [("GET", "/printer/objects/list"), "closed"]
