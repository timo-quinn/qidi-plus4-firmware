"""Standalone Klipper object, reactor and native pause doubles. No serial or motion."""

import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from unofficial.box import OBJECTS, plus4_box, plus4_box_guard, plus4_tools, status_report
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
    objects["plus4_box_guard"] = guard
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
        commands=commands,
        printer=printer,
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


def tools_config(bench, options):
    return SimpleNamespace(
        get_printer=lambda: bench.printer,
        error=ValueError,
        get=options.get,
        get_prefix_options=lambda prefix: [key for key in options if key.startswith(prefix)],
    )


@pytest.fixture
def mapped(bench):
    b = bench
    b.macro = {"pending": False}
    b.objects["gcode_macro M600"] = SimpleNamespace(get_status=lambda now: b.macro)
    b.boxes[0].on_sample(0, 0x3E)  # 1A present
    b.box.on_sample(0, 0x26)  # 4A and 4D present. Shared path occupied.
    settings = {"t0": "slot15", "t1": "slot0", "t10": "slot12"}
    b.tools = b.objects["plus4_tools"] = plus4_tools.load_config(tools_config(b, settings))
    b.tools.connect()
    b.tool_state = lambda: b.tools.get_status(b.clock.now)
    b.sd.from_file = False
    b.sd.is_cmd_from_sd = lambda: b.sd.from_file

    def script(line):
        assert line == "M600"
        b.macro["pending"] = True
        b.job("paused")

    b.script = b.objects["gcode"].run_script_from_command = Mock(side_effect=script)

    def call(name, line=None, from_file=False):
        gcmd = SimpleNamespace(
            get_command=lambda: name,
            get_commandline=lambda: line or name,
            get_command_parameters=lambda: {"T": name[1:]} if name.startswith("T") else {},
            error=ValueError,
            respond_info=Mock(),
        )
        b.sd.from_file = from_file
        try:
            b.commands[name](gcmd)
        finally:
            b.sd.from_file = False

    b.call = call
    b.wait()
    return b


@pytest.mark.parametrize(
    "settings",
    [{}, {"t16": "slot1"}, {"t0": "slot16"}, {"t01": "slot0"}, {"t0": "slot1", "t1": "slot1"}],
)
def test_config_rejects_bad_pairs_before_dispatch(bench, settings):
    with pytest.raises(ValueError):
        plus4_tools.load_config(tools_config(bench, settings))


def test_bare_slicer_tool_check_requires_active_sd_and_live_guard(mapped):
    b = mapped
    assert set(b.commands) >= {f"T{i}" for i in range(16)}
    assert b.tool_state()["mapping"] == {"T0": "slot15", "T1": "slot0", "T10": "slot12"}
    assert b.tool_state()["active_tool"] is None
    with pytest.raises(ValueError):
        b.command("GUARD_CHECK")
    b.arm()
    with pytest.raises(ValueError):
        b.call("T0", from_file=True)
    b.job("printing")
    b.call("T0", "t0 ; already loaded", from_file=True)
    for line in ("T0 X5", "T0X1", "N2 T0*1", "T0 P1", "T0 T1", "T0*212"):
        with pytest.raises(ValueError):
            b.call("T0", line, from_file=True)
    with pytest.raises(ValueError):
        b.call("T2", from_file=True)
    with pytest.raises(ValueError):
        b.call("T1")
    b.boxes[0].on_sample(2, 0x3F)
    with pytest.raises(ValueError):
        b.call("T1", from_file=True)
    b.box.on_sample(2, 0x2F)
    with pytest.raises(ValueError):
        b.call("T0", from_file=True)
    b.script.assert_not_called()


def begin_change(b, tool="T1"):
    b.arm()
    b.job("printing")
    b.call(tool, from_file=True)
    b.script.assert_called_once_with("M600")
    assert b.tool_state()["pending_tool"] == tool
    assert b.tool_state()["active_tool"] == "T0"


def resume_before_sd_worker(b):
    # Native RESUME_BASE activates SD before its work timer updates print_stats.
    b.sd.is_active = lambda: True
    b.data["pause_resume"]["is_paused"] = False
    b.pause.pause_command_sent = b.pause.sd_paused = False


def test_supervised_cross_box_change_and_native_resume_order(mapped):
    b = mapped
    begin_change(b)
    assert b.tool_state()["pending_slot"] == "slot0"
    for command in ("T0", "T10", "PLUS_FOUR_TOOL_CLEAR", "PLUS_FOUR_TOOL_CHECK"):
        with pytest.raises(ValueError):
            b.call(command, from_file=command.startswith("T"))
    b.box.on_sample(3, 0x36)
    b.wait()
    assert b.state()["latched"]
    b.boxes[0].on_sample(6, 0x2E)
    b.wait()
    b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    b.macro["pending"] = False
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CHECK")
    b.macro["pending"] = True
    b.call("PLUS_FOUR_TOOL_CHECK")
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CLEAR")
    resume_before_sd_worker(b)
    b.call("PLUS_FOUR_TOOL_CLEAR")
    assert b.tool_state()["active_tool"] == "T1" and b.tool_state()["pending_tool"] is None
    b.script.assert_called_once_with("M600")
    b.macro["pending"] = False
    b.boxes[0].on_sample(9, 0x3E)
    b.wait(3)
    assert b.state()["latched"] and not b.pending
    b.job("printing")
    b.wait()
    assert len(b.pending) == 1
    b.pending.pop()(b.clock.now)
    b.wait()
    assert not b.pending and b.state()["pause_requested"]
    b.pause.cmd_PAUSE.assert_called_once_with(("PAUSE", "PAUSE", {}))


@pytest.mark.parametrize(
    "interruption", ["cancelled", "paused", "new_job", "disconnect", "shutdown"]
)
def test_fault_during_resume_cannot_follow_a_later_print(bench, interruption):
    b = bench
    b.wait()
    b.arm()
    b.job("paused")
    resume_before_sd_worker(b)
    b.box.on_sample(3, 0x37)
    b.wait(1)
    assert b.state()["latched"] and not b.pending
    if interruption in ("disconnect", "shutdown"):
        b.event(interruption)
        b.event("ready")
    elif interruption != "new_job":
        b.job(interruption)
        b.sd.is_active = lambda: False
        b.wait(1)
        b.sd.is_active = lambda: True
    b.job("printing")
    if interruption == "new_job":
        b.objects["print_stats"].print_start_time = 99
    b.wait()
    assert not b.pending and not b.state()["pause_requested"]
    b.pause.cmd_PAUSE.assert_not_called()


def test_same_box_requires_evidence_of_path_release_and_correct_rearm(mapped):
    b = mapped
    begin_change(b, "T10")
    b.box.on_sample(3, 0x2E)  # old lane absent, shared path stayed occupied
    b.wait()
    with pytest.raises(ValueError):
        b.command("ARM", SLOT="slot12", CONFIRM="LOADED")
    b.box.on_sample(5, 0x36)
    b.box.on_sample(6, 0x26)
    b.wait()
    with pytest.raises(ValueError):
        b.arm()
    b.command("ARM", SLOT="slot12", CONFIRM="LOADED")
    b.call("PLUS_FOUR_TOOL_CHECK")
    b.box.on_sample(9, 0x27)
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CHECK")


@pytest.mark.parametrize("event", ["cancelled", "shutdown", "disconnect"])
def test_aborted_change_cannot_leak_across_jobs(mapped, event):
    b = mapped
    begin_change(b)
    if event == "cancelled":
        b.job("cancelled")
        b.call("PLUS_FOUR_TOOL_CLEAR")
    else:
        b.event(event)
    assert b.tool_state()["pending_tool"] is None and b.tool_state()["pending_slot"] is None


def test_tool_summary_strips_unknown_data_and_rejects_unmapped_targets(mapped):
    b = mapped
    begin_change(b)
    assert "plus4_tools" in OBJECTS
    record = b.tool_state()
    status = {"plus4_tools": {**record, "message": "private"}}
    assert status_report(status)["tools"] == record
    status["plus4_tools"]["pending_slot"] = "slot7"
    assert status_report(status)["tools"] is None


def test_failed_pause_and_wrong_job_cannot_erase_request(mapped):
    b = mapped
    b.arm()
    b.job("printing")
    b.script.side_effect = None
    with pytest.raises(ValueError, match="M600"):
        b.call("T1", from_file=True)
    assert b.tool_state()["pending_tool"] == "T1"
    b.macro["pending"] = True
    b.job("paused")
    b.objects["print_stats"].print_start_time = 987
    b.box.on_sample(3, 0x36)
    b.boxes[0].on_sample(3, 0x2E)
    b.wait()
    with pytest.raises(ValueError):
        b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CLEAR")


def test_no_resume_or_clear_without_rearm_and_check(mapped):
    b = mapped
    begin_change(b)
    b.box.on_sample(3, 0x36)
    b.boxes[0].on_sample(3, 0x2E)
    b.wait()
    b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    b.job("printing")
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CLEAR")


@pytest.mark.parametrize("manual_m600", [False, True])
def test_non_tool_pause_requires_the_original_lane_even_when_another_is_mapped(mapped, manual_m600):
    b = mapped
    b.arm()
    b.job("printing")
    b.call("T0", from_file=True)
    b.box.on_sample(3, 0x36)
    b.wait(1)
    b.pending.pop()(b.clock.now)
    b.job("paused")
    b.macro["pending"] = manual_m600
    b.boxes[0].on_sample(4, 0x2E)
    b.wait()
    with pytest.raises(ValueError, match="original"):
        b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    assert b.state()["latched"] and b.tool_state()["active_tool"] is None
    with pytest.raises(ValueError):
        b.command("GUARD_CHECK")
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CHECK")
    b.boxes[0].on_sample(7, 0x3E)
    b.box.on_sample(7, 0x26)
    b.wait()
    b.arm()
    b.command("GUARD_CHECK")
    b.call("PLUS_FOUR_TOOL_CHECK")
    assert b.tool_state()["active_tool"] == "T0"


def test_cancelled_runout_can_reconfigure_an_idle_mapped_lane(mapped):
    b = mapped
    b.arm()
    b.job("printing")
    b.box.on_sample(3, 0x36)
    b.wait(1)
    b.job("cancelled")
    b.boxes[0].on_sample(4, 0x2E)
    b.wait()
    b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    assert b.tool_state()["active_tool"] == "T1"
