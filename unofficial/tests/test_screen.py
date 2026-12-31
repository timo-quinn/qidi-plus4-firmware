"""Synthetic Plus4 panel sessions, including disconnects and hostile text."""

import io
import json
import stat
import sys
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace

import pytest

from unofficial import moonraker
from unofficial.screen import PanelDecoder, bench, render, startup_plan
from unofficial.screen.__main__ import main, replay
from unofficial.screen.protocol import END, PAGE_QUERY
from unofficial.screen.status import active_tool_label

SWITCH = "filament_switch_sensor filament"


@pytest.fixture
def status():
    return {
        "webhooks": {"state": "ready"},
        "extruder": {"temperature": 201.5, "target": 205},
        "heater_bed": {"temperature": 59.2, "target": 60},
        "heater_generic chamber": {"temperature": 30.25, "target": 0},
        "output_pin fan0": {"value": 0.64},
        "output_pin fan2": {"value": 1},
        "output_pin fan3": {"value": 0},
        "display_status": {"progress": 0.425},
        "virtual_sdcard": {"progress": 0.25},
        "gcode_move": {"speed": 7200, "speed_factor": 0.5, "extrude_factor": 1.1},
        "print_stats": {
            "state": "printing",
            "print_duration": 3784,
            "filename": "test/cube.gcode",
            "info": {"current_layer": 12, "total_layer": 48},
        },
    }


def commands(status, page, **kwargs):
    frames = render(status, page, **kwargs)
    assert all(frame.endswith(END) and frame.count(END) == 1 for frame in frames)
    return [frame[:-3].decode("ascii") for frame in frames]


def test_main_control_and_bed_status(status):
    assert commands(status, 3) == ["n0.val=202", "n1.val=59", "n2.val=30"]
    assert commands(status, 35) == [
        "n0.val=202",
        "n3.val=205",
        "n1.val=59",
        "n4.val=60",
        "n2.val=30",
        "n5.val=0",
        "n6.val=64",
        "n7.val=100",
        "n8.val=0",
    ]
    assert commands(status, 99) == commands(status, 100) == ['t11.txt="59"', 't13.txt="30"']


def test_printing_values_keep_page_specific_units(status):
    assert set(commands(status, 17)) == {
        "n0.val=202",
        "n1.val=59",
        "n2.val=30",
        "n3.val=60",
        "n4.val=12",
        't0.txt="1h3m"',
        't7.txt="42%"',
        't2.txt="110"',
        't3.txt="50"',
        't5.txt="cube.gcode"',
        't6.txt="/48"',
        't8.txt="/205"',
        't9.txt="/60"',
        't10.txt="/0"',
    }
    del status["display_status"]
    assert 't7.txt="25%"' in commands(status, 17)


def test_print_transition_resets_prior_layers_only_for_explicit_213_null_pair(status):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", status, seen=seen)
    port.written.clear()
    status["print_stats"].update(
        filename="next.gcode", info={"current_layer": None, "total_layer": None}
    )
    bench._refresh(port, "2.1.3", status, seen=seen)
    assert b"n4.val=0" + END in port.written
    assert b't6.txt=""' + END in port.written
    assert b't5.txt="next.gcode"' + END in port.written
    for panel in (None, "2.1.1"):
        assert not any(f.startswith((b"n4.", b"t6.")) for f in render(status, 17, panel=panel))
    status["print_stats"]["info"].update(current_layer=0, total_layer=12)
    bench._refresh(port, "2.1.3", status, seen=seen)
    assert b't6.txt="/12"' + END in port.written


@pytest.mark.parametrize("bad", [None, False, -1, 1.0, "1", []])
def test_invalid_layer_is_never_a_reset_or_a_false_zero(status, bad):
    status["print_stats"]["info"]["current_layer"] = bad
    assert not any(f.startswith(b"n4.") for f in render(status, 17, panel="2.1.3"))


def test_213_monitor_clears_optional_print_text_without_guessing_telemetry(status):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", status, seen=seen)
    port.written.clear()
    status["print_stats"]["filename"] = "another.gcode"
    del status["print_stats"]["print_duration"]
    status["gcode_move"]["extrude_factor"] = None
    bench._refresh(port, "2.1.3", status, seen=seen)
    assert b't0.txt=""' + END in port.written
    assert b't2.txt=""' + END in port.written
    port.written.clear()
    status["gcode_move"]["extrude_factor"] = "private"
    with pytest.raises(ValueError, match="Incomplete"):
        bench._refresh(port, "2.1.3", status, seen=seen)
    assert port.written == [PAGE_QUERY]


@pytest.fixture
def changing(status):
    status["print_stats"].update(state="paused", message="private status")
    status["pause_resume"] = {"is_paused": True}
    status["virtual_sdcard"]["is_active"] = False
    status["gcode_macro M600"] = {"pending": True}
    status["plus4_box_guard"] = {
        "state": "armed",
        "latched": False,
        "slot": "slot0",
        "reason": "private fault",
    }
    status["plus4_tools"] = {
        "pending_tool": "T1",
        "pending_slot": "slot15",
        "mapping": {"T0": "slot0", "T1": "slot15"},
        "material": "private material",
    }
    return status


def title(status, panel="2.1.3"):
    result = commands(status, 17, panel=panel)
    assert "private" not in " ".join(result)
    [label] = [cmd for cmd in result if cmd.startswith("t5.")]
    return label


@pytest.fixture
def mapped(changing):
    changing["print_stats"]["state"] = "printing"
    changing["virtual_sdcard"]["is_active"] = True
    changing["pause_resume"]["is_paused"] = False
    changing["gcode_macro M600"]["pending"] = False
    changing["plus4_tools"].update(active_tool="T0", pending_tool=None, pending_slot=None)
    changing["plus4_box_guard"].update(reason=None, pause_requested=False)
    return changing


def test_active_tool_uses_only_confirmed_213_print_title_and_sanitized_basename(mapped):
    mapped["print_stats"]["filename"] = 'private\\job"\r\nÿ.gcode'
    assert active_tool_label(mapped) == "T0 Box 1A"
    assert title(mapped) == 't5.txt="T0 Box 1A - job____.gcode"'
    assert title(mapped, "2.1.1") == title(mapped, None) == 't5.txt="job____.gcode"'
    mapped["plus4_tools"].update(active_tool="T15", mapping={"T15": "slot15"})
    mapped["plus4_box_guard"]["slot"] = "slot15"
    mapped["print_stats"]["filename"] = "private/" + "a" * 4096
    assert active_tool_label(mapped) == "T15 Box 4D"
    assert title(mapped) == 't5.txt="T15 Box 4D - ' + "a" * 35 + '"'
    for filename in (None, "", "private/", []):
        mapped["print_stats"]["filename"] = filename
        assert title(mapped) == 't5.txt=""'


@pytest.mark.parametrize(
    "name,update",
    [
        ("webhooks", {}),
        ("print_stats", {"state": "paused"}),
        ("pause_resume", {"is_paused": True}),
        ("pause_resume", {"is_paused": 0}),
        ("virtual_sdcard", {"is_active": False}),
        ("virtual_sdcard", {"is_active": 1}),
        ("gcode_macro M600", {"pending": True}),
        ("gcode_macro M600", {"pending": 0}),
        ("plus4_box_guard", {"state": "runout"}),
        ("plus4_box_guard", {"slot": "slot15"}),
        ("plus4_box_guard", {"latched": 0}),
        ("plus4_box_guard", {"reason": "private fault"}),
        ("plus4_box_guard", {"pause_requested": True}),
        ("plus4_box_guard", {"lost_slot": "slot0"}),
        ("plus4_tools", {"active_tool": "T1"}),
        ("plus4_tools", {"active_tool": []}),
        ("plus4_tools", {"pending_tool": "T1"}),
        ("plus4_tools", {"pending_slot": "slot15"}),
        ("plus4_tools", {"mapping": {"T0": "slot0", "T1": "slot0"}}),
        ("plus4_tools", {"mapping": {"T0": "slot0", "T01": "slot1"}}),
        ("plus4_tools", {"mapping": {"T0": "slot0", "T1": []}}),
        ("plus4_tools", {"active_tool": "private", "mapping": {"private": "slot0"}}),
    ],
)
def test_active_label_requires_a_consistent_snapshot(mapped, name, update):
    if update:
        mapped[name].update(update)
    else:
        del mapped[name]
    assert active_tool_label(mapped) is None
    assert title(mapped) == 't5.txt="cube.gcode"'


@pytest.mark.parametrize("key", ["pending_slot", "pending_tool", "active_tool", "mapping"])
def test_partial_tool_report_drops_active_label(mapped, key):
    del mapped["plus4_tools"][key]
    assert title(mapped) == 't5.txt="cube.gcode"'


def test_active_label_is_suppressed_if_present_switch_disagrees(mapped):
    mapped[SWITCH] = {"enabled": True, "filament_detected": False}
    assert title(mapped) == 't5.txt="cube.gcode"'
    mapped[SWITCH]["filament_detected"] = True
    assert title(mapped) == 't5.txt="T0 Box 1A - cube.gcode"'


def test_active_tool_title_changes_after_manual_change_then_clears(mapped):
    port = Port(b"\x66\x11" + END)
    seen = {}

    def refresh():
        bench._refresh(port, "2.1.3", mapped, seen=seen)

    refresh()
    mapped["print_stats"]["state"] = "paused"
    mapped["virtual_sdcard"]["is_active"] = False
    mapped["pause_resume"]["is_paused"] = True
    mapped["gcode_macro M600"]["pending"] = True
    mapped["plus4_tools"].update(pending_tool="T1", pending_slot="slot15")
    refresh()
    mapped["plus4_tools"]["active_tool"] = "T1"
    mapped["plus4_box_guard"]["slot"] = "slot15"
    refresh()
    mapped["pause_resume"]["is_paused"] = False
    mapped["virtual_sdcard"]["is_active"] = True
    mapped["gcode_macro M600"]["pending"] = False
    mapped["plus4_tools"].update(pending_tool=None, pending_slot=None)
    refresh()
    mapped["print_stats"]["state"] = "printing"
    refresh()
    mapped["print_stats"]["state"] = "complete"
    with pytest.raises(ValueError, match="active job"):
        refresh()
    assert [f for f in port.written if f.startswith(b"t5.")] == [
        b't5.txt="T0 Box 1A - cube.gcode"' + END,
        b't5.txt="Load T1 - Box 4D"' + END,
        b't5.txt="T1 - Check resume"' + END,
        b't5.txt="cube.gcode"' + END,
        b't5.txt="T1 Box 4D - cube.gcode"' + END,
        b't5.txt=""' + END,
    ]


@pytest.mark.parametrize("missing", ["filename", "mapping"])
def test_monitor_forgets_a_tool_label_after_a_partial_report(mapped, missing):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", mapped, seen=seen)
    if missing == "filename":
        del mapped["print_stats"]["filename"]
        expected = b't5.txt=""'
    else:
        del mapped["plus4_tools"]["mapping"]
        expected = b't5.txt="cube.gcode"'
    bench._refresh(port, "2.1.3", mapped, seen=seen)
    assert expected + END in port.written
    port.written.clear()
    mapped["print_stats"]["state"] = "cancelled"
    with pytest.raises(ValueError, match="active job"):
        bench._refresh(port, "2.1.3", mapped, seen=seen)
    assert port.written == [PAGE_QUERY]


def test_213_printing_uses_passive_chamber_and_clears_target(mapped):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", mapped, seen=seen)
    del mapped["heater_generic chamber"]
    mapped["temperature_sensor chamber_probe"] = {"temperature": 22.6}
    bench._refresh(port, "2.1.3", mapped, seen=seen)
    assert [f for f in port.written if f.startswith(b"t10.")] == [
        b't10.txt="/0"' + END,
        b't10.txt=""' + END,
    ]
    assert b"n2.val=23" + END in port.written
    for panel in ("2.1.1", None):
        assert not any(f.startswith(b"t10.") for f in render(mapped, 17, panel=panel))
    with pytest.raises(ValueError, match="Incomplete"):
        bench._refresh(port, "2.1.1", mapped)


@pytest.mark.parametrize("invalid", ["sensor", "heater", "hotend", "bed"])
def test_passive_chamber_never_masks_missing_data_or_damaged_heater(mapped, invalid):
    port = Port(b"\x66\x11" + END)
    seen = {}
    del mapped["heater_generic chamber"]
    mapped["temperature_sensor chamber_probe"] = {"temperature": 22}
    bench._refresh(port, "2.1.3", mapped, seen=seen)
    port.written.clear()
    if invalid == "sensor":
        mapped["temperature_sensor chamber_probe"]["temperature"] = None
    elif invalid == "heater":
        mapped["heater_generic chamber"] = {"temperature": 23}
    elif invalid == "hotend":
        del mapped["extruder"]["target"]
    else:
        del mapped["heater_bed"]["target"]
    with pytest.raises(ValueError, match="Incomplete"):
        bench._refresh(port, "2.1.3", mapped, seen=seen)
    assert port.written == [PAGE_QUERY, b't5.txt=""' + END]


def test_confirmed_tool_change_prompt_tracks_the_guard(changing):
    assert title(changing) == 't5.txt="Load T1 - Box 4D"'
    assert title(changing, "2.1.1") == title(changing, None) == 't5.txt="cube.gcode"'
    changing["plus4_box_guard"].update(state="runout", latched=True, slot=None)
    assert title(changing) == 't5.txt="Check T1 - Box 4D"'
    changing["plus4_box_guard"].update(state="armed", latched=False, slot="slot15")
    assert title(changing) == 't5.txt="T1 - Check resume"'
    changing["print_stats"]["state"] = "printing"
    assert title(changing) == 't5.txt="cube.gcode"'
    del changing["print_stats"]["filename"]
    assert title(changing) == 't5.txt=""'


def test_manual_change_and_runout_need_distinct_prompts(changing):
    changing["plus4_tools"].update(pending_tool=None, pending_slot=None)
    assert title(changing) == 't5.txt="M600 - Change filament"'
    changing["plus4_box_guard"].update(state="runout", latched=True, slot=None)
    assert title(changing) == 't5.txt="Check Box runout"'
    changing["gcode_macro M600"]["pending"] = False
    assert title(changing) == 't5.txt="Check Box runout"'
    del changing["plus4_tools"], changing["plus4_box_guard"]
    assert title(changing) == 't5.txt="cube.gcode"'
    changing["gcode_macro M600"]["pending"] = True
    assert title(changing) == 't5.txt="M600 - Change filament"'


@pytest.fixture
def stalled(changing):
    changing["gcode_macro M600"]["pending"] = False
    changing["plus4_tools"].update(active_tool=None, pending_tool=None, pending_slot=None)
    changing["plus4_box_guard"].update(
        state="runout",
        slot=None,
        latched=True,
        reason="motion_stall",
        lost_slot="slot0",
        motion_active=False,
        motion_distance=10.0,
        motion_advance=11.2,
    )
    return changing


def test_stall_prompt_uses_only_the_latched_lane_and_clears_after_rearm(stalled):
    port = Port(b"\x66\x11" + END)
    seen = {}
    assert title(stalled) == 't5.txt="Check Box 1A motion"'
    assert title(stalled, None) == title(stalled, "2.1.1") == 't5.txt="cube.gcode"'
    bench._refresh(port, "2.1.3", stalled, seen=seen)
    stalled["plus4_box_guard"].update(
        state="armed", slot="slot0", lost_slot=None, reason=None, latched=False
    )
    stalled["plus4_tools"]["active_tool"] = "T0"
    bench._refresh(port, "2.1.3", stalled, seen=seen)
    assert [f for f in port.written if f.startswith(b"t5.")] == [
        b't5.txt="Check Box 1A motion"' + END,
        b't5.txt="cube.gcode"' + END,
    ]


@pytest.mark.parametrize("slot", [None, "slot01", "slot16", 'private"\npage 46', [], "slot8"])
def test_unverified_lost_lane_never_appears_in_stall_warning(stalled, slot):
    stalled["plus4_box_guard"]["lost_slot"] = slot
    assert title(stalled) == 't5.txt="Check Box motion"'
    del stalled["plus4_box_guard"]["lost_slot"]
    assert title(stalled) == 't5.txt="Check Box motion"'


def test_motion_warning_without_tool_map_and_ordinary_latch_are_distinct(stalled):
    del stalled["plus4_tools"]
    stalled["plus4_box_guard"]["lost_slot"] = "slot15"
    assert title(stalled) == 't5.txt="Check Box 4D motion"'
    for reason in ("filament", "path", "changed", "private", None):
        stalled["plus4_box_guard"]["reason"] = reason
        assert title(stalled) == 't5.txt="Check Box runout"'


@pytest.mark.parametrize(
    "name,update",
    [
        ("plus4_box_guard", {"latched": 1}),
        ("plus4_box_guard", {"slot": "slot0"}),
        ("plus4_box_guard", {"state": "armed", "latched": False, "slot": "slot0"}),
        ("pause_resume", {"is_paused": False}),
        ("virtual_sdcard", {"is_active": True}),
    ],
)
def test_contradictory_status_does_not_diagnose_motion(stalled, name, update):
    stalled[name].update(update)
    assert title(stalled) == 't5.txt="cube.gcode"'


def test_inconsistent_motion_or_tool_report_cannot_identify_a_stalled_lane(stalled):
    stalled["plus4_tools"]["active_tool"] = "T1"
    assert title(stalled) == 't5.txt="Check Box motion"'
    stalled["plus4_box_guard"]["motion_active"] = True
    assert title(stalled) == 't5.txt="Check Box runout"'
    stalled["print_stats"]["state"] = "error"
    assert title(stalled) == 't5.txt=""'


@pytest.mark.parametrize("advance", [True, float("nan"), float("inf"), "private", 9.99])
def test_conflicting_stall_metrics_keep_only_general_guard_warning(stalled, advance):
    stalled["plus4_box_guard"]["motion_advance"] = advance
    assert title(stalled) == 't5.txt="Check Box runout"'


def test_explicit_stall_needs_no_distance_inference_and_keeps_tool_request(stalled):
    guard = stalled["plus4_box_guard"]
    del guard["motion_distance"], guard["motion_advance"]
    assert title(stalled) == 't5.txt="Check Box 1A motion"'
    stalled["plus4_tools"].update(pending_tool="T1", pending_slot="slot15")
    stalled["gcode_macro M600"]["pending"] = True
    assert title(stalled) == 't5.txt="Check T1 - Box 4D"'


def test_enabled_printer_switch_without_box_can_report_runout_and_recover(changing):
    del changing["plus4_tools"], changing["plus4_box_guard"], changing["gcode_macro M600"]
    changing[SWITCH] = {"enabled": True, "filament_detected": False, "name": "private"}
    assert title(changing) == 't5.txt="Check printer filament"'
    assert title(changing, None) == title(changing, "2.1.1") == 't5.txt="cube.gcode"'
    changing["virtual_sdcard"]["is_active"] = True
    assert title(changing) == 't5.txt="cube.gcode"'
    changing["virtual_sdcard"]["is_active"] = False
    for enabled, detected in ((True, True), (False, False), (1, False), (True, 0), (True, None)):
        changing[SWITCH].update(enabled=enabled, filament_detected=detected)
        assert title(changing) == 't5.txt="cube.gcode"'


def test_switch_loss_keeps_requested_lane_visible_without_suggesting_resume(changing):
    changing[SWITCH] = {"enabled": True, "filament_detected": False}
    changing["plus4_box_guard"].update(state="runout", slot=None, latched=True, reason="filament")
    assert title(changing) == 't5.txt="Check T1 - Box 4D"'
    changing["plus4_box_guard"].update(state="armed", slot="slot15", latched=False, reason=None)
    assert title(changing) == 't5.txt="Check T1 - Box 4D"'
    changing[SWITCH]["filament_detected"] = True
    assert title(changing) == 't5.txt="T1 - Check resume"'
    changing["gcode_macro M600"]["pending"] = False
    changing[SWITCH]["filament_detected"] = False
    assert title(changing) == 't5.txt="Check printer filament"'


@pytest.mark.parametrize("invalid", ["empty", "disarmed", "missing", "active", "unmapped"])
def test_mapped_m600_needs_a_consistent_guard_even_without_a_pending_tool(changing, invalid):
    tools = changing["plus4_tools"]
    tools.update(pending_tool=None, pending_slot=None)
    if invalid == "empty":
        tools["mapping"] = {}
    elif invalid == "disarmed":
        changing["plus4_box_guard"].update(state="disarmed", slot=None)
    elif invalid == "missing":
        del changing["plus4_box_guard"]
    elif invalid == "active":
        tools["active_tool"] = "T1"
    else:
        tools["mapping"] = {"T1": "slot15"}
    assert title(changing) == 't5.txt="cube.gcode"'
    changing["plus4_box_guard"] = {"state": "runout", "slot": None, "latched": True}
    assert title(changing) == 't5.txt="Check Box runout"'


@pytest.mark.parametrize(
    "name,update",
    [
        ("plus4_tools", {"pending_tool": "T01"}),
        ("plus4_tools", {"pending_tool": 'T1"\r\npage 46'}),
        ("plus4_tools", {"pending_slot": "slot16"}),
        ("plus4_tools", {"pending_slot": None}),
        ("plus4_tools", {"pending_tool": []}),
        ("plus4_tools", {"pending_slot": "private"}),
        ("plus4_tools", {"mapping": {"T1": "slot14"}}),
        ("plus4_tools", {"mapping": {"T1": "slot15", "T2": "slot15"}}),
        ("plus4_tools", {"mapping": {"T1": []}}),
        ("plus4_tools", {"active_tool": "T1"}),
        ("plus4_box_guard", {"latched": True}),
        ("plus4_box_guard", {"state": "disarmed", "slot": None}),
        ("plus4_box_guard", {"state": "private"}),
        ("plus4_box_guard", {"slot": "slot16"}),
        ("pause_resume", {"is_paused": False}),
        ("pause_resume", {"is_paused": 1}),
        ("print_stats", {"state": "printing"}),
        ("virtual_sdcard", {"is_active": True}),
        ("virtual_sdcard", {"is_active": None}),
        ("gcode_macro M600", {"pending": 1}),
        ("gcode_macro M600", {"pending": False}),
    ],
)
def test_no_actionable_tool_instruction_for_ambiguous_snapshot(changing, name, update):
    changing[name].update(update)
    assert title(changing) == 't5.txt="cube.gcode"'


def test_print_prompt_only_uses_a_fresh_query_on_confirmed_213_page(monkeypatch, changing):
    port = Port(b"\x66\x11" + END)

    def query(objects, timeout):
        assert SWITCH in objects
        assert {"pause_resume", "plus4_tools", "plus4_box_guard", "gcode_macro M600"} <= set(
            objects
        )
        return bench.monotonic(), changing

    monkeypatch.setattr(bench, "_exclusive_port", lambda *a: nullcontext(port))
    monkeypatch.setattr(bench, "_check_owner", lambda *a: None)
    monkeypatch.setattr(moonraker, "query_timed", query)
    bench.preview("2.1.3", host_ui="2.1.3", write_status=True)
    assert port.written == [PAGE_QUERY, *render(changing, 17, panel="2.1.3")]
    assert b't5.txt="Load T1 - Box 4D"' + END in port.written


def test_missing_request_or_filename_restores_page_title_in_place(changing):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", changing, seen=seen)
    del changing["plus4_tools"]["pending_slot"]
    bench._refresh(port, "2.1.3", changing, seen=seen)
    changing["print_stats"]["state"] = "printing"
    del changing["print_stats"]["filename"]
    bench._refresh(port, "2.1.3", changing, seen=seen)
    assert [frame for frame in port.written if frame.startswith(b"t5.")] == [
        b't5.txt="Load T1 - Box 4D"' + END,
        b't5.txt="cube.gcode"' + END,
        b't5.txt=""' + END,
    ]


def test_intervention_text_never_uses_snapshot_messages_or_user_labels(changing, tmp_path, capsys):
    changing["print_stats"]["filename"] = "private job name"
    changing["display_status"]["message"] = "private notes"
    changing["plus4_tools"]["attributes"] = {"label": "private tool label"}
    data = tmp_path / "snapshot.json"
    data.write_text(json.dumps({"result": {"status": changing}}))
    main(["render", str(data), "--page", "17", "--panel", "2.1.3"])
    frames = [
        bytes.fromhex(json.loads(line)["frame_hex"])
        for line in capsys.readouterr().out.splitlines()
    ]
    assert b't5.txt="Load T1 - Box 4D"' + END in frames
    assert all(b"private" not in frame for frame in frames)
    assert all(b"Load T1" not in frame for frame in render(changing, 3, panel="2.1.3"))


@pytest.mark.parametrize("cause", ["finished", "partial", "replaced"])
def test_end_or_incomplete_snapshot_erases_prior_prompt_before_stopping(changing, cause):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", changing, seen=seen)
    port.written.clear()
    if cause == "finished":
        changing["print_stats"]["state"] = "complete"
    elif cause == "replaced":
        changing["print_stats"]["filename"] = "other.gcode"
    else:
        del changing["heater_bed"]
    with pytest.raises(ValueError):
        bench._refresh(port, "2.1.3", changing, seen=seen)
    assert port.written == [PAGE_QUERY, b't5.txt=""' + END]


@pytest.mark.parametrize("cooling", ["fan_generic cooling_fan", "fan"])
def test_live_and_independent_fan_names_take_precedence(status, cooling):
    status[cooling] = {"speed": 0.32}
    status["fan_generic auxiliary_cooling_fan"] = {"speed": 0.50}
    status["fan_generic chamber_circulation_fan"] = {"speed": 0.25}
    assert commands(status, 35)[-3:] == ["n6.val=32", "n7.val=50", "n8.val=25"]


def test_fans_round_to_nearest_percent(status):
    status["fan"] = {"speed": 0.29}
    status["fan_generic auxiliary_cooling_fan"] = {"speed": 0.586}
    status["output_pin fan3"] = {"value": 0.125}
    assert commands(status, 35)[-3:] == ["n6.val=29", "n7.val=59", "n8.val=13"]


def test_independent_sensor_only_profile_does_not_invent_targets():
    status = {
        "temperature_sensor hotend_probe": {"temperature": 21.5},
        "temperature_sensor bed_probe": {"temperature": 24},
        "temperature_sensor chamber_probe": {"temperature": 20},
    }
    assert commands(status, 35) == ["n0.val=22", "n1.val=24", "n2.val=20"]


def test_independent_box_temperature_and_humidity_are_gated_by_controller():
    status = {
        "plus4_box box1": {"online": True},
        "aht10 box1": {"temperature": 30.8, "humidity": 20.5},
    }
    assert commands(status, 135, box=1) == ['t0.txt="20"', 't1.txt="30"']
    status["plus4_box box1"]["online"] = False
    assert render(status, 135, box=1) == ()


def test_no_arbitrary_text_or_commands(status):
    status["print_stats"]["filename"] = 'private/abc"\xff\xff\xff\r\npage 46.gcode'
    assert 't5.txt="abc______page 46.gcode"' in commands(status, 17)
    status["print_stats"]["filename"] = "x" * 4096
    assert 't5.txt="' + "x" * 48 + '"' in commands(status, 17)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -3, 1000, True, "42", {}, [], None])
def test_bad_or_missing_status_never_converted_to_zero(bad):
    assert render({"extruder": {"temperature": bad}}) == ()
    assert render({"heater_bed": bad}) == ()
    assert render({"display_status": {"progress": bad}}, 17) == ()


def test_never_render_overlay_or_unready_state(status):
    for page in (0, 18, 19, 36, 46, 76, 255, None):
        assert render(status, page) == ()
    status["webhooks"]["state"] = "shutdown"
    assert render(status) == ()


def test_selected_drying_box_requires_a_real_online_reading():
    status = {
        "box_extras": {
            "boxes": [
                {"is_online": 0},
                {"is_online": 1, "aht20_humidity": 42.4, "aht20_temp": 38.9},
            ]
        },
        "aht20_f heater_box1": {"temperature": 11, "humidity": 64},
    }
    assert render(status, 135) == ()
    assert render(status, 135, box=1) == ()
    assert render(status, 135, box=3) == ()
    assert commands(status, 135, box=2) == ['t0.txt="42"', 't1.txt="38"']
    with pytest.raises(ValueError):
        render(status, 135, box=5)
    del status["box_extras"]
    assert commands(status, 135, box=1) == ['t0.txt="64"', 't1.txt="11"']


@pytest.mark.parametrize("split", range(18))
def test_incremental_decoder_preserves_ff_in_numeric_payload(split):
    stream = b"\x88" + END + b"\x66\x11" + END + b"\x71\x23\x01\xff\xff" + END
    decoder = PanelDecoder()
    events = decoder.feed(stream[:split]) + decoder.feed(stream[split:])
    decoder.finish()
    assert events == [
        {"kind": "ready"},
        {"kind": "page", "page": 17},
        {"kind": "setting", "page": 35, "widget": 1, "value": 65535, "intent": "bed.target"},
    ]


@pytest.mark.parametrize(
    ("short", "following", "event"),
    [
        (b"\x66", b"\x66\x03", {"kind": "page", "page": 3}),
        (b"\x65\x03", b"\x88", {"kind": "ready"}),
        (b"\x71\x23\x01\xff", b"\x87", {"kind": "wake"}),
        (b"\x71", b"\x66\x11", {"kind": "page", "page": 17}),
    ],
)
def test_short_frame_keeps_the_next_packet_at_every_split(short, following, event):
    stream = short + END + following + END
    for split in range(len(stream) + 1):
        decoder = PanelDecoder()
        assert decoder.feed(stream[:split]) + decoder.feed(stream[split:]) == [
            {"kind": "malformed", "code": short[0], "size": len(short)},
            event,
        ]
        decoder.finish()


def test_ambiguous_stream_prefers_complete_binary_fields():
    # The last setting could also look like a short 71 followed by a boot notice.
    stream = b"\x66\xff" + END + b"\x65\xff\xff\xff" + END + b"\x71\xff\xff\xff\x88" + END
    decoder = PanelDecoder()
    assert [event for byte in stream for event in decoder.feed(bytes([byte]))] == [
        {"kind": "page", "page": 255},
        {"kind": "touch", "page": 255, "widget": 255, "type_id": 255, "intent": None},
        {"kind": "setting", "page": 255, "widget": 255, "value": 0x88FF, "intent": None},
    ]
    decoder.finish()


@pytest.mark.parametrize(
    ("page", "widget", "intent"),
    [
        (3, 0, "light.toggle"),
        (17, 1, "print.pause_resume"),
        (35, 10, "axes.home"),
        (53, 0, "cancel.confirm"),
        (114, 71, "box.rfid"),
        (115, 3, "box.load"),
        (121, 10, "slot.change.4"),
        (135, 2, "box.select.3"),
        (135, 30, "drying.stop"),
        (222, 1, None),
    ],
)
def test_decoded_intent_is_only_a_label(page, widget, intent):
    assert PanelDecoder().feed(bytes([0x65, page, widget, 1]) + END) == [
        {"kind": "touch", "page": page, "widget": widget, "type_id": 1, "intent": intent}
    ]


def test_bounded_private_and_malformed_input():
    decoder = PanelDecoder()
    assert decoder.feed(b"\x70sensitive" + END) == [{"kind": "keyboard", "size": 9}]
    assert decoder.feed(b"\x01" + END + b"\x91" + END) == [
        {"kind": "ack"},
        {"kind": "screen.update_page"},
    ]
    assert decoder.feed(b"\x66\x01\x02" + END)[0]["kind"] == "malformed"
    assert decoder.feed(b"\x70" + b"x" * 4092 + END) == [{"kind": "keyboard", "size": 4092}]
    with pytest.raises(ValueError, match="exceeds"):
        decoder.feed(b"\x70" + b"x" * 4093 + END)
    with pytest.raises(ValueError, match="exceeds"):
        decoder.feed(b"x" * 4097)
    decoder.feed(b"\x65\x03")
    with pytest.raises(ValueError, match="Incomplete"):
        decoder.finish()


def test_status_cli_and_capture_replay(tmp_path, capsys, status):
    snapshot = tmp_path / "fixture.json"
    snapshot.write_text(json.dumps({"result": {"status": status}}))
    main(["render", str(snapshot)])
    assert [
        bytes.fromhex(json.loads(s)["frame_hex"]) for s in capsys.readouterr().out.splitlines()
    ] == list(render(status))
    trace = tmp_path / "trace.jsonl"
    trace.write_text('{"raw_hex":"88"}\n{"chunk_hex":"66 11 ff"}\n{"chunk_hex":"ff ff"}\n')
    main(["replay", str(trace)])
    assert [json.loads(s) for s in capsys.readouterr().out.splitlines()] == [
        {"kind": "ready"},
        {"kind": "page", "page": 17},
    ]


def test_replay_honours_raw_boundaries_and_keeps_keyboard_payload_private(tmp_path):
    trace = tmp_path / "trace.jsonl"
    trace.write_text('{"raw_hex":"71"}\n{"raw_hex":"88"}\n{"raw_hex":"70 ff ff ff 66 03"}\n')
    assert list(replay(trace)) == [
        {"kind": "malformed", "code": 0x71, "size": 1},
        {"kind": "ready"},
        {"kind": "keyboard", "size": 5},
    ]
    trace.write_text('{"chunk_hex":"66"}\n{"raw_hex":"88"}\n')
    with pytest.raises(ValueError, match="Incomplete"):
        list(replay(trace))
    trace.write_text(json.dumps({"raw_hex": "70" * 4094}))
    with pytest.raises(ValueError, match="exceeds"):
        list(replay(trace))


def test_normal_startup_is_an_offline_plan_only(capsys):
    assert startup_plan("2.1.1") == (
        b"logo.version.val=0020101" + END,
        b"logo.region.val=1" + END,
        b"page 3" + END,
    )
    main(["startup", "--panel", "2.1.3"])
    assert (
        json.loads(capsys.readouterr().out.splitlines()[0])["command"] == "logo.version.val=0020103"
    )
    with pytest.raises(ValueError):
        startup_plan("unknown")
    with pytest.raises(ValueError):
        bench.preview("2.1.3", host_ui="2.1.3")
    with pytest.raises(SystemExit):
        main(["preview", "--panel", "2.1.3", "--host-ui", "2.1.3"])


def test_host_only_update_blocks_preview_before_any_io(capsys):
    with pytest.raises(ValueError, match="versions differ"):
        bench.preview("2.1.1", host_ui="2.1.3", write_status=True)
    with pytest.raises(ValueError, match="versions differ"):
        startup_plan("2.1.1", host_ui="2.1.3")
    with pytest.raises(SystemExit):
        main(["check", "--panel", "2.1.1", "--host-ui", "2.1.3"])
    assert "versions differ" in capsys.readouterr().err
    main(["check", "--panel", "2.1.3", "--host-ui", "2.1.3"])
    assert json.loads(capsys.readouterr().out)["matching_profiles"] is True


class Port:
    def __init__(self, reply):
        self.in_waiting = 0
        self.reply = reply
        self.written = []

    def fileno(self):
        return 9

    def write(self, frame):
        self.written.append(frame)
        return len(frame)

    def read(self, size):
        assert size == 5
        return self.reply


def test_status_preview_requires_a_fresh_confirmation(status):
    port = Port(b"\x66\x03" + END)
    assert bench._refresh(port, "2.1.1", status) == (3, 3)
    assert port.written == [PAGE_QUERY, *render(status)]
    port.in_waiting = 1
    with pytest.raises(ValueError):
        bench._refresh(port, "2.1.1", status)
    assert len(port.written) == 4


@pytest.mark.parametrize(
    "reply", [b"", b"\x66\x03", b"\x66\x00" + END, b"\x88" + END, b"\x66\x2e" + END]
)
def test_no_status_sent_on_error_boot_or_unknown_page(reply, status):
    port = Port(reply)
    with pytest.raises(ValueError):
        bench._refresh(port, "2.1.3", status)
    assert port.written == [PAGE_QUERY]


def test_active_vendor_service_refused(monkeypatch):
    monkeypatch.setattr(
        bench.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="active\n")
    )
    with pytest.raises(ValueError, match="inactive"):
        bench._check_owner()


@pytest.mark.parametrize("case", ["busy", "denied", "hidden", "vendor", "raced", "missing", "free"])
def test_bench_checks_serial_device_owners_before_open_and_after_lock(
    case, monkeypatch, tmp_path, status
):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    options = "rw,hidepid=2" if case == "hidden" else "rw"
    (proc / "self" / "mounts").write_text(f"proc /proc proc {options} 0 0\n")
    for pid in ("1", "23", "42"):
        (proc / pid / "fd").mkdir(parents=True)
        (proc / pid / "comm").write_bytes(b"unrelated\n")
    if case == "vendor":
        (proc / "23" / "comm").write_bytes(b"xindi\n")
    other = proc / "23" / "fd" / "9"
    mine = proc / "42" / "fd" / "9"
    other.touch()
    (proc / "1" / "fd" / "0").touch()
    port = Port(b"\x66\x03" + END)
    opened, locks = [], []

    def device_stat(path):
        if path == other:
            if case == "denied":
                raise PermissionError
            if case != "busy" and not (case == "raced" and opened):
                return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=1)
        if path == proc / "1" / "fd" / "0":
            raise FileNotFoundError  # A descriptor closed during enumeration.
        return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=65)

    def open_port(*args, **kwargs):
        opened.append(args)
        if case != "missing":
            mine.touch()
        return nullcontext(port)

    monkeypatch.setattr(bench, "_PROC", proc)
    monkeypatch.setattr(bench, "os", SimpleNamespace(getpid=lambda: 42, stat=device_stat))
    monkeypatch.setattr(
        bench.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="inactive\n")
    )
    monkeypatch.setattr(bench, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(moonraker, "query_timed", lambda *a, **kw: (bench.monotonic(), status))
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=open_port))
    monkeypatch.setitem(sys.modules, "termios", SimpleNamespace(TIOCEXCL=1, TIOCNXCL=2))
    monkeypatch.setitem(
        sys.modules, "fcntl", SimpleNamespace(ioctl=lambda fd, op: locks.append(op))
    )
    if case == "free":
        assert bench.preview("2.1.3", host_ui="2.1.3", write_status=True) == (3, 3)
        assert port.written == [PAGE_QUERY, *render(status)]
    else:
        with pytest.raises(ValueError, match="ttyS1|/proc|stock UI"):
            bench.preview("2.1.3", host_ui="2.1.3", write_status=True)
        assert not port.written
    if case in ("raced", "missing", "free"):
        assert opened == [("/dev/ttyS1", 115200)]
        assert locks == [1, 2]
    else:
        assert not opened and not locks


def test_disappearing_widget_aborts_before_writing_incomplete_batch(status):
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", status, seen=seen)
    port.written.clear()
    del status["print_stats"]["info"]["current_layer"]
    with pytest.raises(ValueError, match="Incomplete"):
        bench._refresh(port, "2.1.3", status, seen=seen)
    assert port.written == [PAGE_QUERY]


@pytest.mark.parametrize("page", [3, 46, 17])
def test_preview_holds_and_releases_uart_on_success_or_refusal(monkeypatch, status, page):
    port = Port(bytes([0x66, page]) + END)
    locks = []

    def open_port(*args, **kwargs):
        assert args == ("/dev/ttyS1", 115200)
        assert kwargs["exclusive"] is True
        return nullcontext(port)

    monkeypatch.setattr(bench, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(bench, "_check_owner", lambda *args: None)
    monkeypatch.setattr(moonraker, "query_timed", lambda *a, **kw: (bench.monotonic(), status))
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=open_port))
    monkeypatch.setitem(sys.modules, "termios", SimpleNamespace(TIOCEXCL=1, TIOCNXCL=2))

    def ioctl(fd, op):
        locks.append((fd, op))

    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=ioctl))
    if page == 3:
        assert bench.preview("2.1.3", host_ui="2.1.3", write_status=True) == (3, 3)
    elif page == 17:

        def interrupt(size):
            raise KeyboardInterrupt

        port.read = interrupt
        with pytest.raises(KeyboardInterrupt):
            bench.monitor("2.1.3", host_ui="2.1.3", write_status=True)
        assert port.written == [PAGE_QUERY]
    else:
        with pytest.raises(ValueError, match="Unsupported preview page"):
            bench.preview("2.1.3", host_ui="2.1.3", write_status=True)
        assert port.written == [PAGE_QUERY]
    assert locks == [(9, 1), (9, 2)]


class ReplayClock(Event):
    """Advance a synthetic host clock at the same points the monitor would wait."""

    def __init__(self, limit):
        super().__init__()
        self.limit = limit
        self.now = 1000.0
        self.waits = []

    def wait(self, timeout):
        self.waits.append(timeout)
        self.now += timeout
        if len(self.waits) == self.limit:
            self.set()
        return self.is_set()


def mock_monitor(monkeypatch, port, clock):
    opened = []

    def acquire(panel, host_ui, write_status):
        opened.append((panel, host_ui, write_status))
        return nullcontext(port)

    monkeypatch.setattr(bench, "_exclusive_port", acquire)
    monkeypatch.setattr(bench, "monotonic", lambda: clock.now)
    monkeypatch.setattr(bench, "_check_owner", lambda *args: None)
    return opened


def test_monitor_replays_http_and_panel_pages_with_fresh_values(monkeypatch, status):
    snapshots = [
        status,
        {**status, "display_status": {"progress": 0.83}},
        {**status, "heater_bed": {"temperature": 40, "target": 0}},
    ]
    pages = [3, 17, 35]
    clock = ReplayClock(len(snapshots))
    requests, replies = [], iter(pages)

    class LocalHTTP:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 7125, 0.75)

        def request(self, method, route, headers):
            assert method == "GET"
            requests.append(route)

        def getresponse(self):
            current = snapshots[len(clock.waits)]
            if requests[-1] == "/printer/objects/list":
                result = {"objects": list(current)}
            else:
                assert requests[-1].startswith("/printer/objects/query?")
                result = {"eventtime": clock.now, "status": current}
            body = json.dumps({"result": result}).encode()
            return SimpleNamespace(status=200, read=io.BytesIO(body).read)

        def close(self):
            pass

    port = Port(None)
    port.read = lambda size: bytes([0x66, next(replies)]) + END
    opened = mock_monitor(monkeypatch, port, clock)
    monkeypatch.setattr(moonraker.http.client, "HTTPConnection", LocalHTTP)
    count = bench.monitor("2.1.3", host_ui="2.1.3", write_status=True, interval=1.5, stop=clock)
    assert count == 3
    assert clock.waits == [1.5, 1.5, 1.5]
    assert len(requests) == 6
    assert opened == [("2.1.3", "2.1.3", True)]
    assert port.written == [
        frame
        for sample, page in zip(snapshots, pages, strict=True)
        for frame in (PAGE_QUERY, *render(sample, page, panel="2.1.3"))
    ]
    assert b't1.txt="~0h12m"' + END in port.written
    assert b't7.txt="83%"' + END in port.written
    assert b"n1.val=40" + END in port.written


@pytest.mark.parametrize("bad", [0.5, 10.1, float("nan"), True])
def test_monitor_rejects_unbounded_refresh_rates(bad):
    with pytest.raises(ValueError, match="interval"):
        bench.monitor("2.1.3", host_ui="2.1.3", interval=bad, write_status=True)


def test_monitor_requires_explicit_opt_in_and_matching_versions():
    with pytest.raises(ValueError, match="versions differ"):
        bench.monitor("2.1.1", host_ui="2.1.3", write_status=True)
    with pytest.raises(ValueError, match="write-status"):
        bench.monitor("2.1.3", host_ui="2.1.3")


@pytest.mark.parametrize("failure", ["repeated", "delayed", "future", "shutdown", "disconnect"])
def test_monitor_never_reuses_stale_status(monkeypatch, status, failure):
    clock = ReplayClock(2)
    port = Port(b"\x66\x03" + END)
    mock_monitor(monkeypatch, port, clock)

    def query(*a, **kw):
        if not clock.waits:
            return clock.now, status
        if failure == "disconnect":
            raise OSError("connection lost")
        if failure == "shutdown":
            return clock.now, {"webhooks": {"state": "shutdown"}}
        if failure == "delayed":
            clock.now += 3
            return clock.now, status
        return clock.now + (1 if failure == "future" else -1), status

    monkeypatch.setattr(moonraker, "query_timed", query)
    with pytest.raises((OSError, ValueError)):
        bench.monitor("2.1.3", host_ui="2.1.3", write_status=True, stop=clock)
    assert port.written == [PAGE_QUERY, *render(status)]


@pytest.mark.parametrize("failure", ["touch", "incomplete", "expired", "partial", "cancel"])
def test_monitor_stops_when_confirmation_or_data_is_lost(monkeypatch, status, failure):
    port = Port(b"\x66\x03" + END)
    clock = ReplayClock(1)
    mock_monitor(monkeypatch, port, clock)

    def read_page(size):
        if failure == "touch":
            port.in_waiting = 7
        elif failure == "expired":
            clock.now += 3
        elif failure == "cancel":
            clock.set()
        return port.reply

    port.read = read_page
    if failure == "incomplete":
        del status["heater_bed"]
    if failure == "partial":
        port.write = lambda frame: port.written.append(frame) or 1
    monkeypatch.setattr(moonraker, "query_timed", lambda *a, **kw: (clock.now, status))
    if failure == "cancel":
        assert bench.monitor("2.1.3", host_ui="2.1.3", write_status=True, stop=clock) == 0
    else:
        with pytest.raises((OSError, ValueError)):
            bench.monitor("2.1.3", host_ui="2.1.3", write_status=True, stop=clock)
    assert port.written == [PAGE_QUERY]


@pytest.mark.parametrize("present,verb", [(False, "Refill"), (True, "Load"), (0, "Check")])
def test_requested_spool_disappears_after_preflight(changing, present, verb):
    changing["plus4_box box4"] = {"online": True, "present": [True, True, True, present]}
    assert title(changing) == f't5.txt="{verb} T1 - Box 4D"'
    changing["plus4_box box4"]["online"] = False
    assert title(changing) == 't5.txt="Check T1 - Box 4D"'


def test_print_page_remaining_estimate_and_signed_z_offset_are_display_only(status):
    status["print_stats"]["print_duration"] = 1200
    status["display_status"]["progress"] = 0.25
    status["gcode_move"]["homing_origin"] = [0, 0, -0.125, 0]
    fields = commands(status, 17, panel="2.1.3")
    assert 't1.txt="~1h0m"' in fields and 't4.txt="-0.125"' in fields
    for version in ("2.1.1", None):
        assert not any(x.startswith(("t1.", "t4.")) for x in commands(status, 17, panel=version))
    for bad in (None, 0, True, float("nan"), float("inf"), 1e-300, -1):
        status["display_status"]["progress"] = bad
        status["gcode_move"]["homing_origin"] = [0, 0, bad, 0] if bad not in (0, -1, 1e-300) else []
        fields = commands(status, 17, panel="2.1.3")
        assert 't1.txt=""' in fields and 't4.txt=""' in fields


def test_printing_title_warns_only_for_verified_empty_future_tools(mapped):
    from unofficial.__main__ import summary

    job = mapped["plus4_job"] = {
        "checked": True,
        "ok": True,
        "required_tools": ["T0", "T1"],
        "remaining_tools": ["T1"],
        "refill_tools": ["T1"],
    }
    box = mapped["plus4_box box4"] = {"online": True, "present": [True, False, False, False]}
    assert title(mapped) == 't5.txt="T0 Box 1A - Box 4D empty (T1 needed later)"'
    preview = summary(mapped)["screen_preview"]["17"]
    assert preview["refill_2_1_3"] == "Box 4D empty (T1 needed later)"
    assert title(mapped, "2.1.1") == 't5.txt="cube.gcode"'
    for obj, key, value in [
        (job, "checked", False),
        (job, "remaining_tools", []),
        (job, "refill_tools", ["private"]),
        (job, "refill_tools", ["T0"]),
        (job, "required_tools", ["T0"]),
        (box, "online", False),
        (box, "present", [True, False, False, 0]),
        (box, "present", [True] * 4),
    ]:
        before = obj[key]
        obj[key] = value
        assert title(mapped) == 't5.txt="T0 Box 1A - cube.gcode"'
        obj[key] = before
    mapped["print_stats"]["state"] = "paused"
    mapped["virtual_sdcard"]["is_active"] = False
    mapped["pause_resume"]["is_paused"] = True
    mapped["gcode_macro M600"]["pending"] = True
    mapped["plus4_tools"].update(pending_tool="T1", pending_slot="slot15")
    assert title(mapped) == 't5.txt="Refill T1 - Box 4D"'


@pytest.mark.parametrize(
    "minutes,expected",
    [
        (0, "0h0m"),
        (131, "2h11m"),
        (None, "~1h0m"),
        (True, "~1h0m"),
        (-2, "~1h0m"),
        ("private", "~1h0m"),
        (600000, "~1h0m"),
    ],
)
def test_printing_time_prefers_checked_slicer_estimate(status, minutes, expected):
    status["display_status"]["progress"] = 0.25
    status["print_stats"]["print_duration"] = 1200
    job = status["plus4_job"] = {
        "checked": True,
        "ok": True,
        "slicer_remaining_minutes": minutes,
    }
    assert f't1.txt="{expected}"' in commands(status, 17, panel="2.1.3")
    job["ok"] = False
    assert 't1.txt="~1h0m"' in commands(status, 17, panel="2.1.3")


def test_printing_forecast_matches_live_mapping_and_yields_to_refills(mapped):
    from unofficial.__main__ import summary

    change = {"command": "T1", "slot": "slot15", "line": 72}
    job = mapped["plus4_job"] = {
        "checked": True,
        "ok": True,
        "required_tools": ["T0", "T1"],
        "remaining_tools": ["T0", "T1"],
        "refill_tools": [],
        "next_change": change,
    }
    assert title(mapped) == 't5.txt="T0 Box 1A - Next T1 Box 4D - cube.gcode"'
    assert summary(mapped)["screen_preview"]["17"]["next_change_2_1_3"] == "Next T1 Box 4D"
    assert title(mapped, "2.1.1") == 't5.txt="cube.gcode"'
    for obj, key, value in [
        (change, "slot", "slot0"),
        (change, "command", "private"),
        (change, "line", True),
        (job, "remaining_tools", ["T0"]),
        (job, "checked", False),
        (job, "ok", False),
    ]:
        previous = obj[key]
        obj[key] = value
        assert title(mapped) == 't5.txt="T0 Box 1A - cube.gcode"'
        obj[key] = previous
    job["refill_tools"] = ["T1"]
    mapped["plus4_box box4"] = {"online": True, "present": [False] * 4}
    assert title(mapped) == 't5.txt="T0 Box 1A - Box 4D empty (T1 needed later)"'


def test_manual_forecast_clears_on_panel_refresh_when_print_finishes(mapped):
    del mapped["plus4_tools"], mapped["plus4_box_guard"]
    mapped["plus4_job"] = {
        "checked": True,
        "ok": True,
        "next_change": {"command": "M600", "line": 5, "slot": None},
    }
    port = Port(b"\x66\x11" + END)
    seen = {}
    bench._refresh(port, "2.1.3", mapped, seen=seen)
    assert b't5.txt="Next M600 - cube.gcode"' + END in port.written
    port.written.clear()
    mapped["print_stats"]["state"] = "complete"
    with pytest.raises(ValueError):
        bench._refresh(port, "2.1.3", mapped, seen=seen)
    assert port.written == [PAGE_QUERY, b't5.txt=""' + END]


def test_refill_title_uses_next_use_order_and_skips_a_restocked_lane(mapped):
    mapped["plus4_tools"]["mapping"]["T2"] = "slot1"
    mapped["plus4_job"] = {
        "checked": True,
        "ok": True,
        "required_tools": ["T0", "T1", "T2"],
        "remaining_tools": ["T2", "T1"],
        "refill_tools": ["T1", "T2"],
    }
    mapped["plus4_box box1"] = {"online": True, "present": [True, False, False, False]}
    mapped["plus4_box box4"] = {"online": True, "present": [False] * 4}
    assert title(mapped) == 't5.txt="T0 Box 1A - Box 1B empty (T2 needed later)"'
    mapped["plus4_box box1"]["present"][1] = True
    assert title(mapped) == 't5.txt="T0 Box 1A - Box 4D empty (T1 needed later)"'


def test_panel_follows_supervised_transfer_until_explicit_arm(changing):
    port = Port(b"\x66\x11" + END)
    seen = {}
    tools, guard = changing["plus4_tools"], changing["plus4_box_guard"]
    source = changing["plus4_box box1"] = {"online": True, "path_occupied": True}
    tools.update(active_tool="T0", source_slot="slot0")
    switch = changing["filament_switch_sensor filament"] = {
        "enabled": True,
        "filament_detected": True,
    }
    box = changing["plus4_box box4"] = {
        "online": True,
        "present": [False, False, False, True],
        "path_occupied": False,
    }

    def refresh(stage):
        tools["change_stage"] = stage
        bench._refresh(port, "2.1.3", changing, seen=seen)

    refresh("settling")
    refresh("release")
    tools["active_tool"] = None
    source["path_occupied"] = False
    guard.update(state="runout", latched=True, slot=None, reason="path")
    box["present"][3] = False
    refresh("refill")
    box["present"][3] = True
    refresh("load")
    box["path_occupied"] = True
    switch["filament_detected"] = False
    refresh("filament")
    switch["filament_detected"] = True
    refresh("stabilizing")
    refresh("confirm")
    guard.update(state="armed", latched=False, slot="slot15", reason=None)
    tools["active_tool"] = "T1"
    refresh("armed")
    assert [frame for frame in port.written if frame.startswith(b"t5.")] == [
        (f't5.txt="{text}"').encode("ascii") + END
        for text in (
            "Wait for pause - T1 Box 4D",
            "Check Box 1A path - Next T1 Box 4D",
            "Refill T1 - Box 4D",
            "Load T1 - Box 4D",
            "Check filament - T1 Box 4D",
            "Wait for sensors - T1 Box 4D",
            "Verify T1 Box 4D - Arm slot15",
            "T1 - Check resume",
        )
    ]
    assert title(changing, "2.1.1") == 't5.txt="cube.gcode"'


def test_arm_prompt_rejects_conflicting_or_missing_transfer_evidence(changing):
    changing["plus4_box_guard"].update(state="runout", latched=True, slot=None, reason="path")
    tools = changing["plus4_tools"]
    tools.update(active_tool=None, source_slot="slot0", change_stage="confirm")
    source = changing["plus4_box box1"] = {"online": True, "path_occupied": False}
    target = changing["plus4_box box4"] = {
        "online": True,
        "path_occupied": True,
        "present": [False] * 3 + [True],
    }
    switch = changing[SWITCH] = {"enabled": True, "filament_detected": True}
    assert "Arm slot15" in title(changing)
    for obj, key, value in (
        (tools, "source_slot", "slot15"),
        (tools, "source_slot", "private"),
        (tools, "change_stage", "private"),
        (tools, "change_stage", None),
        (source, "path_occupied", True),
        (source, "online", False),
        (target, "path_occupied", False),
        (target, "online", False),
        (target, "present", [False] * 4),
        (switch, "enabled", False),
        (switch, "filament_detected", False),
    ):
        before = obj[key]
        obj[key] = value
        assert title(changing) == 't5.txt="Check T1 - Box 4D"'
        obj[key] = before
    del changing["plus4_box box1"]
    assert title(changing) == 't5.txt="Check T1 - Box 4D"'
