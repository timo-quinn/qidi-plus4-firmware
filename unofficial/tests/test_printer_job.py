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
