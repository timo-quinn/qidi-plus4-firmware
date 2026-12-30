"""Sensor replay of the dry-run planner. These tests own no hardware handles."""

import io
import json
import sys

import pytest

from unofficial.box import transport
from unofficial.box.transport import Transport


def box(*, present=(True, True, False, False), path=False, edges=0):
    return {
        "online": True,
        "motion_mode": "polling",
        "auto_insert": False,
        "present": list(present),
        "path_occupied": path,
        "motion_edges": edges,
    }


def snapshot(*, filament=False, other=None, state="standby", paused=False, **inputs):
    data = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": state},
        "pause_resume": {"is_paused": paused},
        "filament_switch_sensor filament": {"enabled": True, "filament_detected": filament},
        "plus4_box box1": box(**inputs),
    }
    if other is not None:
        data["plus4_box box2"] = other
    return data


@pytest.fixture
def planner():
    return Transport(max_age=2, stall_timeout=3, operation_timeout=6)


def tick(plan, t, action="observe", slot=None, **inputs):
    report = plan.step(snapshot(**inputs), sampled_at=t, now=t, action=action, slot=slot)
    assert report["dry_run"] is True
    assert set(report) == {
        "phase",
        "reason",
        "selected_slot",
        "loaded_slot",
        "target_slot",
        "dry_run",
    }
    return report


def loading(plan, other=None):
    assert tick(plan, 0, "select", "slot0", other=other)["phase"] == "selected"
    assert tick(plan, 1, "load", other=other)["phase"] == "entering_path"


def loaded(plan, other=None):
    loading(plan, other)
    first = tick(plan, 2, path=True, edges=3, other=other)
    assert first["phase"] == "reaching_filament" and first["loaded_slot"] is None
    final = tick(plan, 3, path=True, filament=True, edges=4, other=other)
    assert final["phase"] == "loaded" and final["loaded_slot"] == "slot0"


def test_round_trip_requires_two_distinct_edges_and_checkpoints(planner):
    loaded(planner)
    assert (
        tick(planner, 4, "unload", path=True, filament=True, edges=4)["phase"]
        == "clearing_filament"
    )
    pending = tick(planner, 5, path=True, edges=6)
    assert pending["phase"] == "clearing_path" and pending["loaded_slot"] is None
    result = tick(planner, 6, edges=7)
    assert result["phase"] == "empty"
    assert result["selected_slot"] is None


def test_change_crosses_boxes_only_after_clear_then_explicit_load(planner):
    other = box(edges=24)
    loaded(planner, other)
    report = tick(planner, 4, "change", "slot5", path=True, filament=True, edges=4, other=other)
    assert report["loaded_slot"] == "slot0" and report["target_slot"] == "slot5"
    tick(planner, 5, path=True, edges=6, other=other)
    assert tick(planner, 6, edges=7, other=other)["phase"] == "selected"
    report = tick(planner, 7, edges=7, other=other)
    assert report["selected_slot"] == "slot5" and report["loaded_slot"] is None
    assert report["target_slot"] is None
    tick(planner, 8, "load", edges=7, other=other)
    tick(planner, 9, edges=7, other=box(path=True, edges=25))
    report = tick(planner, 10, edges=7, other=box(path=True, edges=26), filament=True)
    assert report["loaded_slot"] == "slot5"


def test_uncommanded_insertion_does_not_select_or_feed(planner):
    tick(planner, 0, present=(False,) * 4)
    report = tick(planner, 1)
    assert report["phase"] == "empty" and report["selected_slot"] is None
    assert tick(planner, 2, "load")["phase"] == "empty"
    assert tick(planner, 3, "select", "slot16")["phase"] == "empty"
    assert tick(planner, 4, "select", "slot3")["phase"] == "empty"
    tick(planner, 5, "select", "slot0")
    assert tick(planner, 6, path=True, edges=1)["phase"] == "fault"


@pytest.mark.parametrize(
    "state,paused", [("paused", False), ("printing", False), ("standby", True)]
)
def test_busy_or_paused_blocks_request_and_interrupts_pending_operation(planner, state, paused):
    assert tick(planner, 0, "select", "slot0", state=state, paused=paused)["phase"] == "empty"
    tick(planner, 1, "select", "slot0")
    tick(planner, 2, "load")
    assert tick(planner, 3, state=state, paused=paused)["phase"] == "fault"
    assert tick(planner, 4, path=True, filament=True, edges=2)["phase"] == "fault"


@pytest.mark.parametrize(
    "inputs",
    [
        {"filament": False},
        {"filament": True, "present": (False, True, False, False)},
    ],
)
def test_runout_latches_through_pause_and_insertion_until_explicit_idle_clear(planner, inputs):
    loaded(planner)
    report = tick(planner, 4, state="printing", path=True, edges=7, **inputs)
    assert report["phase"] == "runout"
    assert report["loaded_slot"] is None and report["target_slot"] is None
    assert tick(planner, 5, "reset", edges=7, paused=True)["phase"] == "runout"
    assert tick(planner, 6, "reset", edges=7, path=True)["phase"] == "runout"
    assert tick(planner, 7, "load", edges=7)["phase"] == "runout"
    assert tick(planner, 8, "reset", edges=7)["phase"] == "empty"


def test_recent_motion_cannot_hide_stuck_switch(planner):
    loading(planner)
    for t in range(2, 7):
        assert tick(planner, t, edges=t)["phase"] == "entering_path"
    assert "timed out" in tick(planner, 7, edges=9)["reason"]


def test_stall_without_edges_prevents_an_eventual_transition(planner):
    loading(planner)
    tick(planner, 2)
    tick(planner, 3)
    assert "stalled" in tick(planner, 4, path=True, edges=1)["reason"]


@pytest.mark.parametrize("sampled_at,now", [(1, 2), (2, 5), (2, 1), (float("nan"), 3), (5, 5)])
def test_stale_replayed_future_or_missing_samples_invalidate_pending_operation(
    planner, sampled_at, now
):
    loading(planner)
    report = planner.step(snapshot(path=True, edges=2), sampled_at=sampled_at, now=now)
    assert report["phase"] == "fault" and report["selected_slot"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"auto_insert": True},
        {"motion_mode": "irq"},
        {"online": False},
        {"motion_edges": -1},
        {"present": [True, True, False, None]},
        {"path_occupied": None},
    ],
)
def test_incomplete_or_unsafe_sensor_profile_rejected(planner, bad):
    sample = snapshot()
    sample["plus4_box box1"].update(bad)
    assert planner.step(sample, sampled_at=0, now=0)["phase"] == "fault"


@pytest.mark.parametrize(
    "bad",
    [
        {"edges": 1, "filament": True},
        {"path": True, "edges": 0},
        {"path": True, "edges": 1, "filament": True},
        {"other": box(path=True, edges=1)},
        {"path": True, "other": box(path=True)},
    ],
)
def test_unattributable_or_reversed_path_transitions_fault(planner, bad):
    loading(planner, box())
    assert tick(planner, 2, **({"other": box()} | bad))["phase"] == "fault"


def test_power_loss_and_restart_never_infer_loaded_lane(planner):
    loaded(planner)
    assert planner.power_lost()["loaded_slot"] is None
    assert tick(planner, 4, "reset", path=True, filament=True)["phase"] == "fault"
    assert tick(planner, 5, "reset")["phase"] == "empty"
    assert tick(planner, 6, "load")["phase"] == "empty"
    fresh = Transport(max_age=2, stall_timeout=3, operation_timeout=6)
    assert tick(fresh, 0, path=True, filament=True)["phase"] == "fault"


def test_silent_sensor_and_clock_tick_cannot_refresh_a_sample(planner):
    loading(planner)
    assert planner.check(2)["phase"] == "entering_path"
    assert "fresh" in planner.check(3.1)["reason"]
    assert tick(planner, 4, path=True, edges=1)["phase"] == "fault"


def test_unselected_lane_insertion_during_transport_invalidates_ownership(planner):
    loading(planner)
    state = tick(planner, 2, present=(True, True, True, False), path=True, edges=2)
    assert state["phase"] == "fault" and state["loaded_slot"] is None


def test_failed_unload_cannot_start_a_pending_change(planner):
    loaded(planner)
    tick(planner, 4, "change", "slot1", path=True, filament=True, edges=4)
    report = tick(planner, 5, path=False, filament=True, edges=5)
    assert report["phase"] == "fault" and report["target_slot"] is None
    assert tick(planner, 6, "load", edges=6)["phase"] == "fault"


@pytest.mark.parametrize(
    "missing", ["pause_resume", "filament_switch_sensor filament", "webhooks", "plus4_box box1"]
)
def test_partial_updates_cannot_stand_in_for_full_snapshots(planner, missing):
    loading(planner)
    frame = snapshot(path=True, edges=1)
    del frame[missing]
    assert planner.step(frame, sampled_at=2, now=2)["phase"] == "fault"


@pytest.mark.parametrize(
    "age,stall,limit", [(0, 1, 4), (2, 5, 4), (2, float("inf"), 4), (-1, 3, 4)]
)
def test_invalid_replay_deadlines(age, stall, limit):
    with pytest.raises(ValueError):
        Transport(max_age=age, stall_timeout=stall, operation_timeout=limit)


def test_counter_rollback_and_shutdown_drop_ownership(planner):
    loaded(planner)
    assert "reset" in tick(planner, 4, path=True, filament=True, edges=0)["reason"]
    tick(planner, 5, "reset")
    sample = snapshot()
    sample["webhooks"]["state"] = "shutdown"
    assert planner.step(sample, sampled_at=6, now=6)["phase"] == "fault"


def test_replay_stdin_is_dry_run_only(monkeypatch, capsys):
    lines = [
        {"sampled_at": 0, "now": 0, "status": snapshot(), "action": "select", "slot": "slot1"},
        {"sampled_at": 1, "now": 1, "status": snapshot(), "action": "load"},
        {"action": "power_lost"},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(map(json.dumps, lines))))
    monkeypatch.setattr(
        sys,
        "argv",
        ["replay", "--max-age", "2", "--stall-timeout", "3", "--operation-timeout", "6"],
    )
    transport.main()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["phase"] for r in rows] == ["selected", "entering_path", "fault"]
    assert all(r["dry_run"] is True for r in rows)
