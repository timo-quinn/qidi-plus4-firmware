"""Cross-component tests for the independent host stack."""

import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from unofficial import moonraker, printer
from unofficial.__main__ import OBJECTS, main, prepare, summary
from unofficial.stack import verify

DEVICE = "/dev/serial/by-id/usb-Klipper_stm32f401xc_SYNTHETIC-if00"
PID = {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20}


def commission(folder, fan="pb4"):
    printer.render(
        folder, stage="commission", probe="stock", x_offset=0, y_offset=0, z_offset=1, part_fan=fan
    )


def test_combine_commissioned_printer_with_boxes_without_enabling_operations(tmp_path):
    source, out = tmp_path / "measured", tmp_path / "stack"
    commission(source)
    devices = [DEVICE.replace("SYNTHETIC", f"SYNTHETIC{i}") for i in range(4)]
    prepare(out, commission_from=source, devices=devices, environment=True, reader_probe=True)
    info = verify(out)
    assert info["stage"] == "commission" and info["part_fan"] == "pb4"
    assert info["boxes"] == 4 and info["reader_probe"] and info["environment"]
    assert "SYNTHETIC" not in json.dumps(info)
    for file in source.iterdir():
        assert (out / "printer" / file.name).read_bytes() == file.read_bytes()
    assert "operations" not in (out / "printer.cfg").read_text()
    assert "# [include operations.cfg]" in (out / "printer/printer.cfg").read_text()
    assert "plus4_box_drive" not in (out / "box.cfg").read_text()
    assert "output_pin" not in (out / "box.cfg").read_text()
    assert (out / "printer.cfg").read_text().count("[print_stats]") == 1


def test_operations_and_runout_guard_are_explicit_and_checked(tmp_path, monkeypatch, capsys):
    source, out = tmp_path / "commission", tmp_path / "combined"
    printer.render(
        source,
        stage="commission",
        part_fan="stock",
        x_offset=0,
        y_offset=0,
        z_offset=1,
        calibration={"extruder": PID, "heater_bed": PID},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plus4",
            "prepare",
            "--out",
            str(out),
            "--commission-from",
            str(source),
            "--device",
            DEVICE,
            "--reader-probe",
            "--operations",
            "--runout-guard",
        ],
    )
    main()
    assert "SYNTHETIC" not in capsys.readouterr().out
    layout = verify(out)
    assert layout["operations"] and layout["runout_guard"]
    assert (out / "printer.cfg").read_text().splitlines() == [
        "[include printer/printer.cfg]",
        "[include printer/operations.cfg]",
        "[include box.cfg]",
    ]
    boxes = (out / "box.cfg").read_text()
    assert boxes.count("[plus4_box_guard]") == 1 and "plus4_box_drive" not in boxes
    missing = summary({}, layout=layout)["stack"]["missing"]
    assert {"virtual_sdcard", "print_stats", "gcode_macro M600", "plus4_box_guard"} <= set(missing)
    assert "plus4_box_guard" in OBJECTS and "gcode_macro M600" in OBJECTS
    manifest = out / "stack.json"
    manifest.write_bytes(
        manifest.read_bytes().replace(b'"operations": true', b'"operations": false')
    )
    with pytest.raises(ValueError):
        verify(out)


def test_operations_reject_incomplete_profiles_without_creating_directories(tmp_path):
    source, out = tmp_path / "commission", tmp_path / "combined"
    commission(source)
    for options in (
        {"operations": True},
        {"operations": "false"},
        {"commission_from": source, "operations": True},
        {"commission_from": source, "runout_guard": True, "devices": [DEVICE]},
        {"commission_from": source, "runout_guard": True, "operations": True},
    ):
        with pytest.raises(ValueError):
            prepare(out, **options)
        assert not out.exists()


def test_operations_without_box_never_require_one(tmp_path):
    source, out = tmp_path / "commission", tmp_path / "combined"
    printer.render(
        source,
        stage="commission",
        part_fan="pb4",
        x_offset=0,
        y_offset=0,
        z_offset=1,
        calibration={"extruder": PID, "heater_bed": PID},
    )
    prepare(out, commission_from=source, operations=True)
    layout = verify(out)
    assert layout["operations"] and not layout["runout_guard"]
    assert not (out / "box.cfg").exists()
    assert (
        "plus4_box_guard" in summary({"plus4_box_guard": {}}, layout=layout)["stack"]["unexpected"]
    )
    with pytest.raises(ValueError):
        prepare(tmp_path / "bad", commission_from=source, operations=True, runout_guard=True)


def test_refuse_edited_or_wrong_stage_printer_before_staging(tmp_path):
    source, out = tmp_path / "profile", tmp_path / "stack"
    printer.render(source)
    with pytest.raises(ValueError):
        prepare(out, commission_from=source)
    other = tmp_path / "other"
    commission(other)
    with pytest.raises(ValueError):
        prepare(out, commission_from=other, probe="beacon")
    (other / "printer.cfg").write_text("[include operations.cfg]")
    with pytest.raises(ValueError):
        prepare(out, commission_from=other)
    assert not out.exists()


def test_prepare_rejects_destination_inside_source(tmp_path):
    measured = tmp_path / "profile"
    commission(measured)
    with pytest.raises(ValueError, match="outside"):
        prepare(measured / "nested" / "stack", commission_from=measured)
    printer.verify(measured)


@pytest.mark.parametrize("entry", [".", "printer", "box.cfg", "printer/printer.cfg"])
def test_stack_rejects_windows_reparse_points(tmp_path, monkeypatch, entry):
    out = tmp_path / "stack"
    prepare(out, devices=[DEVICE])
    original = Path.lstat

    def lstat(path):
        if path == out / entry:
            return SimpleNamespace(
                st_mode=original(path).st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError):
        verify(out)


def test_beacon_stack_does_not_expose_its_device_or_calibration(tmp_path):
    source, out = tmp_path / "beacon", tmp_path / "stack"
    printer.render(
        source,
        stage="commission",
        probe="beacon",
        part_fan="pb4",
        x_offset=1,
        y_offset=-1,
        beacon_serial="/dev/serial/by-id/usb-Beacon_PRIVATE-if00",
        calibration={"input_shaper": {"shaper_type_x": "mzv", "shaper_freq_x": 42.5}},
    )
    prepare(out, commission_from=source)
    telemetry = {"beacon": {}, "probe": {}, "temperature_sensor beacon_coil": {}}
    result = summary(telemetry, layout=verify(out))["stack"]
    assert result["probe"] == "beacon" and not result["unexpected"]
    assert "gcode_button contact_input" not in result["missing"]
    assert "PRIVATE" not in json.dumps(result) and "42.5" not in json.dumps(result)


def test_status_marks_foreign_devices_in_diagnostics(tmp_path):
    out = tmp_path / "diagnostics"
    prepare(out)
    extra = {
        "tmc2209 stepper_z",
        "heater_fan chamber_heater_fan",
        "hall_filament_width_sensor",
        "box_stepper slot0",
        "filament_motion_sensor box_motion_sensor",
    }
    report = summary({key: {} for key in extra}, layout=verify(out))
    assert report["stack"]["unexpected"] == sorted(extra)


@pytest.mark.parametrize(
    "path",
    ["printer.cfg", "printer/printer.cfg", "moonraker.conf", "box.cfg", "stack.json", "extra.cfg"],
)
def test_verify_rejects_whole_stack_drift(tmp_path, path):
    out = tmp_path / "stack"
    prepare(out, devices=[DEVICE])
    assert verify(out)["stage"] == "diagnostics"
    (out / path).write_text("{}")
    with pytest.raises(ValueError):
        verify(out)


def test_stack_records_exact_printer_profile_even_if_replacement_is_valid(tmp_path):
    source, out = tmp_path / "profile", tmp_path / "stack"
    commission(source)
    prepare(out, commission_from=source)
    (out / "printer").rename(tmp_path / "first")
    commission(out / "printer", "stock")
    with pytest.raises(ValueError):
        verify(out)


def test_verify_cli_is_offline_and_redacts_devices(tmp_path, capsys, monkeypatch):
    out = tmp_path / "stack"
    monkeypatch.setattr(moonraker, "query", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setattr(sys, "argv", ["plus4", "prepare", "--out", str(out), "--device", DEVICE])
    main()
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["plus4", "verify", "--out", str(out)])
    main()
    output = capsys.readouterr().out
    assert json.loads(output)["boxes"] == 1 and "SYNTHETIC" not in output


def test_status_compares_the_staged_hardware_and_each_drying_page(tmp_path, capsys, monkeypatch):
    out = tmp_path / "stack"
    prepare(out, devices=[DEVICE, DEVICE.replace("SYNTHETIC", "OTHER")], environment=True)
    sample = {
        "webhooks": {"state": "ready"},
        "mcu mcu_box1": {
            "mcu_constants": {"MCU": "stm32f401xc", "CLOCK_FREQ": 84000000, "SERIAL_BAUD": 500000}
        },
        "plus4_box box1": {"online": True, "present": [False] * 4},
        "plus4_box box2": {"online": True, "present": [True] * 4},
        "aht10 box2": {"humidity": 33, "temperature": 25},
        "extruder": {"temperature": 25, "target": 0},
        "plus4_box box4": {"online": False},
    }
    path = tmp_path / "test.json"
    path.write_text(json.dumps({"result": {"status": sample}}))
    monkeypatch.setattr(
        sys, "argv", ["plus4", "status", "--stack", str(out), "--snapshot", str(path)]
    )
    main()
    output = capsys.readouterr().out
    assert "SYNTHETIC" not in output
    report = json.loads(output)
    assert report["screen_preview"]["135"]["fields_by_box"] == {"1": 0, "2": 2}
    assert "mcu mcu_box1" in OBJECTS
    assert "mcu mcu_box1" in report["stack"]["controller_mismatch"]
    assert "mcu mcu_box2" in report["stack"]["missing"]
    assert "extruder" in report["stack"]["unexpected"]
    assert "plus4_box box4" in report["stack"]["unexpected"]


def test_status_checks_stack_before_network_request(tmp_path, monkeypatch):
    prepare(tmp_path / "stack")
    (tmp_path / "stack" / "box.cfg").write_text("unexpected")
    monkeypatch.setattr(moonraker, "query", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setattr(sys, "argv", ["plus4", "status", "--stack", str(tmp_path / "stack")])
    with pytest.raises(SystemExit):
        main()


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
