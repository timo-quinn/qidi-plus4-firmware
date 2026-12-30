"""Standalone Klipper object, reactor and native pause doubles. No serial or motion."""

import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from unofficial.box import OBJECTS, plus4_box, plus4_box_guard, status_report
from unofficial.box.__main__ import main as cli
from unofficial.box.config import render_config

DEVICE = "/dev/serial/by-id/usb-Klipper_stm32f401xc_TEST-if00"


def test_guard_is_optional_and_shared_by_all_boxes(monkeypatch, capsys):
    devices = [DEVICE.replace("TEST", f"TEST{i}") for i in range(4)]
    assert "plus4_box_guard" not in render_config(devices)
    assert render_config(devices, runout_guard=True).count("[plus4_box_guard]") == 1
    with pytest.raises(ValueError, match="independent"):
        render_config([DEVICE.replace("stm32f401xc", "QIDI_BOX_V1_1.1.1")], runout_guard=True)
    monkeypatch.setattr(sys, "argv", ["box", "--device", DEVICE, "--runout-guard"])
    cli()
    assert capsys.readouterr().out == render_config([DEVICE], runout_guard=True)


@pytest.fixture
def bench():
    objects, handlers, commands = {}, {}, {}
    clock = SimpleNamespace(now=0.0)
    pending = []
    reactor = SimpleNamespace(
        NOW=0.0,
        NEVER=1e30,
        monotonic=lambda: clock.now,
        register_timer=lambda callback, when: callback,
        unregister_timer=Mock(),
        register_callback=pending.append,
    )
    printer = SimpleNamespace(
        lookup_object=objects.get,
        lookup_objects=lambda module: [
            (k, v) for k, v in objects.items() if k.startswith(module + " ")
        ],
        register_event_handler=lambda name, cb: handlers.setdefault(name, []).append(cb),
        get_reactor=lambda: reactor,
        config_error=ValueError,
        load_object=lambda *_: Mock(),
        is_shutdown=lambda: False,
    )

    def event(name):
        for callback in handlers["klippy:" + name]:
            callback()

    def command(name, **params):
        gcmd = SimpleNamespace(
            get_command_parameters=lambda: params,
            get=params.get,
            error=ValueError,
            respond_info=Mock(),
        )
        commands["PLUS_FOUR_BOX_" + name](gcmd)
        return gcmd

    objects["gcode"] = SimpleNamespace(
        register_mux_command=Mock(),
        register_command=lambda name, cb, desc: commands.update({name: cb}),
        create_gcode_command=lambda name, line, args: (name, line, args),
        get_mutex=nullcontext,
    )
    data = {
        "idle_timeout": {"state": "Ready"},
        "print_stats": {"state": "standby"},
        "pause_resume": {"is_paused": False},
        "filament_switch_sensor filament": {"enabled": True, "filament_detected": True},
    }
    for name, values in data.items():
        objects[name] = SimpleNamespace(get_status=lambda now, values=values: values)
    stats = objects["print_stats"]
    stats.print_start_time = None
    pause = objects["pause_resume"]
    pause.pause_command_sent = pause.sd_paused = False
    pause.cmd_PAUSE = Mock()
    sd = objects["virtual_sdcard"] = SimpleNamespace(
        is_active=lambda: data["print_stats"]["state"] == "printing",
        is_cmd_from_sd=lambda: False,
    )
    boxes = []
    for i in range(1, 5):
        name = f"plus4_box box{i}"
        cfg = SimpleNamespace(
            get_name=lambda name=name: name, get_printer=lambda: printer, error=ValueError
        )
        box = objects[name] = plus4_box.load_config_prefix(cfg)
        boxes.append(box)
        box.on_sample(0, 0x27 if i == 4 else 0x3F)
    cfg = SimpleNamespace(get_printer=lambda: printer, error=ValueError)
    guard = plus4_box_guard.load_config(cfg)
    event("connect")
    event("ready")

    def wait(ticks=12):
        for _ in range(ticks):
            clock.now += 0.2
            guard.timer(clock.now)

    def arm():
        command("ARM", SLOT="slot15", CONFIRM="LOADED")

    def job(state):
        data["print_stats"]["state"] = state
        data["pause_resume"]["is_paused"] = state == "paused"
        pause.pause_command_sent = pause.sd_paused = state == "paused"
        stats.print_start_time = 2 if state in ("paused", "printing") else None

    return SimpleNamespace(
        guard=guard,
        command=command,
        arm=arm,
        boxes=boxes,
        box=boxes[-1],
        wait=wait,
        data=data,
        event=event,
        clock=clock,
        state=lambda: guard.get_status(clock.now),
        job=job,
        pause=pause,
        sd=sd,
        pending=pending,
        objects=objects,
    )


def test_manual_arm_and_filtered_moonraker_status(bench):
    b = bench
    assert "plus4_box_guard" in OBJECTS
    assert b.state()["state"] == "disarmed"
    b.command("GUARD_CHECK")
    b.command("GUARD_STATUS").respond_info.assert_called_once()
    with pytest.raises(ValueError):
        b.arm()
    b.wait()
    for params in (
        {"SLOT": "slot15"},
        {"SLOT": "slot15", "CONFIRM": "LOADED", "SPEED": 1},
        {"SLOT": "slot16", "CONFIRM": "LOADED"},
        {"SLOT": "slot14", "CONFIRM": "LOADED"},
    ):
        with pytest.raises(ValueError):
            b.command("ARM", **params)
    b.arm()
    state = b.state()
    assert state == {
        "state": "armed",
        "slot": "slot15",
        "reason": None,
        "latched": False,
        "pause_requested": False,
    }
    report = status_report(
        {"plus4_box_guard": {**state, "private": "secret"}, "plus4_box box4": b.box.get_status(10)}
    )
    assert report["guard"] == state and report["adapter"]["loaded_slot"] is None
    assert (
        status_report({"plus4_box_guard": {"state": "runout", "reason": "private"}})["guard"][
            "reason"
        ]
        is None
    )
    b.command("DISARM")
    assert b.state()["state"] == "disarmed"


@pytest.mark.parametrize(
    "fault",
    [
        "busy",
        "paused",
        "printing",
        "missing",
        "disabled",
        "foreign_path",
        "changed",
        "sd_command",
        "offline",
    ],
)
def test_arm_needs_positive_stable_evidence(bench, fault):
    b = bench
    if fault == "busy":
        b.data["idle_timeout"]["state"] = "Printing"
    if fault in ("printing", "paused"):
        b.job(fault)
    if fault == "missing":
        b.data["filament_switch_sensor filament"]["filament_detected"] = False
    if fault == "disabled":
        b.data["filament_switch_sensor filament"]["enabled"] = False
    if fault == "foreign_path":
        b.boxes[0].on_sample(0, 0x2F)
    if fault == "sd_command":
        b.sd.is_cmd_from_sd = lambda: True
    if fault == "offline":
        b.boxes[2].on_stop()
    b.wait()
    if fault == "changed":
        b.box.on_sample(b.clock.now, 0x07)
    with pytest.raises(ValueError):
        b.arm()
    assert b.state()["state"] == "disarmed" and not b.pending


@pytest.mark.parametrize(
    "fault",
    [
        "swap",
        "lost",
        "path",
        "other_path",
        "path_bounce",
        "filament",
        "disabled",
        "offline",
        "counter_reset",
    ],
)
def test_latches_and_requests_only_one_native_pause(bench, fault):
    b = bench
    b.box.lane_changes[3] = 2
    b.wait()
    b.arm()
    b.job("printing")
    if fault in ("swap", "lost"):
        b.box.on_sample(3, 0x2F)
    if fault == "swap":
        b.box.on_sample(3, 0x27)
    if fault in ("path", "path_bounce"):
        b.box.on_sample(3, 0x37)
    if fault == "path_bounce":
        b.box.on_sample(3, 0x27)
    if fault == "other_path":
        b.boxes[0].on_sample(3, 0x2F)
    if fault == "filament":
        b.data["filament_switch_sensor filament"]["filament_detected"] = False
    if fault == "disabled":
        b.data["filament_switch_sensor filament"]["enabled"] = False
    if fault == "offline":
        b.boxes[2].on_stop()
    if fault == "counter_reset":
        b.box.lane_changes[3] = 0
    b.wait()
    assert b.state()["latched"] and b.state()["slot"] is None
    assert len(b.pending) == 1
    b.pending.pop()(b.clock.now)
    b.wait()
    b.pause.cmd_PAUSE.assert_called_once_with(("PAUSE", "PAUSE", {}))
    assert b.state()["pause_requested"] is True and not b.pending
    with pytest.raises(ValueError):
        b.command("GUARD_CHECK")


@pytest.mark.parametrize(
    "race", ["pause", "cancel", "new_job", "shutdown", "disconnect", "native_pending"]
)
def test_queued_pause_cannot_cross_a_job_or_shutdown(bench, race):
    b = bench
    b.wait()
    b.arm()
    b.job("printing")
    b.box.on_sample(3, 0x2F)
    b.wait(1)
    if race == "pause":
        b.job("paused")
    if race == "cancel":
        b.job("cancelled")
    if race == "new_job":
        b.objects["print_stats"].print_start_time = 4
    if race == "native_pending":
        b.pause.pause_command_sent = True
    if race in ("shutdown", "disconnect"):
        b.event(race)
        assert b.state()["state"] == "disarmed" and b.state()["slot"] is None
    b.pending.pop()(b.clock.now)
    b.pause.cmd_PAUSE.assert_not_called()


def test_manual_paused_replacement_keeps_latch_until_verified(bench):
    b = bench
    b.wait()
    b.arm()
    b.job("paused")
    b.box.on_sample(3, 0x2F)
    with pytest.raises(ValueError):
        b.command("GUARD_CHECK")
    assert b.state()["latched"] and not b.pending
    with pytest.raises(ValueError):
        b.command("DISARM")
    b.box.on_sample(4, 0x27)
    with pytest.raises(ValueError):
        b.arm()
    b.wait()
    b.arm()
    assert b.state()["state"] == "armed" and not b.state()["latched"]
    b.command("GUARD_CHECK")
    b.pause.cmd_PAUSE.assert_not_called()
    b.job("printing")
    with pytest.raises(ValueError):
        b.command("DISARM")
    b.job("cancelled")
    b.wait()
    b.command("DISARM")
    assert b.state()["state"] == "disarmed"


def test_idle_loss_latches_without_requesting_a_pause(bench):
    b = bench
    b.wait()
    b.arm()
    b.box.on_sample(3, 0x37)
    b.wait()
    assert b.state()["latched"] and not b.pending
    b.command("DISARM")
    assert b.state()["state"] == "disarmed"


def test_native_pause_failure_latches_without_retry(bench):
    b = bench
    b.wait()
    b.arm()
    b.job("printing")
    b.pause.cmd_PAUSE.side_effect = RuntimeError("simulated command failure")
    b.box.on_sample(3, 0x2F)
    b.wait(1)
    b.pending.pop()(b.clock.now)
    b.wait()
    assert b.state()["reason"] == "pause_failed"
    assert not b.pending and b.pause.cmd_PAUSE.call_count == 1


def test_encoder_activity_is_normal_and_unrelated_lane_changes_do_not_reassign(bench):
    b = bench
    b.wait()
    b.arm()
    b.job("printing")
    b.box.on_sample(3, 0x07)
    b.boxes[0].on_sample(3, 0x3E)
    b.wait()
    assert b.state()["slot"] == "slot15" and not b.pending
    b.clock.now += 2
    b.wait(1)
    assert b.state()["reason"] == "gap"


def test_rearm_requires_native_and_sd_pause_with_stationary_machine(bench):
    b = bench
    b.wait()
    b.arm()
    b.job("paused")
    b.pause.sd_paused = False
    b.box.on_sample(3, 0x2F)
    b.wait(1)
    b.box.on_sample(4, 0x27)
    b.wait()
    with pytest.raises(ValueError):
        b.arm()
    b.pause.sd_paused = True
    b.data["idle_timeout"]["state"] = "Printing"
    b.wait()
    with pytest.raises(ValueError):
        b.arm()
    assert b.state()["latched"] and not b.pending


def test_arming_uses_all_sixteen_lanes_without_guessing(bench):
    b = bench
    for index in range(16):
        owner, lane = divmod(index, 4)
        for i, box in enumerate(b.boxes):
            box.on_sample(b.clock.now, 0x2F ^ (1 << lane) if i == owner else 0x3F)
        b.wait()
        slot = f"slot{index}"
        b.command("ARM", SLOT=slot, CONFIRM="LOADED")
        assert b.state()["slot"] == slot
        b.command("DISARM")
