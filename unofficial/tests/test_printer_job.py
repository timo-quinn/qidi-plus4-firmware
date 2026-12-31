"""Offline slicer preflight. No G-code dispatch or printer connections."""

import json

import pytest

from unofficial.printer import inspect_job

MAP = {"T0": "slot0", "T15": "slot15"}


def records(*lines):
    return (line + "\n" for line in lines)


def test_streamed_tool_sequence_preserves_repeated_requests_and_comments():
    lines = (
        "; private T7\n",
        "PRINT_START BED=60 HOTEND=210\r\n",
        " t15 ; old spool\n",
        "G1 E1 X4 ; M600",
        "T15",
        "M600; next spool",
        "T0",
        "M117 T8",
        "PRINT_END",
    )
    result = inspect_job((line if line.endswith("\n") else line + "\n" for line in lines), MAP)
    assert result["ok"] and not result["issues"] and result["lines"] == 9
    assert result["tool_counts"] == {"T15": 2, "T0": 1}
    assert result["initial_tool"] == "T15" and result["initial_slot"] == "slot15"
    assert result["m600_count"] == 1
    assert result["sequence"] == [
        {"line": 3, "command": "T15", "slot": "slot15"},
        {"line": 5, "command": "T15", "slot": "slot15"},
        {"line": 6, "command": "M600", "slot": None},
        {"line": 7, "command": "T0", "slot": "slot0"},
    ]
    assert "private" not in json.dumps(result)
    assert not result["sequence_truncated"] and not result["issues_truncated"]


def test_m600_does_not_require_a_tool_map_or_imply_a_lane():
    result = inspect_job(records("M600", "TEMPERATURE_WAIT SENSOR=extruder MINIMUM=200"), {})
    assert result["ok"] and result["m600_count"] == 1
    assert result["initial_tool"] is result["initial_slot"] is None
    assert not result["tool_counts"]
    result = inspect_job(records("T0", "T15"), {"T15": "slot3"})
    assert not result["ok"] and result["initial_tool"] == "T0" and result["initial_slot"] is None
    assert result["issues"][0]["code"] == "unmapped_tool"
    assert result["sequence"][-1]["slot"] == "slot3"


@pytest.mark.parametrize(
    "bad",
    [
        "T-1",
        "T16",
        "T255",
        "T01",
        "T0.1",
        "T0 P2",
        "T0X7",
        "T",
        "T 2",
        "M600 E5",
        "M600X30",
        "M600.1",
        "M600 ; abc\nT7",
        "T0\x00",
        "N10 T15*55",
        "N 13 T1",
        "N-1 M600",
        "N 20 M24",
        "N 25 SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=False",
        "M06 T1",
        "M0600",
        "SET_FILAMENT_SENSOR SENSOR=filament ENABLE=0",
        "SYNC_EXTRUDER_MOTION EXTRUDER=extruder MOTION_QUEUE=",
        "SET_EXTRUDER_ROTATION_DISTANCE EXTRUDER=extruder DISTANCE=12",
        "T0*17",
        "BOX_LOAD",
        "_BOX_MOVE_TO_CUTTER_AFTER_HOME",
        "MULTI_COLOR_SWAP",
        "QUERY_SAVE_VARIABLES",
        "SET_SAVE_VARIABLE",
        "USER_CONFIRM_CONTINUE",
        "TOOL_CHANGE_START",
        "SLOT_RFID_READ",
        "RELOAD_ALL",
        "INIT_MAPPING_VALUE",
        "E_UNLOAD",
        "CUT_FILAMENT",
        "LOAD_FILAMENT",
        "UNLOAD_FILAMENT",
        "M701",
        "M702",
        "M620 S1A",
        "M621 S1A",
        "M6 T1",
        "ACTIVATE_EXTRUDER EXTRUDER=extruder1",
        "MMU_CHANGE_TOOL TOOL=0",
        "PLUS_FOUR_BOX_ARM SLOT=slot0 CONFIRM=LOADED",
        "PLUS_FOUR_TOOL_CLEAR",
        "RESUME_BASE",
        "CANCEL_PRINT",
        "PLUS_FOUR_STOP CANCEL=1",
        "M23 new.gcode",
        "M24",
        "M25",
        "M26 S99",
        "SDCARD_RESET_FILE",
        "SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=False",
    ],
)
def test_incompatible_tool_syntax_or_unsupported_control_is_located_without_echoing(bad):
    result = inspect_job(records("; hidden", "G1 X10", bad + " ; private"), MAP)
    assert not result["ok"] and result["issue_count"] == 1
    assert result["issues"][0]["line"] == 3
    assert "private" not in json.dumps(result).lower()


@pytest.mark.parametrize(
    "mapping",
    [
        None,
        [],
        {"T0": "slot0", "T1": "slot0"},
        {"T16": "slot1"},
        {"T1": "slot16"},
        {"T1": True},
        {42: "slot1"},
        {"T0": "slot1\nprivate"},
    ],
)
def test_unverified_or_ambiguous_mappings_fail_before_reading(mapping):
    def lines():
        pytest.fail("Should not read G-code")
        yield ""

    with pytest.raises(ValueError):
        inspect_job(lines(), mapping)


def test_report_stays_bounded_and_counts_the_entire_stream():
    result = inspect_job(("T2\n" for _ in range(10000)), {})
    assert result["lines"] == result["issue_count"] == result["tool_counts"]["T2"] == 10000
    assert result["sequence_truncated"] and result["issues_truncated"]
    assert len(result["sequence"]) == len(result["issues"]) == 64


def test_empty_or_binary_files_cannot_appear_compatible():
    assert not inspect_job([], {})["ok"]
    assert not inspect_job(["; private\n", "   "], {})["ok"]
    assert not inspect_job(["G1\x00 X8"], {})["ok"]
    with pytest.raises(TypeError):
        inspect_job([b"T0"], {})
    with pytest.raises(TypeError):
        inspect_job("T0\nT2", {})


@pytest.mark.parametrize(
    "raw,code",
    [
        ("\ufeffT0\n", "invalid_line"),
        ("G1\rT0\n", "invalid_line"),
        ("; data\x00\n", "invalid_line"),
        ("M600", "unterminated_line"),
        ("T0 ; trailing comment", "unterminated_line"),
        ("PRINT_END", "unterminated_line"),
    ],
)
def test_virtual_sd_framing_errors(raw, code):
    assert inspect_job([raw], MAP)["issues"][0]["code"] == code


def test_crlf_tab_and_unterminated_comment_are_accepted():
    assert inspect_job(["\tt0\t; comment\r\n", "; tail"], MAP)["ok"]


def test_stream_cannot_replace_a_validated_slot():
    mapping = MAP.copy()

    def lines():
        mapping["T0"] = "private"
        yield "T0\n"

    report = inspect_job(lines(), mapping)
    assert report["initial_slot"] == "slot0" and "private" not in json.dumps(report)


def test_compatible_slicer_targets_and_native_defaults():
    lines = records(
        "PRINT_START BED=0 EXTRUDER_TEMP=175 CHAMBER=0",
        'print_start bed_temp="124.9" hotend=369.99 # ignored',
        "m104s215.5t0",
        "M109 T00 S 370",
        "M104 S0",
        "M140S125",
        "M190 S+60.",
        "m141s0",
        "M191 S0",
        "M106",
        "M106S255P0",
        "M106 P2 S.5",
        "M106 P3",
        "M107",
        "M107 P2",
        "M107 P3",
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=370",
        'set_heater_temperature target="1.25e2" heater=heater_bed',
        "SET_FAN_SPEED FAN=auxiliary_cooling_fan SPEED=1",
        "SET_FAN_SPEED FAN=chamber_circulation_fan SPEED=0",
        "M117 M104 S400 ; M109 S500",
    )
    report = inspect_job(lines, {})
    assert report["ok"] and not report["issues"] and not report["sequence"]


@pytest.mark.parametrize(
    "code",
    [
        "M141 S65",
        "m191s60",
        "PRINT_START BED_TEMP=60 HOTEND=215 CHAMBER_TEMP=40",
        "SET_HEATER_TEMPERATURE HEATER=chamber TARGET=0",
    ],
)
def test_chamber_must_be_present(code):
    assert inspect_job(records(code), {}, chamber=True)["ok"]
    assert inspect_job(records(code), {}, chamber=False)["issues"][0]["code"] == "heater_target"
    with pytest.raises(ValueError):
        inspect_job(records(code), {}, chamber=1)


@pytest.mark.parametrize(
    "bad",
    [
        "M104",
        "M109 R215",
        "M104 S-1",
        "m104s370.001",
        "M104 T1 S0",
        "M109 T15 S210",
        "M104 S205 T0.0",
        "M104 S220 S220",
        "M109S1e2",
        "M104 S 220*52",
        "M104 S=220",
        "M104 S220 \tS",
        "M0104 S220",
        "M 104 S220",
        "M104.5 S220",
        "M140 S0 T1",
        "M190 S125.5",
        "M190S60R70",
        "M141",
        "M141 S65.01",
        "M191 S-1",
        "M191 SNaN",
        "M191 S0.00001",
        "PRINT_START",
        "PRINT_START BED=40",
        "PRINT_START HOTEND=175",
        "PRINT_START BED=60 HOTEND=174.99",
        "PRINT_START BED=60 HOTEND=370",
        "PRINT_START BED=125 HOTEND=180",
        "PRINT_START BED=60 HOTEND=220 CHAMBER=66",
        "PRINT_START BED=60 HOTEND=220 CHAMBER=0 CHAMBER_TEMP=0",
        "PRINT_START BED_TEMP=60 BED=70 HOTEND=220",
        "PRINT_START BED=60 HOTEND=220 EXTRUDER_TEMP=240",
        "PRINT_START BED=60 HOTEND=220 hotend=220",
        "PRINT_START BED=60 HOTEND=220 EXTRUDER1_TEMP=210",
        "PRINT_START BED=60 HOTEND=220 CHAMBER_TEMP=nan",
        "PRINT_START BED=60 HOTEND=1e500",
        "PRINT_START BED=1e-5 HOTEND=220",
        'PRINT_START "BED=60" HOTEND=215',
        'PRINT_START BED=60 HOTEND="210',
        "PRINT_START BED=60 HOTEND=220 PRIVATE",
        "SET_HEATER_TEMPERATURE HEATER=EXTRUDER TARGET=210",
        'SET_HEATER_TEMPERATURE "HEATER=extruder" TARGET=0',
        "SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=0",
        "SET_HEATER_TEMPERATURE HEATER=chamber TARGET=1",
        "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=126",
        "SET_HEATER_TEMPERATURE HEATER=extruder",
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=700 TARGET=0",
        "SET_HEATER_TEMPERATURE HEATER=private TARGET=90",
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=inf",
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=NaN",
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220 S=300",
    ],
)
def test_malformed_or_unavailable_heater_targets_are_sanitized(bad):
    result = inspect_job(records("G1 X0", bad + " ; private"), MAP, chamber=True)
    assert result["issue_count"] == 1
    issue = result["issues"][0]
    assert issue["line"] == 2 and issue["code"] == "heater_target"
    assert "private" not in json.dumps(result).lower()
    if "HEATER=chamber" in bad:
        assert "M141" in issue["message"]


@pytest.mark.parametrize(
    "bad",
    [
        "M106 P1",
        "M106 S256",
        "M106 S-1",
        "M106 P0 S",
        "M106 SNaN",
        "M106 P0 S0.00001",
        "m106 p2 s255p0",
        "M106 P02",
        "M107 P0.0",
        "M107 P1",
        "M107 P3 S0",
        "M106 T1",
        "SET_FAN_SPEED FAN=private SPEED=1",
        'SET_FAN_SPEED "FAN=auxiliary_cooling_fan" SPEED=1',
        "SET_FAN_SPEED FAN=auxiliary_cooling_fan SPEED=1.01",
        "SET_FAN_SPEED FAN=auxiliary_cooling_fan TEMPLATE=private",
        "SET_FAN_SPEED FAN=chamber_circulation_fan SPEED=0 speed=1",
    ],
)
def test_incompatible_fan_requests(bad):
    result = inspect_job(records(bad), {})
    assert not result["ok"] and result["issues"][0]["code"] == "fan_target"
    assert "private" not in json.dumps(result).lower()


@pytest.mark.parametrize("bad", ["START_PRINT BED=60 HOTEND=200", "M99106S255", "M99107"])
def test_undeclared_or_private_controls_are_refused(bad):
    assert inspect_job(records(bad), {})["issues"][0]["code"] == "unsupported_command"


@pytest.mark.parametrize(
    "line", ["M220 S0", "M221 S-1", "M221 SNaN", "M220 S5 S7", "M221 D0", "M220 S100 P1"]
)
def test_preflight_rejects_invalid_speed_and_flow(line):
    report = inspect_job(records("M220 S90", "M221 S100.0", line), {})
    assert not report["ok"] and report["issue_count"] == 1
    assert report["issues"][0]["line"] == 3 and report["issues"][0]["code"] == "print_factor"
