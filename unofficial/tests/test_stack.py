"""Cross-component tests for the independent host stack."""

import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from unofficial import moonraker, printer
from unofficial.__main__ import OBJECTS, check_job, main, prepare, summary
from unofficial.stack import verify

DEVICE = "/dev/serial/by-id/usb-Klipper_stm32f401xc_SYNTHETIC-if00"
PID = {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20}
TOOLS = {
    "T0": {"slot": "slot0", "material": "Private PLA"},
    "T1": {"slot": "slot15", "material": "PETG", "color": "#112233"},
}


@pytest.fixture
def calibrated(tmp_path):
    source = tmp_path / "measured"
    printer.render(
        source,
        stage="commission",
        part_fan="stock",
        x_offset=0,
        y_offset=0,
        z_offset=1,
        calibration={"extruder": PID, "heater_bed": PID},
    )
    return source


def test_slicer_preflight_uses_the_verified_box_order_offline(
    calibrated, tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(moonraker, "query", lambda *a, **kw: pytest.fail("network"))
    tools, stack = tmp_path / "tools.json", tmp_path / "combined"
    tools.write_text(json.dumps(TOOLS))
    devices = [DEVICE.replace("SYNTHETIC", f"SYNTHETIC{i}") for i in range(4)]
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plus4",
            "prepare",
            "--commission-from",
            str(calibrated),
            "--out",
            str(stack),
            "--operations",
            "--runout-guard",
            "--tools",
            str(tools),
            *(arg for device in devices for arg in ("--device", device)),
        ],
    )
    main()
    capsys.readouterr()
    tools.write_text("{}")  # independent of later edits to the slicer's inventory
    config = (stack / "box.cfg").read_text()
    assert "t1: slot15" in config and "[plus4_tools]" in config
    assert "Private" not in config and "112233" not in config and "plus4_box_drive" not in config
    layout = verify(stack)
    assert layout["tool_mapping"] == {"T0": "slot0", "T1": "slot15"}
    assert "plus4_tools" in OBJECTS
    assert "plus4_tools" in summary({}, layout=layout)["stack"]["missing"]
    for actual, matches in (
        (layout["tool_mapping"], True),
        ({"T0": "slot0", "T1": "slot1"}, False),
        ({"T0": "Private filament"}, False),
        (None, False),
    ):
        comparison = summary({"plus4_tools": {"mapping": actual}}, layout=layout)["stack"]
        assert comparison["tool_mapping_matches"] is matches
        assert not any(
            word in json.dumps(comparison) for word in ("Private", "SYNTHETIC", "112233")
        )

    job = tmp_path / "private.gcode"
    job.write_bytes(b";Private filename\r\nT0\r\nM600\r\nT1 ; Private\r\n")
    monkeypatch.setattr(
        sys, "argv", ["plus4", "check-job", "--stack", str(stack), "--gcode", str(job)]
    )
    main()
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert report["ok"] and report["initial_slot"] == "slot0" and report["m600_count"] == 1
    assert report["sequence"][-1] == {"line": 4, "command": "T1", "slot": "slot15"}
    assert not any(word in raw for word in ("Private", "SYNTHETIC", "112233", "private.gcode"))

    job.write_bytes(b"T0\nT2 ; Private\n")
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    raw = capsys.readouterr().out
    assert "Private" not in raw
    assert json.loads(raw)["issues"][0]["code"] == "unmapped_tool"
    (stack / "box.cfg").write_text(config.replace("slot15", "slot14"))
    with pytest.raises(ValueError, match="differ"):
        check_job(stack, job)


def test_pause_preview_does_not_suggest_a_lane_from_a_conflicting_map(tmp_path, calibrated):
    stack = tmp_path / "stack"
    prepare(
        stack,
        commission_from=calibrated,
        devices=[DEVICE],
        operations=True,
        runout_guard=True,
        tools={"T0": TOOLS["T0"], "T1": {"slot": "slot3", "material": "PETG"}},
    )
    layout = verify(stack)
    status = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "paused", "filename": "private.gcode"},
        "virtual_sdcard": {"is_active": False},
        "pause_resume": {"is_paused": True},
        "gcode_macro M600": {"pending": True},
        "plus4_box_guard": {"state": "armed", "slot": "slot0", "latched": False},
        "plus4_tools": {
            "mapping": {"T0": "slot0", "T1": "slot3"},
            "pending_tool": "T1",
            "pending_slot": "slot3",
        },
    }
    report = summary(status, layout=layout)
    assert report["screen_preview"]["17"]["pause_prompt_2_1_3"] == "Load T1 - Box 1D"
    assert "private" not in json.dumps(report)
    del status["print_stats"]["filename"]
    page = summary(status, layout=layout)["screen_preview"]["17"]
    # The paired profile clears both ETA and Z in addition to the prompt.
    assert page["fields"] == 0 and page["fields_2_1_3"] == 3
    status["plus4_tools"].update(mapping={"T0": "slot0", "T1": "slot2"}, pending_slot="slot2")
    report = summary(status, layout=layout)
    assert report["stack"]["tool_mapping_matches"] is False
    assert report["screen_preview"]["17"]["pause_prompt_2_1_3"] is None


def test_tool_maps_must_be_explicit_and_valid_before_staging(calibrated, tmp_path):
    out = tmp_path / "combined"
    for guard, tools in ((False, {"T0": TOOLS["T0"]}), (True, {}), (True, TOOLS)):
        with pytest.raises(ValueError):
            prepare(
                out,
                commission_from=calibrated,
                devices=[DEVICE],
                operations=True,
                runout_guard=guard,
                tools=tools,
            )
        assert not out.exists()


@pytest.fixture
def mapped_stack(tmp_path, calibrated):
    stack, job = tmp_path / "mapped", tmp_path / "private.gcode"
    prepare(
        stack,
        commission_from=calibrated,
        devices=[DEVICE],
        operations=True,
        runout_guard=True,
        indicators=True,
        tools={"T0": TOOLS["T0"], "T1": {"slot": "slot3", "material": "PETG"}},
    )
    job.write_bytes(b"T0\nT1\nT0\n; Private comment\n")
    status = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "standby", "filename": "private.gcode"},
        "virtual_sdcard": {"is_active": False},
        "pause_resume": {"is_paused": False},
        "gcode_macro M600": {"pending": False},
        "filament_switch_sensor filament": {"enabled": True, "filament_detected": True},
        "plus4_box box1": {
            "online": True,
            "path_occupied": True,
            "motion_mode": "polling",
            "auto_insert": False,
            "present": [True, False, False, True],
        },
        "plus4_box_guard": {"state": "armed", "slot": "slot0", "latched": False},
        "plus4_tools": {
            "mapping": {"T0": "slot0", "T1": "slot3"},
            "active_tool": "T0",
            "pending_tool": None,
            "pending_slot": None,
        },
    }
    return stack, job, status


def test_measured_motion_limit_follows_the_stack_and_live_guard(
    mapped_stack, calibrated, tmp_path, monkeypatch, capsys
):
    original, job, status = mapped_stack
    default = verify(original)
    assert default["motion_distance"] is None
    assert "motion_distance" not in (original / "box.cfg").read_text()
    assert summary(status, layout=default)["stack"]["motion_distance_matches"] is None
    tools, out, sample = tmp_path / "tools.json", tmp_path / "motion", tmp_path / "snapshot"
    tools.write_text(json.dumps({"T0": TOOLS["T0"], "T1": {"slot": "slot3", "material": "PETG"}}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plus4",
            "prepare",
            "--commission-from",
            str(calibrated),
            "--out",
            str(out),
            "--operations",
            "--device",
            DEVICE,
            "--runout-guard",
            "--motion-distance",
            "8.25",
            "--tools",
            str(tools),
        ],
    )
    main()
    capsys.readouterr()
    layout = verify(out)
    assert layout["motion_distance"] == 8.25
    config = (out / "box.cfg").read_text()
    assert config.count("motion_distance: 8.25") == 1
    guard = status["plus4_box_guard"]
    guard.update(motion_active=False, motion_advance=0.0, lost_slot=None)
    status["plus4_box box1"]["motion_edges"] = 12
    for value in (None, 8.5, True, "8.25", 8.25):
        if value is not None:
            guard["motion_distance"] = value
        sample.write_text(json.dumps(status))
        matches = value == 8.25
        assert summary(status, layout=layout)["stack"]["motion_distance_matches"] is matches
        result = check_job(out, job, snapshot=sample)
        assert result["ok"] is matches
        assert result["supply"]["reasons"] == ([] if matches else ["motion_distance_mismatch"])
        assert "private" not in json.dumps(result).lower()
    assert not check_job(original, job, snapshot=sample)["ok"]
    for obj, field, value, reason in (
        (guard, "motion_active", True, "guard_conflict"),
        (guard, "motion_advance", 7.5, "guard_conflict"),
        (guard, "motion_advance", False, "guard_conflict"),
        (guard, "lost_slot", "slot0", "guard_conflict"),
        (status["plus4_box box1"], "motion_edges", None, "path_unconfirmed"),
        (status["plus4_box box1"], "motion_edges", True, "path_unconfirmed"),
        (status["plus4_box box1"], "motion_edges", -1, "path_unconfirmed"),
    ):
        previous, obj[field] = obj[field], value
        sample.write_text(json.dumps(status))
        obj[field] = previous
        result = check_job(out, job, snapshot=sample)
        assert not result["ok"] and reason in result["supply"]["reasons"]
    (out / "box.cfg").write_text(config.replace("8.25", "8.5"))
    with pytest.raises(ValueError):
        verify(out)


@pytest.mark.parametrize("value", [True, -1, 0, float("nan"), float("inf"), "1"])
def test_motion_limit_validation_precedes_output(tmp_path, calibrated, value):
    out = tmp_path / "invalid"
    with pytest.raises(ValueError):
        prepare(
            out,
            commission_from=calibrated,
            devices=[DEVICE],
            operations=True,
            runout_guard=True,
            motion_distance=value,
        )
    assert not out.exists()


def test_motion_requires_guard_and_verified_metadata(tmp_path, calibrated):
    out = tmp_path / "guard"
    with pytest.raises(ValueError, match="guard"):
        prepare(
            out, commission_from=calibrated, devices=[DEVICE], operations=True, motion_distance=1
        )
    assert not out.exists()
    prepare(
        out,
        commission_from=calibrated,
        devices=[DEVICE],
        operations=True,
        runout_guard=True,
        motion_distance=1,
    )
    status = {"plus4_box_guard": {"motion_distance": True}}
    assert summary(status, layout=verify(out))["stack"]["motion_distance_matches"] is False
    manifest = out / "stack.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "motion_distance": True}))
    with pytest.raises(ValueError):
        verify(out)


def test_confirmed_stall_renders_only_the_physical_lane(mapped_stack):
    stack, _, status = mapped_stack
    status["print_stats"]["state"] = "paused"
    status["pause_resume"]["is_paused"] = True
    status["plus4_tools"]["active_tool"] = None
    status["plus4_box_guard"].update(
        slot=None,
        state="runout",
        latched=True,
        reason="motion_stall",
        lost_slot="slot0",
        motion_active=False,
        motion_distance=8.25,
        motion_advance=8.5,
    )
    report = summary(status, layout=verify(stack))
    assert report["stack"]["motion_distance_matches"] is False
    assert report["screen_preview"]["17"]["pause_prompt_2_1_3"] == "Check Box 1A motion"
    assert "private" not in json.dumps(report).lower()


def test_check_job_uses_verified_chamber_capability_and_fan_numbers(tmp_path, calibrated):
    active = tmp_path / "active"
    printer.render(
        active,
        stage="commission",
        part_fan="stock",
        x_offset=0,
        y_offset=0,
        z_offset=1,
        chamber=True,
        calibration={"extruder": PID, "heater_bed": PID, "heater_generic chamber": PID},
    )
    job = tmp_path / "private.gcode"
    for source in (calibrated, active):
        out = tmp_path / (source.name + "-ops")
        prepare(out, commission_from=source, operations=True)
        job.write_bytes(b"M106 P2 S128\nM141 S25 ; private\n")
        report = check_job(out, job)
        assert report["ok"] is (source == active)
        if source == calibrated:
            assert report["issues"][0]["code"] == "heater_target"
            assert report["issues"][0]["line"] == 2
            assert "private" not in json.dumps(report).lower()
        job.write_bytes(b"M106 P1 S100\n")
        assert check_job(out, job)["issues"][0]["code"] == "fan_target"


def test_stack_requires_installed_gate_and_explicit_indicators(mapped_stack, tmp_path, calibrated):
    stack, _, status = mapped_stack
    config = (stack / "box.cfg").read_text()
    layout = verify(stack)
    assert layout["indicators"] is True
    assert config.count("[plus4_box_indicators]") == 1 and "[plus4_job]" not in config
    assert (stack / "printer/operations.cfg").read_text().count("[plus4_job]") == 1
    assert "[output_pin " not in config and "plus4_box_drive" not in config
    expected = {"plus4_box_indicators", "plus4_job"}
    assert expected <= set(OBJECTS)
    assert expected <= set(summary(status, layout=layout)["stack"]["missing"])
    status.update(plus4_job={}, plus4_box_indicators={})
    assert not expected.intersection(summary(status, layout=layout)["stack"]["missing"])
    manifest = stack / "stack.json"
    manifest.write_bytes(
        manifest.read_bytes().replace(b'"indicators": true', b'"indicators": false')
    )
    with pytest.raises(ValueError):
        verify(stack)
    for indicators in (True, 1, "false"):
        with pytest.raises(ValueError):
            prepare(
                tmp_path / "bad",
                commission_from=calibrated,
                devices=[DEVICE],
                operations=True,
                indicators=indicators,
            )
    prepare(
        tmp_path / "dark",
        commission_from=calibrated,
        devices=[DEVICE],
        operations=True,
        runout_guard=True,
    )
    dark = verify(tmp_path / "dark")
    assert dark["indicators"] is False
    unexpected = summary(status, layout=dark)["stack"]["unexpected"]
    assert "plus4_box_indicators" in unexpected and "plus4_job" not in unexpected


def test_observation_is_explicit_and_distinct_from_an_enforced_limit(tmp_path, calibrated):
    settings = {
        "commission_from": calibrated,
        "devices": [DEVICE],
        "operations": True,
        "observe_motion": True,
    }
    out = tmp_path / "observed"
    for extra in (
        {},
        {"runout_guard": True, "motion_distance": 3},
        {"runout_guard": True, "observe_motion": 1},
    ):
        with pytest.raises(ValueError):
            prepare(out, **(settings | extra))
        assert not out.exists()
    prepare(out, runout_guard=True, **settings)
    layout = verify(out)
    assert layout["observe_motion"] and layout["motion_distance"] is None
    assert "observe_motion: True" in (out / "box.cfg").read_text()
    sample = {"samples": 3, "edges": 2, "multiple_edge_samples": 0, "max_advance": 1.0}
    valid = {"motion_distance": None, "motion_observation": sample}
    for observed, expected in (
        ({}, False),
        (valid, True),
        ({"motion_observation": {}}, False),
        (valid | {"motion_distance": 3}, False),
        (valid | {"motion_observation": sample | {"edges": True}}, False),
        (valid | {"motion_observation": sample | {"edges": 8}}, False),
        (valid | {"motion_observation": sample | {"max_advance": float("nan")}}, False),
        ({"motion_distance": 3}, False),
    ):
        report = summary({"plus4_box_guard": observed}, layout=layout)
        assert report["stack"]["motion_distance_matches"] is expected


def test_check_job_supply_cli_is_offline_by_default_and_redacts_file_data(
    mapped_stack, tmp_path, monkeypatch, capsys
):
    stack, job, status = mapped_stack
    path = tmp_path / "sample.json"
    args = ["plus4", "check-job", "--stack", str(stack), "--gcode", str(job)]
    monkeypatch.setattr(moonraker, "query", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setattr(sys, "argv", args)
    main()
    assert "supply" not in json.loads(capsys.readouterr().out)
    path.write_text(json.dumps({"result": {"status": status}}))
    monkeypatch.setattr(sys, "argv", [*args, "--snapshot", str(path)])
    main()
    raw = capsys.readouterr().out
    assert "private" not in raw.lower() and "SYNTHETIC" not in raw
    report = json.loads(raw)
    assert report["ok"] and report["supply"]["ok"]
    assert report["supply"]["source"] == "snapshot"
    assert report["supply"]["required_tools"] == ["T0", "T1"]
    status["plus4_box box1"]["present"][3] = False
    path.write_text(json.dumps(status))
    with pytest.raises(SystemExit) as exc:
        main()
    report = json.loads(capsys.readouterr().out)
    assert exc.value.code == 1 and not report["ok"]
    assert report["supply"]["missing_tools"] == ["T1"]
    assert report["supply"]["reasons"] == ["lane_unavailable"]


@pytest.mark.parametrize(
    "name,delta,reason",
    [
        ("print_stats", {"state": "printing"}, "printer_not_idle"),
        ("pause_resume", {"is_paused": 1}, "printer_not_idle"),
        ("virtual_sdcard", {"is_active": True}, "printer_not_idle"),
        ("gcode_macro M600", {"pending": True}, "printer_not_idle"),
        ("filament_switch_sensor filament", {"enabled": False}, "filament_unconfirmed"),
        ("plus4_box box1", {"auto_insert": True}, "path_unconfirmed"),
        ("plus4_box box1", {"path_occupied": False}, "path_unconfirmed"),
        ("plus4_box box1", {"present": [True, None, None, True]}, "path_unconfirmed"),
        ("plus4_box box2", {}, "box_layout_mismatch"),
        ("plus4_tools", {"mapping": {"T0": "slot1"}}, "mapping_mismatch"),
        ("plus4_box_guard", {"slot": []}, "guard_not_armed"),
        ("plus4_box_guard", {"pause_requested": True}, "guard_conflict"),
        ("plus4_box_guard", {"reason": "changed"}, "guard_conflict"),
    ],
)
def test_supply_check_rejects_inconsistent_snapshots(mapped_stack, name, delta, reason, tmp_path):
    stack, job, status = mapped_stack
    path = tmp_path / "sample.json"
    status.setdefault(name, {}).update(delta)
    path.write_text(json.dumps(status))
    report = check_job(stack, job, snapshot=path)
    assert not report["ok"] and reason in report["supply"]["reasons"]


@pytest.mark.parametrize("key", ["pending_slot", "pending_tool"])
def test_missing_tool_change_state_never_passes_a_supply_check(mapped_stack, tmp_path, key):
    stack, job, status = mapped_stack
    del status["plus4_tools"][key]
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(status))
    report = check_job(stack, job, snapshot=path)
    assert not report["ok"] and "tool_state_unknown" in report["supply"]["reasons"]


def test_live_supply_check_uses_one_filtered_query_and_only_after_verification(
    mapped_stack, monkeypatch
):
    stack, job, status = mapped_stack
    calls = []

    def get(url, route, timeout):
        calls.append((url, route))
        if route == "list":
            return {"objects": [*status, "configfile", "mcu"]}
        return {"eventtime": 42, "status": status}

    monkeypatch.setattr(moonraker, "_get", get)
    url = "http://printer.invalid"
    report = check_job(stack, job, url=url)
    assert report["ok"] and report["supply"]["source"] == "moonraker"
    assert len(calls) == 2 and calls[0] == (url, "list")
    assert calls[1][1].startswith("query?") and "plus4_tools" in calls[1][1]
    assert all(key not in calls[1][1] for key in ("configfile", "mcu", "private", "T0", "slot0"))
    (stack / "box.cfg").write_text("edited")
    with pytest.raises(ValueError):
        check_job(stack, job, url=url)
    assert len(calls) == 2


def test_combined_preview_hides_active_tool_on_mapping_drift(mapped_stack):
    stack, _, status = mapped_stack
    status["print_stats"]["state"] = "printing"
    status["virtual_sdcard"]["is_active"] = True
    result = summary(status, layout=verify(stack))
    assert "private" not in json.dumps(result)
    assert result["screen_preview"]["17"]["active_tool_2_1_3"] == "T0 Box 1A"
    status["plus4_tools"]["mapping"]["T1"] = "slot2"
    result = summary(status, layout=verify(stack))
    assert result["screen_preview"]["17"]["active_tool_2_1_3"] is None


def test_growing_job_fails_before_any_supply_query(mapped_stack, monkeypatch):
    stack, job, _ = mapped_stack
    original = printer.inspect_job

    def inspect_while_writing(lines, mapping, **options):
        with job.open("ab") as stream:
            stream.write(b"T2\n")
        return original(lines, mapping, **options)

    monkeypatch.setattr(printer, "inspect_job", inspect_while_writing)
    monkeypatch.setattr(moonraker, "query", lambda *a, **kw: pytest.fail("network"))
    with pytest.raises(ValueError, match="grew"):
        check_job(stack, job, url="http://printer.invalid")


def test_job_check_requires_operations_and_declared_tools(calibrated, tmp_path):
    stack, job = tmp_path / "combined", tmp_path / "manual.gcode"
    prepare(stack)
    with pytest.raises(ValueError, match="operations"):
        check_job(stack, job)
    stack = tmp_path / "operations"
    prepare(stack, commission_from=calibrated, operations=True)
    assert (
        "plus4_tools" in summary({"plus4_tools": {}}, layout=verify(stack))["stack"]["unexpected"]
    )
    job.write_bytes(b"M600\n")
    assert check_job(stack, job)["ok"]
    for raw in (b"T0\n", b"M600", b"M600\rT0\n"):
        job.write_bytes(raw)
        assert not check_job(stack, job)["ok"]
    for raw in (b"\xff\n", b";" + b"x" * 65536 + b"\n"):
        job.write_bytes(raw)
        with pytest.raises(ValueError):
            check_job(stack, job)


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
    assert {
        "virtual_sdcard",
        "print_stats",
        "gcode_macro M600",
        "plus4_box_guard",
        "plus4_job",
    } <= set(missing)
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


def test_retained_box_requires_explicit_diagnostics(tmp_path, calibrated, monkeypatch):
    stock = DEVICE.replace("stm32f401xc", "QIDI_BOX_V1_1.1.1")
    out = tmp_path / "diag"
    for opts in (
        {"devices": []},
        {"devices": [DEVICE]},
        {"devices": [stock, DEVICE]},
        {"air_test": True},
        {"reader_probe": True},
        {"commission_from": calibrated},
    ):
        with pytest.raises(ValueError):
            prepare(out, **({"devices": [stock], "environment": True, "retained_box": True} | opts))
        assert not out.exists()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plus4",
            "prepare",
            "--out",
            str(out),
            "--retained-box",
            "--device",
            stock,
            "--environment",
            "--probe",
            "beacon",
        ],
    )
    main()
    assert verify(out)["retained_box"]
    assert stock in (out / "box.cfg").read_text()
    manifest = out / "stack.json"
    data = json.loads(manifest.read_text())
    del data["retained_box"]
    manifest.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    with pytest.raises(ValueError):
        verify(out)
