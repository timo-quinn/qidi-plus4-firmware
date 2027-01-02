"""Standalone Klipper object, reactor and native pause doubles. No serial or motion."""

import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from unofficial.box import (
    OBJECTS,
    plus4_box,
    plus4_box_guard,
    plus4_box_indicators,
    plus4_tools,
    status_report,
)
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
def bench(request):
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
        is_active=lambda: sd.work_timer is not None,
        work_timer=None,
        must_pause_work=False,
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
    distance = getattr(request, "param", None)
    observe = distance == "observe"
    cfg = SimpleNamespace(
        get_printer=lambda: printer,
        error=ValueError,
        getfloat={"motion_distance": None if observe else distance}.get,
        getboolean={"observe_motion": observe}.get,
    )
    if distance is not None:
        clock.position = 0.0
        objects["mcu"] = SimpleNamespace(estimated_print_time=Mock(side_effect=lambda now: now + 7))
        queue = object()
        objects["extruder"] = SimpleNamespace(
            get_trapq=lambda: queue,
            extruder_stepper=SimpleNamespace(stepper=SimpleNamespace(get_trapq=lambda: queue)),
            find_past_position=Mock(side_effect=lambda print_time: clock.position),
        )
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
        if state == "printing":
            if sd.work_timer is None:
                sd.work_timer = object()
        else:
            sd.work_timer = None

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
        handlers=handlers,
    )


def test_klippy_statistics_only_collects_callable_hooks(bench):
    # Live Klippy gathers these after connect. File-output tests skip the timer.
    for obj in (bench.guard, *bench.boxes):
        hook = getattr(obj, "stats", None)
        if hook is not None:
            active, message = hook(bench.clock.now)
            assert isinstance(active, bool) and isinstance(message, str)


def test_guard_needs_fresh_stable_sample_even_when_every_input_is_low(bench):
    b = bench
    b.box.on_stop()
    b.box.on_ready()
    b.wait()
    with pytest.raises(ValueError, match="two stable seconds"):
        b.arm()
    b.box.on_sample(b.clock.now, 0)
    with pytest.raises(ValueError, match="two stable seconds"):
        b.arm()
    b.wait()
    b.arm()
    assert b.state()["slot"] == "slot15" and b.state()["state"] == "armed"
    assert b.box.get_status(b.clock.now)["motion_edges"] == 0
    b.box.on_sample(b.clock.now, 8)
    b.wait()
    assert b.state()["state"] == "runout"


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
    b.objects["plus4_job"] = SimpleNamespace(get_status=lambda _: {})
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


def test_old_tool_include_without_job_preflight_cannot_connect(mapped):
    del mapped.objects["plus4_job"]
    with pytest.raises(ValueError, match="plus4_job"):
        mapped.tools.connect()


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
    b.sd.work_timer = object()
    b.data["pause_resume"]["is_paused"] = False
    b.pause.pause_command_sent = b.pause.sd_paused = False


def attach_indicators(b, device=DEVICE, guard=True):
    values, writes = {}, []
    cfg = SimpleNamespace(
        get_printer=lambda: b.printer,
        has_section=lambda name: guard and name == "plus4_box_guard",
        get_prefix_sections=lambda prefix: [
            SimpleNamespace(get_name=lambda key=key: key)
            for key in b.objects
            if key.startswith(prefix)
        ],
        getsection=lambda name: {"serial": device.replace("TEST", "TEST" + name[-1])},
        error=ValueError,
    )

    def setup(kind, name):
        assert kind == "digital_out" and name not in values

        def start(initial, shutdown):
            assert initial == shutdown == 0
            values[name] = initial

        def set_digital(when, value):
            assert when > b.clock.now and value != values[name]
            values[name] = value
            writes.append((name, value))

        return SimpleNamespace(
            setup_start_value=start,
            setup_max_duration=Mock(),
            get_mcu=lambda: name.split(":")[0],
            set_digital=set_digital,
        )

    def queue(config, mcu, write):
        assert config is cfg and mcu in {f"mcu_box{i}" for i in range(1, 5)}
        return SimpleNamespace(send_async_request=lambda value: write(b.clock.now + 0.1, value))

    b.objects["pins"] = SimpleNamespace(setup_pin=setup)
    commands = b.commands.copy()
    lights = plus4_box_indicators.BoxIndicators(cfg, queue)
    lights.connect()
    lights.ready()
    assert commands == b.commands
    pairs = (("PA1", "PA2"), ("PB4", "PB5"), ("PA14", "PA15"), ("PC4", "PC5"))
    assert values == {f"mcu_box{i}:{pin}": 0 for i in range(1, 5) for pair in pairs for pin in pair}

    def expect(state, white=None, red=None):
        lights.poll(b.clock.now)
        assert lights.get_status(b.clock.now) == {
            "state": state,
            "white_slot": white,
            "red_slot": red,
        }
        expected = set()
        for color, slot in enumerate((white, red)):
            if slot is not None:
                index, lane = divmod(int(slot[4:]), 4)
                expected.add(f"mcu_box{index + 1}:{pairs[lane][color]}")
        assert {name for name, value in values.items() if value} == expected

    return SimpleNamespace(lights=lights, expect=expect, writes=writes)


def test_indicators_refuse_unguarded_or_retained_boxes(bench):
    with pytest.raises(ValueError, match="guard"):
        attach_indicators(bench, guard=False)
    with pytest.raises(ValueError, match="independent"):
        attach_indicators(bench, DEVICE.replace("stm32f401xc", "QIDI_BOX_V1_1.1.1"))


def test_white_requires_continuous_evidence_and_runout_identifies_lost_lane(bench):
    b = bench
    led = attach_indicators(b)
    b.wait()
    led.expect("off")
    b.arm()
    led.expect("armed", white="slot15")
    b.wait()
    led.expect("armed", white="slot15")
    assert led.writes == [("mcu_box4:PC4", 1)]
    b.job("printing")
    b.box.on_sample(b.clock.now, 0x2F)
    led.expect("off")  # The indicator never latches or pauses on its own.
    assert b.state()["state"] == "armed" and not b.pending
    b.wait(1)
    led.expect("runout", red="slot15")
    b.box.on_sample(b.clock.now, 0x27)
    b.wait()
    led.expect("runout", red="slot15")
    assert len(b.pending) == 1
    b.job("cancelled")
    b.command("DISARM")
    led.expect("off")


@pytest.mark.parametrize("tool,slot", [("T1", "slot0"), ("T10", "slot12")])
def test_guidance_across_only_a_valid_paused_tool_change(mapped, tool, slot):
    b = mapped
    led = attach_indicators(b)
    begin_change(b, tool)
    led.expect("change", white="slot15", red=slot)
    b.macro["pending"] = False
    led.expect("off")
    b.macro["pending"] = True
    b.box.on_sample(b.clock.now, 0x36)
    b.wait()
    led.expect("verify", red=slot)
    if slot == "slot0":
        b.boxes[0].on_sample(b.clock.now, 0x2E)
    else:
        b.box.on_sample(b.clock.now, 0x26)
    b.wait()
    led.expect("verify", red=slot)
    b.command("ARM", SLOT=slot, CONFIRM="LOADED")
    led.expect("ready", white=slot)
    assert [value for _, value in led.writes[-2:]] == [0, 1]
    b.call("PLUS_FOUR_TOOL_CHECK")
    resume_before_sd_worker(b)
    b.call("PLUS_FOUR_TOOL_CLEAR")
    b.macro["pending"] = False
    led.expect("armed", white=slot)
    b.script.assert_called_once_with("M600")


def test_known_empty_printer_switch_marks_lost_lane_until_other_inputs_are_unknown(bench):
    b = bench
    led = attach_indicators(b)
    b.wait()
    b.arm()
    b.data["filament_switch_sensor filament"]["filament_detected"] = False
    b.wait(1)
    led.expect("runout", red="slot15")
    b.boxes[0].get_status = lambda when: {}
    b.wait(1)
    led.expect("off")


@pytest.mark.parametrize("failure", ["offline", "unknown", "switch", "gap", "job"])
def test_indicators_go_dark_on_uncertain_evidence(mapped, failure):
    b = mapped
    led = attach_indicators(b)
    begin_change(b)
    led.expect("change", white="slot15", red="slot0")
    if failure == "offline":
        b.boxes[1].on_stop()
    elif failure == "unknown":
        b.boxes[2].sample = None
    elif failure == "switch":
        b.data["filament_switch_sensor filament"]["enabled"] = False
    elif failure == "gap":
        b.clock.now += 2
    else:
        b.objects["print_stats"].print_start_time += 1
    led.expect("off")
    b.wait()
    led.expect("off")
    assert not b.pending


@pytest.mark.parametrize("event", ["shutdown", "disconnect", "restart"])
def test_indicators_end_with_no_stale_timer_or_lane(bench, event):
    b = bench
    led = attach_indicators(b)
    b.wait()
    b.arm()
    led.expect("armed", white="slot15")
    if event == "restart":
        for callback in b.handlers["gcode:request_restart"]:
            callback(10.0)
        led.expect("off")
        assert led.writes[-1] == ("mcu_box4:PC4", 0)
    else:
        b.event(event)
        # Klipper applies configured MCU shutdown values. No extra queue writes.
        assert len(led.writes) == 1
    assert led.lights.poll(b.clock.now) == b.guard.reactor.NEVER
    assert led.lights.get_status(b.clock.now) == {
        "state": "off",
        "white_slot": None,
        "red_slot": None,
    }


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


def fault_during_initial_seek(b):
    b.arm()
    b.command("GUARD_CHECK")
    # do_resume() registers the work timer before seek() and note_start().
    b.sd.work_timer = object()
    b.box.on_sample(3, 0x3E)
    b.wait(3)
    assert b.state()["latched"] and not b.pending


@pytest.mark.parametrize("previous_cancel", [False, True])
def test_runout_during_initial_seek_pauses_once_after_note_start(mapped, previous_cancel):
    b = mapped
    # Pinned CLEAR_PAUSE after a cancellation does not reset sd_paused.
    b.pause.sd_paused = previous_cancel
    fault_during_initial_seek(b)
    b.job("printing")
    b.wait()
    assert len(b.pending) == 1
    b.pending.pop()(b.clock.now)
    b.wait()
    assert not b.pending and b.state()["pause_requested"]
    b.pause.cmd_PAUSE.assert_called_once_with(("PAUSE", "PAUSE", {}))


@pytest.mark.parametrize(
    "race", ["failed_seek", "cancelled", "replaced", "after_queue", "stopping", "shutdown"]
)
def test_initial_seek_fault_cannot_pause_another_worker(mapped, race):
    b = mapped
    fault_during_initial_seek(b)
    if race == "shutdown":
        b.event("shutdown")
        b.event("ready")
    elif race == "after_queue":
        b.job("printing")
        b.wait()
        b.sd.work_timer = object()
        b.pending.pop()(b.clock.now)
    elif race == "replaced":
        b.sd.work_timer = object()
    elif race == "stopping":
        b.sd.must_pause_work = True
        b.wait(1)
        b.sd.must_pause_work = False
    else:
        b.job("cancelled" if race == "cancelled" else "standby")
        b.wait(1)
    b.job("printing")
    b.wait()
    assert not b.pending and not b.state()["pause_requested"]
    b.pause.cmd_PAUSE.assert_not_called()


@pytest.mark.parametrize(
    "interruption", ["cancelled", "paused", "new_job", "new_worker", "disconnect", "shutdown"]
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
    elif interruption == "new_worker":
        b.sd.work_timer = object()
    elif interruption != "new_job":
        b.job(interruption)
        b.wait(1)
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


def start_watched_job(b):
    b.wait()
    b.arm()
    b.job("printing")
    b.wait(1)
    assert b.state()["motion_active"] and b.state()["motion_advance"] == 0.0


@pytest.mark.parametrize("bench", ["observe"], indirect=True)
def test_observe_motion_records_only_armed_worker_without_a_stall_threshold(bench):
    b = bench
    start_watched_job(b)
    b.boxes[0].on_sample(b.clock.now, 0x1F)
    for position in (7, 3, 7, 9):
        b.clock.position = position
        b.wait(1)
    b.box.on_sample(b.clock.now, 0x07)
    b.wait(1)
    b.clock.position = 11
    b.wait(1)
    b.box.on_sample(b.clock.now, 0x27)
    b.box.on_sample(b.clock.now, 0x07)
    b.wait(1)
    data = b.state()
    assert data["motion_distance"] is None and not b.pending
    assert data["motion_observation"] == {
        "samples": 8,
        "edges": 3,
        "multiple_edge_samples": 1,
        "max_advance": 9.0,
    }
    assert status_report({"plus4_box_guard": data})["guard"] == data
    b.job("paused")
    b.wait(1)
    assert (
        not b.state()["motion_active"]
        and b.state()["motion_observation"] == data["motion_observation"]
    )
    b.clock.position = 100
    b.job("printing")
    b.wait(1)
    assert b.state()["motion_observation"] == {
        "samples": 1,
        "edges": 0,
        "multiple_edge_samples": 0,
        "max_advance": 0.0,
    }
    b.box.on_sample(b.clock.now, 0x17)
    b.wait(1)
    assert b.state()["latched"] and len(b.pending) == 1


@pytest.mark.parametrize("bench", [5.0], indirect=True)
class TestBoxMotion:
    def test_disarmed_guard_cannot_bypass_motion_monitor(self, bench):
        b = bench
        with pytest.raises(ValueError, match="Arm"):
            b.command("GUARD_CHECK")
        b.job("printing")
        b.wait()
        assert not b.state()["motion_active"] and not b.pending
        b.objects["extruder"].find_past_position.assert_not_called()
        b.objects["extruder"].extruder_stepper = None
        with pytest.raises(ValueError, match="stepper"):
            b.guard.connect()

    def test_only_current_extrusion_and_armed_box_count(self, bench):
        b = bench
        led = attach_indicators(b)
        ext = b.objects["extruder"]
        ext.last_position = 10000  # Queued E can be far ahead of the actual print clock.
        b.clock.position = -6.0
        start_watched_job(b)
        b.objects["mcu"].estimated_print_time.assert_called_once_with(b.clock.now)
        ext.find_past_position.assert_called_once_with(b.clock.now + 7)
        led.expect("armed", white="slot15")
        b.clock.position = -1.25
        b.boxes[0].on_sample(b.clock.now, 0x1F)  # Encoder moved on a different Box.
        b.wait(1)
        assert b.state()["motion_advance"] == 4.75
        b.clock.position = -1.0
        b.wait()
        led.expect("runout", red="slot15")
        assert b.state() == {
            "state": "runout",
            "reason": "motion_stall",
            "slot": None,
            "lost_slot": "slot15",
            "latched": True,
            "pause_requested": False,
            "motion_active": False,
            "motion_distance": 5.0,
            "motion_advance": 5.0,
        }
        assert status_report({"plus4_box_guard": b.state()})["guard"] == b.state()
        assert len(b.pending) == 1
        b.pending.pop()(b.clock.now)
        b.clock.position = 300.0
        b.wait()
        assert not b.pending and b.state()["motion_advance"] == 5.0
        b.pause.cmd_PAUSE.assert_called_once_with(("PAUSE", "PAUSE", {}))
        assert "motion_stall" in b.command("GUARD_STATUS").respond_info.call_args.args[0]

    @pytest.mark.parametrize("queue", [None, object()])
    def test_detached_or_reassigned_stepper_invalidates_history(self, bench, queue):
        b = bench
        start_watched_job(b)
        ext = b.objects["extruder"]
        ext.find_past_position.reset_mock()
        ext.extruder_stepper.stepper.get_trapq = lambda: queue
        b.wait()
        ext.find_past_position.assert_not_called()
        assert b.state()["reason"] == "offline" and not b.state()["motion_active"]
        assert len(b.pending) == 1
        b.pending.pop()(b.clock.now)
        b.pause.cmd_PAUSE.assert_called_once_with(("PAUSE", "PAUSE", {}))

    def test_detached_stepper_fails_guard_check_before_sd_dispatch(self, bench):
        b = bench
        b.wait()
        b.arm()
        b.objects["extruder"].extruder_stepper.stepper.get_trapq = lambda: None
        with pytest.raises(ValueError, match="latched"):
            b.command("GUARD_CHECK")
        assert b.state()["reason"] == "offline" and not b.pending

    def test_retraction_edge_does_not_turn_reprime_into_fresh_advance(self, bench):
        b = bench
        b.objects["mcu"].estimated_print_time.side_effect = lambda now: 0.0
        start_watched_job(b)
        for position in (4.0, -3.0, 4.0):
            b.clock.position = position
            b.wait(1)
        assert b.state()["motion_advance"] == 4.0 and not b.pending
        b.clock.position = -3.0
        b.box.on_sample(b.clock.now, 0x07)
        b.wait(1)
        b.clock.position = 4.0
        b.wait(1)
        assert b.state()["motion_advance"] == 0.0
        b.clock.position = 8.75
        b.wait(1)
        assert b.state()["motion_advance"] == 4.75
        b.box.on_sample(b.clock.now, 0x27)
        b.wait(1)
        assert b.state()["motion_advance"] == 0.0 and not b.pending
        b.clock.position = 13.75
        b.wait(1)
        assert b.state()["reason"] == "motion_stall" and len(b.pending) == 1

    def test_recovery_requires_original_lane_and_edge_after_pause(self, mapped):
        b = mapped
        with pytest.raises(ValueError, match="Arm"):
            b.command("GUARD_CHECK")
        start_watched_job(b)
        b.clock.position = 5.1
        b.wait(1)
        b.box.on_sample(b.clock.now, 0x06)  # An edge before native PAUSE is insufficient.
        b.pause.cmd_PAUSE.side_effect = lambda cmd: b.job("paused")
        b.pending.pop()(b.clock.now)
        b.boxes[0].on_sample(b.clock.now, 0x1E)
        b.wait()
        with pytest.raises(ValueError, match="encoder"):
            b.arm()
        with pytest.raises(ValueError, match="latched"):
            b.call("PLUS_FOUR_TOOL_CHECK")
        b.box.on_sample(b.clock.now, 0x26)
        with pytest.raises(ValueError, match="stable"):
            b.arm()
        b.wait()
        with pytest.raises(ValueError, match="original lane"):
            b.command("ARM", SLOT="slot12", CONFIRM="LOADED")
        b.arm()
        b.call("PLUS_FOUR_TOOL_CHECK")
        assert b.state()["motion_advance"] == 0 and b.state()["lost_slot"] is None
        assert b.state()["state"] == "armed" and not b.state()["motion_active"]
        assert b.data["print_stats"]["state"] == "paused"
        b.script.assert_not_called()

    @pytest.mark.parametrize("already_settled", [False, True])
    def test_stall_recovery_needs_edge_after_last_settled_pause(self, bench, already_settled):
        b = bench
        start_watched_job(b)
        b.clock.position = 6.0
        b.wait(1)
        if not already_settled:
            b.data["idle_timeout"]["state"] = "Printing"
        b.pause.cmd_PAUSE.side_effect = lambda cmd: b.job("paused")
        b.pending.pop()(b.clock.now)
        if already_settled:
            # Returning to motion invalidates even a previously fresh edge.
            b.wait()
            b.box.on_sample(b.clock.now, 0x07)
            b.wait(1)
            b.data["idle_timeout"]["state"] = "Printing"
        else:
            # Native pause stops SD dispatch while queued steps can still execute.
            b.box.on_sample(b.clock.now, 0x07)
        b.wait()
        with pytest.raises(ValueError):
            b.arm()
        b.data["idle_timeout"]["state"] = "Ready"
        b.wait()
        with pytest.raises(ValueError, match="encoder"):
            b.arm()
        b.box.on_sample(b.clock.now, 0x27)
        with pytest.raises(ValueError, match="stable"):
            b.arm()
        b.wait()
        b.arm()
        assert b.state()["state"] == "armed"

    def test_replacement_box_uses_its_own_counter_after_a_tool_change(self, mapped):
        b = mapped
        b.box.on_sample(b.clock.now, 0x06)
        b.wait()
        begin_change(b)
        b.box.on_sample(b.clock.now, 0x16)
        b.boxes[0].on_sample(b.clock.now, 0x2E)
        b.wait()
        b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
        b.call("PLUS_FOUR_TOOL_CHECK")
        resume_before_sd_worker(b)
        b.call("PLUS_FOUR_TOOL_CLEAR")
        b.macro["pending"] = False
        b.job("printing")
        b.wait(1)
        assert b.state()["motion_active"]
        b.box.on_sample(b.clock.now, 0x36)  # The original Box is no longer monitored.
        b.clock.position = 5.0
        b.wait(1)
        assert b.state()["lost_slot"] == "slot0" and b.state()["reason"] == "motion_stall"

    def test_baseline_resets_on_worker_change_job_pause_and_disconnect(self, bench):
        b = bench
        start_watched_job(b)
        b.clock.position = 4.0
        b.wait(1)
        assert b.state()["motion_advance"] == 4.0
        b.job("paused")
        b.clock.position += 100
        b.wait()
        assert b.state()["motion_advance"] == 0 and not b.state()["motion_active"]
        resume_before_sd_worker(b)
        b.wait(1)
        b.job("printing")
        b.clock.position += 100
        b.wait(1)
        assert b.state()["motion_advance"] == 0 and b.state()["motion_active"]
        b.sd.work_timer = object()
        b.clock.position += 100
        b.wait(1)
        b.objects["print_stats"].print_start_time = 5
        b.clock.position += 100
        b.wait(1)
        assert b.state()["motion_advance"] == 0 and b.state()["motion_active"]
        assert not b.pending
        b.event("disconnect")
        assert not b.state()["motion_active"] and b.state()["state"] == "disarmed"

    @pytest.mark.parametrize(
        "fault", ["reset", "bad_count", "time", "clock_reset", "position", "io"]
    )
    def test_invalid_history_or_counter_latches_and_pauses(self, bench, fault):
        b = bench
        b.box.on_sample(0, 0x07)
        start_watched_job(b)
        if fault == "reset":
            b.box.motion_edges = 0
        elif fault == "bad_count":
            b.box.motion_edges = None
        elif fault == "time":
            b.objects["mcu"].estimated_print_time.side_effect = lambda _: float("nan")
        elif fault == "clock_reset":
            b.objects["mcu"].estimated_print_time.side_effect = lambda _: 0
        elif fault == "position":
            b.clock.position = float("inf")
        else:
            b.objects["extruder"].find_past_position.side_effect = RuntimeError("read failed")
        b.wait()
        assert b.state()["reason"] == "offline" and len(b.pending) == 1
        b.pending.pop()(b.clock.now)
        b.job("paused")
        b.box.motion_edges = 3
        b.wait()
        with pytest.raises(ValueError, match="Cancel"):
            b.arm()
        b.job("cancelled")
        b.command("DISARM")
        assert b.state()["state"] == "disarmed"


def test_empty_destination_pauses_until_stocked_and_rearmed(mapped):
    b = mapped
    b.boxes[0].on_sample(b.clock.now, 0x3F)
    b.wait()
    begin_change(b)
    assert b.tool_state()["pending_slot"] == "slot0"
    with pytest.raises(ValueError):
        b.call("PLUS_FOUR_TOOL_CHECK")
    b.box.on_sample(b.clock.now, 0x36)
    b.boxes[0].on_sample(b.clock.now, 0x2F)
    b.wait()
    with pytest.raises(ValueError):
        b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    b.boxes[0].on_sample(b.clock.now, 0x2E)
    b.wait()
    b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    b.call("PLUS_FOUR_TOOL_CHECK")
    assert b.tool_state()["active_tool"] == "T1"
    assert b.pause.sd_paused and b.macro["pending"]
    b.script.assert_called_once_with("M600")


def test_indicator_for_empty_future_lane_never_changes_the_loaded_tool(mapped):
    from unofficial.box import status_report

    b = mapped
    report = {"checked": True, "ok": True, "refill_tools": ["T1"], "remaining_tools": ["T1"]}
    b.objects["plus4_job"] = SimpleNamespace(get_status=lambda _: report)
    led = attach_indicators(b)
    b.arm()
    b.job("printing")
    led.expect("armed", white="slot15")  # Current inputs override a delayed report.
    b.boxes[0].on_sample(b.clock.now, 0x3F)
    b.wait(1)
    led.expect("refill", white="slot15", red="slot0")
    lights = led.lights.get_status(b.clock.now)
    assert status_report({"plus4_box_indicators": lights})["indicators"] == lights
    assert not b.pending and b.tool_state()["active_tool"] == "T0"
    b.script.assert_not_called()
    b.job("paused")
    led.expect("armed", white="slot15")
    b.job("printing")
    report["remaining_tools"] = []
    led.expect("armed", white="slot15")
    report["remaining_tools"] = ["T1"]
    b.boxes[0].on_sample(b.clock.now, 0x3E)
    led.expect("armed", white="slot15")


def test_two_empty_lanes_follow_remaining_order_and_live_inputs(mapped):
    b = mapped
    report = {
        "checked": True,
        "ok": True,
        "refill_tools": ["T1", "T10"],
        "remaining_tools": ["T10", "T1"],
    }
    b.objects["plus4_job"] = SimpleNamespace(get_status=lambda _: report)
    led = attach_indicators(b)
    b.arm()
    b.job("printing")
    b.boxes[0].on_sample(b.clock.now, 0x3F)
    b.box.on_sample(b.clock.now, 0x27)
    b.wait(1)
    led.expect("refill", white="slot15", red="slot12")
    b.box.on_sample(b.clock.now, 0x26)
    b.wait(1)
    led.expect("refill", white="slot15", red="slot0")
    assert not b.pending
    b.script.assert_not_called()


def test_supervised_change_tracks_the_path_without_arming_or_resuming(mapped):
    b = mapped
    begin_change(b)

    def stage():
        record = b.tool_state()
        assert status_report({"plus4_tools": record})["tools"] == record
        return record["change_stage"]

    assert stage() == "release"
    b.box.on_sample(b.clock.now, 0x36)  # old Box clear
    b.wait(1)
    assert stage() == "load"
    b.data["filament_switch_sensor filament"]["filament_detected"] = False
    b.boxes[0].on_sample(b.clock.now, 0x2E)
    b.wait(1)
    assert stage() == "filament"
    b.data["filament_switch_sensor filament"]["filament_detected"] = True
    b.wait(1)
    assert stage() == "stabilizing"
    with pytest.raises(ValueError, match="stable"):
        b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    b.wait()
    assert stage() == "confirm"
    assert b.state()["slot"] is None
    b.command("ARM", SLOT="slot0", CONFIRM="LOADED")
    assert stage() == "armed"
    assert b.pause.sd_paused and b.macro["pending"]
    b.script.assert_called_once_with("M600")
    b.call("PLUS_FOUR_TOOL_CHECK")
    resume_before_sd_worker(b)
    b.call("PLUS_FOUR_TOOL_CLEAR")
    assert stage() is None


def test_same_box_change_needs_release_then_fresh_stable_evidence(mapped):
    b = mapped
    begin_change(b, "T10")

    def stage():
        return b.tool_state()["change_stage"]

    b.data["idle_timeout"]["state"] = "Printing"
    assert stage() == "settling"
    b.data["idle_timeout"]["state"] = "Ready"
    b.box.on_sample(b.clock.now, 0x2E)
    b.wait()
    assert stage() == "release"  # old lane absent, same path still occupied
    b.box.on_sample(b.clock.now, 0x3F)
    b.wait()
    assert stage() == "refill"
    b.box.on_sample(b.clock.now, 0x2E)
    b.wait()
    assert stage() == "confirm"
    b.box.on_sample(b.clock.now, 0x0E)  # edge before the next guard poll
    assert stage() == "stabilizing"
    b.wait()
    assert stage() == "confirm"
    b.boxes[0].on_sample(b.clock.now, 0x2E)
    assert stage() == "check"  # two occupied paths
    b.boxes[0].on_sample(b.clock.now, 0x3E)
    b.wait()
    assert stage() == "confirm"
    b.clock.now += 2
    assert stage() == "check"
    b.wait()
    b.objects["print_stats"].print_start_time += 1
    assert stage() == "check"
    assert b.pause.sd_paused and b.state()["slot"] is None


def test_transfer_remembers_original_lane_when_the_guard_latches(mapped):
    b = mapped
    begin_change(b)
    assert b.tool_state()["source_slot"] == "slot15"
    b.box.on_sample(b.clock.now, 0x36)
    b.wait()
    record = b.tool_state()
    assert record["active_tool"] is None and record["source_slot"] == "slot15"
    record["source_slot"] = "slot0"  # destination cannot be the original
    assert status_report({"plus4_tools": record})["tools"] is None
    b.job("cancelled")
    b.call("PLUS_FOUR_TOOL_CLEAR")
    assert b.tool_state()["source_slot"] is None
