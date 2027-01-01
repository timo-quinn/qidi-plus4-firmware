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
    assert "\nM400\nPAUSE\n" in out and "M600" not in out
    for code in ("M0 S30", "M00", "M0 P1"):
        with pytest.raises(ValueError):
            convert(START + code + "\n" + END)


def test_only_bare_timelapse_markers_pass_through():
    for mode in ("start", "start-auto"):
        assert "\nTIMELAPSE_TAKE_FRAME\n" in convert(START + "TIMELAPSE_TAKE_FRAME\n" + END, mode)
        with pytest.raises(ValueError):
            convert(START + "TIMELAPSE_TAKE_FRAME PARK=1\n" + END, mode)


DEFINITION = (
    "EXCLUDE_OBJECT_DEFINE NAME=Lid_id_0_copy_0 CENTER=11.5,12 POLYGON=[[10,9],[13,9],[12,15]]\n"
)
PREFIX = (
    DEFINITION + "M73 P0 R14\nM73 C4\nM106 S0\nM106 P2 S0\nDISABLE_BOX_HEATER\nBOX_TEMP_SET VT0=0\n"
)
LATE = START.replace("T0\nM140 S55\nM104 S205\n", "M140 S55\nM104 S205\nM141 S0\nG4 P3000\nT0\n")
SHORT_END = END.replace("X90 Y290", "X90")


def test_generated_studio_prologue_and_progress_inside_shutdown():
    job = (PREFIX + START + "M73 P57 R6\nG1 X42 E1\n" + END).replace(
        "G0 Z12.1 F600\n", "G0 Z12.1 F600\nM73 P99 R0\n"
    ) + "M141 S0\nM73 P100 R0\nM73 Q100 S0\n"
    out = convert(job, "start-auto")
    assert out.startswith("PRINT_START BED=55 HOTEND=205 CHAMBER=0\n")
    assert out.index("T0\n") < out.index(DEFINITION) < out.index("G1 X12")
    assert "M106 S0\nM106 P2 S0\n" in out
    assert "M73 P0 R14\n" in out and "M73 P57 R6\nG1 X42" in out
    assert out.endswith("M73 P100 R0\nPRINT_END\n")
    assert "BOX_" not in out and "DISABLE" not in out


@pytest.mark.parametrize("end", [END, SHORT_END])
def test_late_tool_and_preserved_park(end):
    job = PREFIX + LATE + "G90\nG21\nM83\nT0\nM106 P1 S127.5\n" + end
    out = convert(job)
    assert "T0\n" not in out and "M106 P0 S127.5\n" in out
    assert "G0 X90 Y290 F12000" in out and out.count("G4 P3000") == 1
    auto = convert(job, "start-auto")
    assert auto.count("\nT0\n") == 1 and auto.index("\nT0\n") < auto.index("M140 S55")


def test_progress_within_studio_station_does_not_lose_exchange():
    job = MULTI.replace("G1 E1 F50\n", "G1 E1 F50\nM73 P26 R9\nM73 E1\n")
    out = convert(PREFIX.replace("VT0=0", "VT1=0 VT0=0") + job, "start-auto")
    assert "G1 E1 F50" not in out and out.index("T1\n") < out.index("M73 P26 R9\n")


def slicer_pair():
    segment = "G1 E3.8 F611\nG1 E0.1 F50\n" * 3 + "G1 E-2 F1800\n"
    flush = "\n".join((*studio.FLICK, "CLEAR_FLUSH", "M400", "M106 S60", "G1 E2 F300")) + "\n"
    change = CHANGE.replace("MOVE_TO_TRASH\nM400", "MOVE_TO_TRASH")
    change = change.replace(
        "G1 E1 F50\nG1 E5.5 F100\nG1 E-1 F1800\n", segment + (flush + segment) * 2
    )
    change = change.replace("M106 S0\nTOOL_CHANGE_END", "M106 S90\nM106 P2 S40\nTOOL_CHANGE_END")
    return PREFIX.replace("VT0=0", "VT0=0 VT1=0") + LATE + change + SHORT_END.replace("T=0", "T=1")


def test_qidislicer_three_flush_exchange_preserves_fan_restore():
    out = convert(slicer_pair(), "start-auto")
    assert "T1\nM109 S205\nM83\nG92 E0\nM106 S90\nM106 P2 S40\n" in out
    assert "CUT_FILAMENT" not in out and "G1 E3.8" not in out


@pytest.mark.parametrize(
    "old,new",
    [
        ("VT0=0", "VT0=35"),
        ("VT0=0", "VT0=0 VT0=0"),
        ("VT0=0", "VT4=0"),
        ("VT0=0", "VT1=0"),
        ("M106 S0", "G28"),
        ("M106 S0", "M106 S256"),
        ("M73 C4", "M73 P0 R14 M104 S200"),
        ("M73 C4", "M73 P101 R0"),
        ("11.5,12", "NaN,12"),
        ("[10,9]", "[10,9,5]"),
        ("[10,9]", "[1e309,9]"),
        ("M140 S55", "M140 S60"),
        ("G4 P3000", "G1 X0"),
        ("T0\n", "T1\n"),
        ("G0 X90", "G0 X91"),
        ("G4 P3000", "G4 P3000\nBOX_TEMP_SET VT0=50"),
    ],
)
def test_generated_preamble_rejects_unreviewed_actions(old, new):
    job = PREFIX + LATE + SHORT_END
    assert old in job
    with pytest.raises(ValueError):
        convert(job.replace(old, new, 1))


@pytest.mark.parametrize(
    "old,new",
    [
        ("M106 P2 S40", "M106 P2 S256"),
        ("M106 S90", "M106 S90\nG28"),
        ("G1 E3.8 F611\n", ""),
        ("VT0=0 VT1=0", "VT0=0"),
        ("M106 P2 S40\n", ""),
        ("G0 X90 F12000", "G0 X90 Y290 F12000"),
    ],
)
def test_qidislicer_refuses_broken_or_spliced_exchange(old, new):
    with pytest.raises(ValueError):
        convert(slicer_pair().replace(old, new, 1), "start-auto")


def test_studio_change_preserves_only_commissioned_material_target():
    mixed = MULTI.replace("M104 S205\nM400", "M104 S215\nM400").replace("M109 S205", "M109 S215")
    targets = {"T0": 205, "T1": 215}
    out = "".join(studio.convert(io.StringIO(mixed), "start-auto", hotends=targets))
    assert "T1\nM109 S215\n" in out and "M104 S220" not in out
    for plan in ({"T0": 205, "T1": 214}, {"T0": 204, "T1": 215}, {"T0": 205}, None):
        with pytest.raises(ValueError):
            list(studio.convert(io.StringIO(mixed), "start-auto", hotends=plan))
