"""Synthetic Plus4 profile jobs, no vendor files or motion."""

import io

import pytest

from unofficial.handover import studio

START = """; generated for a simulated tool
PRINT_START BED=55 HOTEND=205 CHAMBER=0 EXTRUDER=0
SET_PRINT_STATS_INFO TOTAL_LAYER=3
M83
T0
M140 S55
M104 S205
G1 X12 Y15 E1 F700
"""
END = """DISABLE_BOX_HEATER
M141 S0
M140 S0
DISABLE_ALL_SENSOR
G1 E-3 F1800
G0 Z12.1 F600
UNLOAD_FILAMENT T=0
G0 Y290 F12000
G0 X90 Y290 F12000
G1 Z150 F600
M104 S0
; summary
"""
CHANGE = """TOOL_CHANGE_START F=0 T=1
DISABLE_ALL_SENSOR
G1 E-5 F150
CUT_FILAMENT T=0
MOVE_TO_TRASH
M400
M104 S220
M106 S0
M106 P2 S0
UNLOAD_T0
G92 E0
M83
G1 E2 F50
T1
SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220 WAIT=1
M400
M106 S60
; purge
G1 E1 F50
G1 E5.5 F100
G1 E-1 F1800
M104 S205
M400
M106 S255
G91
G1 X-5 F60
G1 X5 F60
G90
M109 S205
G92 E0
M400
CLEAR_FLUSH
CLEAR_OOZE
M400
M106 S0
TOOL_CHANGE_END
G1 Y305 F9000
ENABLE_ALL_SENSOR
"""
MULTI = START + CHANGE + "G1 X15 Y12 E1.4 F300\n" + END.replace("T=0", "T=1")


def convert(job, mode="start"):
    return "".join(studio.convert(io.StringIO(job), mode))


def test_single_external_spool():
    out = convert(START + END)
    assert "PRINT_START BED=55 HOTEND=205 CHAMBER=0\n" in out
    assert "T0\n" not in out and "DISABLE" not in out and "UNLOAD" not in out
    assert "G1 X12 Y15 E1 F700" in out and "G0 Z12.1 F600" in out
    assert out.strip().endswith("PRINT_END")
    assert "T0\n" in convert(START + END, "start-auto")


def test_exchange_is_one_native_selection_without_second_cut_or_purge():
    out = convert(MULTI, "start-auto")
    assert out.count("\nT0\n") == out.count("\nT1\n") == 1
    assert "G1 X15 Y12 E1.4 F300" in out
    assert all(
        code not in out
        for code in ("CUT_FILAMENT", "G1 E5.5", "G1 Y305", "S220", "DISABLE", "UNLOAD")
    )
    assert "M109 S205" in out


@pytest.mark.parametrize(
    "before,after",
    [
        ("EXTRUDER=0", "EXTRUDER=1"),
        ("T0\nM140", "T1\nM140"),
        ("F=0 T=1", "F=1 T=0"),
        ("CUT_FILAMENT T=0", "CUT_FILAMENT T=2"),
        ("T1\nSET_HEATER", "T2\nSET_HEATER"),
        ("M104 S205\nM400", "M104 S202\nM400"),
        ("G1 E5.5", "G1 X15 E5.5"),
        ("G1 E1 F50", "G28"),
        ("M83\nT0", "M82\nT0"),
        ("ENABLE_ALL_SENSOR", "CANCEL_PRINT"),
        ("UNLOAD_FILAMENT T=1", "UNLOAD_FILAMENT T=0"),
        ("M104 S0", ""),
        ("; summary", "G28"),
        ("G0 Z12.1 F600", "G0 Z12.1 F600\nG0 X32"),
    ],
)
def test_ambiguous_profile_is_never_translated(before, after):
    assert before in MULTI
    with pytest.raises(ValueError):
        convert(MULTI.replace(before, after), "start-auto")


def test_change_requires_automatic_profile():
    with pytest.raises(ValueError):
        convert(MULTI)


def test_long_cut_and_additional_flush_are_consumed():
    job = (
        MULTI.replace("G1 E-5 F150", "MOVE_TO_TRASH\nG1 E-5 F150\nM400")
        .replace("WAIT=1\nM400", "WAIT=1\nG1 E5 F150\nM400")
        .replace(
            "M104 S205\nM400",
            "M400\nM106 S255\nG91\nG1 X-5 F60\nG1 X5 F60\nG90\n"
            "CLEAR_FLUSH\nM400\nM106 S60\nG1 E1 F300\nG1 E4 F60\nG1 E-1 F1800\nM104 S205\nM400",
        )
    )
    assert convert(job, "start-auto") == convert(MULTI, "start-auto")


@pytest.mark.parametrize("tool", ["1", "2", "3"])
def test_studio_initial_extruder_must_match_first_selection(tool):
    job = (
        (START + END)
        .replace("EXTRUDER=0", "EXTRUDER=" + tool)
        .replace("\nT0\n", "\nT" + tool + "\n")
        .replace("T=0\nG0", "T=" + tool + "\nG0")
    )
    assert "\nT" + tool + "\n" in convert(job, "start-auto")
    with pytest.raises(ValueError):
        convert(job)


def test_studio_pause_is_native_pause_without_filament_confirmation():
    out = convert(START + "M0\n" + END)
    assert "\nPAUSE\n" in out and "M600" not in out
    for code in ("M0 S30", "M00", "M0 P1"):
        with pytest.raises(ValueError):
            convert(START + code + "\n" + END)


def test_only_bare_timelapse_markers_pass_through():
    for mode in ("start", "start-auto"):
        assert "\nTIMELAPSE_TAKE_FRAME\n" in convert(START + "TIMELAPSE_TAKE_FRAME\n" + END, mode)
        with pytest.raises(ValueError):
            convert(START + "TIMELAPSE_TAKE_FRAME PARK=1\n" + END, mode)
