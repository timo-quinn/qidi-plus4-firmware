"""Exercise print service boundaries without serial, systemd or a printer."""

import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from unofficial import printer
from unofficial.handover import accessories, candidate, printctl, printing, provision
from unofficial.handover.feed import Loader
from unofficial.handover.feed_rehearsal import BOX as MONITOR
from unofficial.handover.feed_rehearsal import SWITCH, Feed

BOX = "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00"
HOST = "a" * 64
MACHINE = "b" * 32


@pytest.fixture
def profile(tmp_path):
    source = tmp_path / "profile"
    printer.render(
        source,
        stage="commission",
        part_fan="stock",
        x_offset=0,
        y_offset=0,
        z_offset=1,
        calibration={
            "extruder": {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20},
            "heater_bed": {"pid_kp": 30, "pid_ki": 2, "pid_kd": 40},
        },
    )
    printing.provision(tmp_path, source, HOST, MACHINE, BOX)
    return (tmp_path / printing.MANIFEST).read_bytes()


def test_exact_profile_and_passive_box(profile, tmp_path):
    sha = printing.digest(profile)
    settings = printing.validate(profile, sha, HOST, MACHINE, BOX)
    path = candidate.print_config(tmp_path, settings, BOX, sha)
    assert "[include printer/operations.cfg]" in path.read_text()
    assert sha in path.read_text()
    assert "[plus4_job]" in (path.parent / "printer/operations.cfg").read_text()
    monitor = (path.parent / "box.cfg").read_text()
    assert "temperature_sensor" not in monitor
    assert BOX in monitor and "plus4_tools" not in monitor and "manual_stepper" not in monitor
    assert not list((tmp_path / "printer_data/gcodes").iterdir())


@pytest.mark.parametrize(
    "change", ["machine", "host", "box", "pid", "chamber", "beacon", "contents"]
)
def test_wrong_or_incomplete_manifest(profile, change):
    sha = printing.digest(profile)
    doc = json.loads(profile)
    if change in ("machine", "host", "box"):
        doc[change] = "other"
    if change == "pid":
        del doc["settings"]["calibration"]["heater_bed"]
    if change == "beacon":
        doc["settings"]["probe"] = "beacon"
    if change == "chamber":
        doc["settings"]["chamber"] = True
    data = json.dumps(doc).encode()
    with pytest.raises(ValueError):
        printing.validate(
            data, sha if change == "contents" else printing.digest(data), HOST, MACHINE, BOX
        )


@pytest.fixture
def gate():
    obj = {
        "virtual_sdcard": {"file_path": None, "is_active": False},
        "idle_timeout": {"state": "Idle"},
        "pause_resume": {"is_paused": False},
        "gcode_macro M600": {"pending": False},
        "print_stats": {"state": "standby"},
        "heaters": {"available_heaters": ["extruder", "heater_bed"]},
        "extruder": {"temperature": 22, "target": 0},
        "heater_bed": {"temperature": 24, "target": 0},
    }
    handlers = {}
    locked = []
    mutex = SimpleNamespace(
        test=lambda: bool(locked), lock=lambda: locked.append(True), unlock=lambda *a: locked.pop()
    )
    tool = SimpleNamespace(check_busy=lambda t: (0.0, 1.0, True))

    def register(name, handler):
        if handler is None:
            return handlers.pop(name, lambda gcmd: None)
        handlers[name] = handler

    gcode = SimpleNamespace(get_mutex=lambda: mutex, register_command=register)
    device = SimpleNamespace(
        instance=MACHINE, slot=None, preparation={"phase": "idle"}, thermal_wait=None
    )
    heaters = SimpleNamespace(get_status=lambda t: obj["heaters"], _get_temp=lambda now: "T:22")

    def lookup(name, default=None):
        if name == SWITCH:
            return SimpleNamespace(
                get_status=lambda t: obj[name],
                runout_helper=SimpleNamespace(note_filament_present=lambda time, value: None),
            )
        if name == "plus4_handover":
            return device
        if name == "heaters":
            return heaters
        if name == "beacon":
            return default
        if name == "pause_resume":
            return SimpleNamespace(pause_command_sent=False, get_status=lambda t: obj[name])
        if name == "webhooks":
            return SimpleNamespace(register_endpoint=handlers.__setitem__)
        if name == "gcode":
            return gcode
        if name == "toolhead":
            return tool
        return SimpleNamespace(get_status=lambda t: obj[name])

    klippy = SimpleNamespace(
        get_reactor=lambda: SimpleNamespace(monotonic=lambda: 1),
        get_state_message=lambda: ("ok", "ready"),
        lookup_object=lookup,
        add_object=handlers.__setitem__,
        register_event_handler=handlers.__setitem__,
        command_error=ValueError,
    )
    printing.register(klippy, HOST)

    def call(action):
        replies = []
        handlers["plus4/ownership"](SimpleNamespace(send=replies.append, get_str=lambda _: action))
        return replies[0]

    return SimpleNamespace(
        call=call,
        locked=locked,
        obj=obj,
        tool=tool,
        printer=klippy,
        handlers=handlers,
        gcode=gcode,
        device=device,
    )


@pytest.mark.parametrize(
    "case",
    [
        "restart",
        "firmware_restart",
        "heater",
        "moving",
        "paused",
        "selected",
        "busy",
        "stale",
        "other",
        "unknown",
        "station",
        "recovery",
        "closed",
    ],
)
def test_client_restart_checks_machine_under_lock(gate, case):
    calls = []
    args = {}
    gate.printer.get_start_args = lambda: args
    gate.gcode.request_restart = lambda reason: calls.append((reason, list(gate.locked)))
    request = {"instance": MACHINE, "reason": "restart", "sample": 0.8, "profile": HOST}
    if case == "heater":
        gate.obj["extruder"]["target"] = 200
    elif case == "selected":
        gate.obj["virtual_sdcard"]["file_path"] = "job"
    elif case == "moving":
        gate.tool.check_busy = lambda now: (7, 1, False)
    elif case == "paused":
        gate.obj["pause_resume"]["is_paused"] = True
    elif case == "busy":
        gate.locked.append(True)
    elif case == "stale":
        request["sample"] = -1
    elif case == "other":
        request["instance"] = "other"
    elif case == "station":
        gate.device.colours = SimpleNamespace(station=object(), phase="idle")
    elif case == "recovery":
        gate.device.colours = SimpleNamespace(station=None, phase="fault")
    elif case in ("unknown", "firmware_restart"):
        request["reason"] = case
    replies = []
    req = SimpleNamespace(
        get_str=request.__getitem__,
        get_float=request.__getitem__,
        error=ValueError,
        get_client_connection=lambda: SimpleNamespace(is_closed=lambda: case == "closed"),
        send=replies.append,
    )
    invoke = gate.handlers["plus4/restart"]
    if case in ("restart", "firmware_restart"):
        invoke(req)
        assert calls == [(case, [True])] and gate.locked and replies == [{"accepted": case}]
        assert args["plus4_previous"] == MACHINE
        with pytest.raises(ValueError):
            invoke(req)
        assert len(calls) == 1
    else:
        with pytest.raises(ValueError):
            invoke(req)
        assert not calls and not replies and not args and bool(gate.locked) == (case == "busy")


@pytest.mark.parametrize(
    "case", ["ok", "other", "printing", "disconnected", "wrong-profile", "warm"]
)
@pytest.mark.parametrize("hold", [False, True])
def test_panel_maintenance_rechecks_connection_under_lock(gate, case, hold):
    gate.device.panel = "2.1.3"
    gate.device.state = "fault" if case == "disconnected" else "connected"
    gate.obj["plus4_panel"] = {
        "profile": "2.1.1" if case == "wrong-profile" else "2.1.3",
        "instance": "d" * 32 if case == "other" else "c" * 32,
        "job": int(case == "printing"),
    }
    if case == "warm":
        gate.obj["extruder"]["temperature"] = 200
    args = {}
    calls = []
    gate.printer.get_start_args = lambda: args
    gate.gcode.request_restart = lambda reason: calls.append((reason, list(gate.locked)))
    params = {
        "instance": MACHINE,
        "reason": "restart",
        "sample": 0.8,
        "profile": HOST,
        "panel": "c" * 32,
    }
    replies = []
    req = SimpleNamespace(
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        error=ValueError,
        get_client_connection=lambda: SimpleNamespace(is_closed=lambda: False),
        send=replies.append,
    )
    if hold:
        params["ticket"] = "e" * 32
    invoke = gate.handlers["plus4/panel_hold" if hold else "plus4/panel_restart"]
    if case == "ok":
        invoke(req)
        if hold:
            assert gate.locked and replies == [{"held": "e" * 32}] and not calls
            gate.handlers["plus4/reject_power"](req)
            assert not gate.locked and replies[-1] == {"released": True}
        else:
            assert calls == [("restart", [True])] and replies == [{"accepted": "restart"}]
    else:
        with pytest.raises(ValueError):
            invoke(req)
        assert not calls and not replies and not args and not gate.locked


@pytest.mark.parametrize("sealed", [True, False])
def test_host_power_reservation_survives_supervisor_seal(gate, sealed):
    params = {"instance": MACHINE, "profile": HOST, "sample": 0.8, "ticket": "a" * 32}
    replies = []
    req = SimpleNamespace(
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        error=ValueError,
        get_client_connection=lambda: SimpleNamespace(is_closed=lambda: False),
        send=replies.append,
    )
    hold = gate.handlers["plus4/hold_power"]
    release = gate.handlers["plus4/reject_power"]
    gate.obj["heater_bed"]["temperature"] = 65
    with pytest.raises(ValueError):
        hold(req)
    assert not gate.locked
    gate.obj["heater_bed"]["temperature"] = 25
    hold(req)
    assert gate.locked and replies == [{"held": "a" * 32}]
    params["ticket"] = "b" * 32
    with pytest.raises(ValueError):
        release(req)
    params["ticket"] = "a" * 32
    if sealed:
        assert gate.call("seal")["sealed"]
        with pytest.raises(ValueError):
            release(req)
        assert gate.locked
    else:
        release(req)
        assert not gate.locked


def test_refuse_inflight_and_keep_lock_through_final_stop(gate):
    gate.locked.append(True)
    assert not gate.call("seal")["sealed"]
    assert gate.locked.pop()
    assert gate.call("inspect")["idle"] and not gate.locked
    assert gate.call("seal") == {"profile": HOST, "idle": True, "sealed": True}
    assert gate.call("seal")["sealed"] and gate.locked == [True]


@pytest.mark.parametrize(
    ("key", "field", "value"),
    [
        ("virtual_sdcard", "is_active", True),
        ("virtual_sdcard", "file_path", "part.gcode"),
        ("print_stats", "state", "paused"),
        ("print_stats", "state", "printing"),
        ("pause_resume", "is_paused", True),
        ("gcode_macro M600", "pending", True),
        ("idle_timeout", "state", "Printing"),
        ("extruder", "target", 1),
        ("heater_bed", "temperature", 45),
        ("heater_bed", "temperature", float("nan")),
        ("extruder", "temperature", 0),
        ("heaters", "available_heaters", ["extruder"]),
        ("extruder", "target", None),
    ],
)
def test_refuse_unsafe_restore_without_disrupting_job(gate, key, field, value):
    gate.obj[key][field] = value
    assert gate.call("seal") == {"profile": HOST, "idle": False, "sealed": False}
    assert not gate.locked


@pytest.mark.parametrize("busy", [(2, 1, True), (1, 2, False)])
def test_pending_motion_refused(gate, busy):
    gate.tool.check_busy = lambda t: busy
    assert not gate.call("seal")["sealed"] and not gate.locked


@pytest.mark.parametrize(
    "body",
    [
        b"G1 X12\nPRINT_END\n",
        b"PRINT_START\n",
        b"PRINT_START\nPRINT_END\nM104 S220\n",
        b"PRINT_START\nPRINT_START\nEND_PRINT\n",
        b"PRINT_START\nEND_PRINT",
    ],
)
def test_reject_incomplete_lifecycle_and_discard_copy(tmp_path, monkeypatch, body):
    src = tmp_path / "test.gcode"
    src.write_bytes(body)
    out = tmp_path / "printer_data/gcodes"
    out.mkdir(parents=True)
    monkeypatch.setattr(printctl, "free_bytes", lambda _: 2**30)
    with pytest.raises(ValueError):
        printctl.stage(tmp_path, src)
    assert not list(out.iterdir())


def test_accessory_profile_is_explicit_and_digest_bound(profile, tmp_path):
    previous = printing.digest(profile)
    printing.provision(
        tmp_path, tmp_path / "profile", HOST, MACHINE, BOX, panel="2.1.3", slot="slot2"
    )
    data = (tmp_path / printing.MANIFEST).read_bytes()
    sha = printing.digest(data)
    with pytest.raises(ValueError, match="digest"):
        printing.validate(data, previous, HOST, MACHINE, BOX)
    settings = printing.validate(data, sha, HOST, MACHINE, BOX)
    path = candidate.print_config(
        tmp_path, settings, BOX, sha, **printing.accessories(json.loads(data))
    )
    config = path.read_text()
    assert "[plus4_panel]" in config and "panel: 2.1.3" in config
    assert "[plus4_box_guard]" in config and "slot: slot2" in config
    assert "step_pin" not in (path.parent / "box.cfg").read_text()
    assert "plus4_lane" not in config


@pytest.mark.parametrize(
    "key,value",
    [
        ("panel", "2.1.1"),
        ("panel", True),
        ("box_environment", 1),
        ("box_environment", False),
        ("box_environment", "True"),
        ("slot", "slot4"),
        ("slot", 1),
        ("slot", "slot0\n[extra]"),
        ("feed", True),
    ],
)
def test_reject_unknown_accessories(profile, key, value):
    doc = json.loads(profile)
    doc[key] = value
    data = json.dumps(doc).encode()
    with pytest.raises(ValueError):
        printing.validate(data, printing.digest(data), HOST, MACHINE, BOX)


@pytest.fixture
def feeder(gate):
    from itertools import count

    p = gate.printer
    p.get_start_args = lambda: {"debugoutput": "packets"}
    ticks = count(1, 0.02)
    p.get_reactor = lambda: SimpleNamespace(monotonic=lambda: next(ticks))
    gate.tool.wait_moves = lambda: None
    gate.obj["webhooks"] = {"state": "ready"}
    gate.obj["plus4_box_guard"] = {"state": "disarmed", "latched": False}
    gate.obj[MONITOR] = {
        "online": True,
        "motion_mode": "polling",
        "auto_insert": False,
        "motion_edges": 0,
        "path_occupied": False,
        "path_changes": 0,
        "present": [False, True, False, False],
        "lane_changes": [0] * 4,
    }
    gate.obj[SWITCH] = {"enabled": True, "filament_detected": False}
    steps = []
    drive = SimpleNamespace(
        commanded_pos=0, do_enable=steps.append, do_move=lambda pos, **kw: steps.append(pos)
    )
    lookup = p.lookup_object

    def devices(name):
        if name == "plus4_box_drive plus4_lane1":
            return drive
        obj = lookup(name)
        if name == "webhooks":
            obj.get_status = lambda t: gate.obj[name]
        obj.pause_command_sent = False
        return obj

    p.lookup_object = devices
    return SimpleNamespace(printer=p, steps=steps, drive=drive, obj=gate.obj, feed=Feed(p, "slot1"))


def test_no_feeding_with_live_mcus(feeder):
    feeder.printer.get_start_args = dict
    with pytest.raises(ValueError, match="file output"):
        Feed(feeder.printer, "slot1")


def test_feed_limit_and_no_restart(feeder):
    with pytest.raises(ValueError, match="limit"):
        feeder.feed.run(lambda step: None)
    assert feeder.steps == [
        True,
        0.25,
        False,
        True,
        0.5,
        False,
        True,
        0.75,
        False,
        True,
        1.0,
        False,
    ]
    with pytest.raises(ValueError, match="new feed"):
        feeder.feed.run(lambda step: None)
    assert len(feeder.steps) == 12


@pytest.mark.parametrize(
    "fault",
    ["path", "encoder", "swap", "offline", "switch", "heat", "disable", "pause", "job", "motor"],
)
def test_stop_at_first_bad_sample(feeder, fault):
    def inject(_):
        box = feeder.obj[MONITOR]
        if fault == "path":
            box.update(path_changes=2)
        if fault == "encoder":
            box.update(path_changes=1, path_occupied=True)
        if fault == "swap":
            box["lane_changes"][1] += 2
        if fault == "offline":
            box["online"] = False
        if fault == "switch":
            feeder.obj[SWITCH]["filament_detected"] = True
        if fault == "heat":
            feeder.obj["extruder"]["target"] = 200
        if fault == "disable":
            feeder.obj[SWITCH]["enabled"] = False
        if fault == "pause":
            feeder.obj["pause_resume"]["is_paused"] = True
        if fault == "job":
            feeder.obj["virtual_sdcard"]["file_path"] = "part.gcode"

    if fault == "motor":

        def fail(*a, **kw):
            raise ValueError("drive fault")

        feeder.drive.do_move = fail
    with pytest.raises(ValueError):
        feeder.feed.run(inject)
    assert feeder.feed.phase == "fault" and feeder.feed.increments == 1
    assert feeder.steps[-1] is False


@pytest.mark.parametrize("now,deadline_clock", [(0.5, 120.5), (144.0, 24.0)])
def test_panel_clock_and_missing_chamber(monkeypatch, tmp_path, now, deadline_clock):
    # Each clock has its own positive epoch even on a freshly booted runner.
    from unofficial.screen import bench
    from unofficial.screen.session import _Session, _Transcript

    monkeypatch.setattr(bench, "monotonic", lambda: deadline_clock)
    monkeypatch.setattr(
        accessories,
        "time",
        SimpleNamespace(
            clock_gettime=lambda clock: now, CLOCK_MONOTONIC_RAW=14, monotonic=bench.monotonic
        ),
    )
    status = {
        "webhooks": {"state": "ready"},
        "plus4_panel": {"profile": "2.1.3", "instance": "c" * 32, "job": 0},
        "extruder": {"temperature": 22},
        "heater_bed": {"temperature": 23},
        "heater_generic chamber": {},
        "temperature_sensor chamber_probe": {"temperature": 24},
    }
    result = {"eventtime": now - 0.1, "status": status}
    monkeypatch.setattr(printctl, "request", lambda *a, **kw: result)
    session = _Session("2.1.3", "2.1.3", controls=True)

    def cycle():
        return accessories.cycle(
            session, _Transcript({"reply_hex": "6603ffffff"}), tmp_path, threading.Event()
        )

    assert cycle()["properties"] == 3
    with pytest.raises(ValueError, match="Stale"):
        cycle()
    result["eventtime"] = now + 1
    with pytest.raises(ValueError, match="Stale"):
        cycle()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pseudo-terminal and serial exclusivity")
def test_panel_thread_exclusive_serial_and_disconnect(monkeypatch, gate):
    import select

    import serial

    from unofficial.screen.protocol import END, PAGE_QUERY

    master, slave = os.openpty()
    original = serial.Serial
    path = os.ttyname(slave)

    def open_panel(device, speed, **opts):
        assert device == "/dev/ttyS1" and speed == 115200 and opts["exclusive"]
        return original(path, speed, **opts)

    monkeypatch.setattr(serial, "Serial", open_panel)

    def query(work, method, **params):
        assert method == "objects/query"
        return {
            "eventtime": time.clock_gettime(time.CLOCK_MONOTONIC_RAW),
            "status": {
                "webhooks": {"state": "ready"},
                "plus4_panel": {"profile": "2.1.3", "instance": "c" * 32, "job": 0},
                "extruder": {"temperature": 22},
                "heater_bed": {"temperature": 23},
                "temperature_sensor chamber_probe": {"temperature": 24},
            },
        }

    monkeypatch.setattr(printctl, "request", query)
    events = gate.handlers
    device = accessories.Accessories(
        SimpleNamespace(
            get={"panel": "2.1.3"}.get,
            get_printer=lambda: gate.printer,
        )
    )
    assert "plus4/panel_resume" in events

    def receive(until):
        data = b""
        while until not in data:
            assert select.select([master], [], [], 3)[0]
            data += os.read(master, 512)
        return data

    try:
        device.start()
        assert receive(PAGE_QUERY) == PAGE_QUERY
        os.write(master, b"\x66\x03" + END)
        assert b"n0.val=22" + END in receive(b"n2.val=24" + END)
        # GLOBAL can omit the edge. A short motor-off frame must never
        # dispatch a command or permanently disconnect the display.
        os.write(master, b"\x65\x03\x02" + END)
        assert receive(PAGE_QUERY) == PAGE_QUERY
        os.write(master, b"\x66\x03" + END)
        assert b"n0.val=22" + END in receive(b"n2.val=24" + END)
        assert receive(PAGE_QUERY) == PAGE_QUERY
        assert device.state == "connected"
        # Invalid page must close the link, never replay the event.
        os.write(master, b"\x66\xff" + END)
        for _ in range(200):
            if device.state == "fault":
                break
            time.sleep(0.01)
        assert device.state == "fault"
        with original(path, 115200, exclusive=True):
            pass
    finally:
        events["klippy:disconnect"]()
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize("change", ["clock", "instance", "slot", "paused", "armed", "occupied"])
def test_trace_load_is_read_only_and_aborts_on_changed_conditions(
    feeder, monkeypatch, tmp_path, change
):
    from copy import deepcopy

    state = feeder.obj
    state["plus4_handover"] = {"instance": "a" * 32, "slot": "slot1", "trace_source": "d" * 64}
    clock = [10.0]

    def query(work, method, objects, timeout):
        assert method == "objects/query"
        return {"eventtime": clock[0], "status": {key: deepcopy(state[key]) for key in objects}}

    monkeypatch.setattr(printctl, "request", query)
    monkeypatch.setattr(
        printctl,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            clock_gettime=lambda _: clock[0],
            CLOCK_MONOTONIC_RAW=4,
            sleep=lambda _: None,
        ),
    )
    trace = printctl.trace_load(tmp_path)
    row = next(trace)
    assert row["action"] == "select" and row["slot"] == "slot1"
    assert set(row["status"]) == {"webhooks", "print_stats", "pause_resume", MONITOR, SWITCH}
    if change != "clock":
        clock[0] += 0.1
    if change == "instance":
        state["plus4_handover"]["instance"] = "b" * 32
    if change == "slot":
        state["plus4_handover"]["slot"] = "slot0"
    if change == "paused":
        state["pause_resume"]["is_paused"] = True
    if change == "armed":
        state["plus4_box_guard"]["state"] = "armed"
    if change == "occupied":
        state[MONITOR]["path_occupied"] = True
    with pytest.raises(ValueError):
        next(trace)


def test_panel_startup_and_fault_after_readiness(monkeypatch, gate):
    from unofficial import remote_agent

    printer = gate.printer
    for name, (version, chip, clock, _) in remote_agent.BOARDS.items():
        gate.obj[name] = {
            "mcu_version": version,
            "mcu_constants": {"MCU": chip, "CLOCK_FREQ": clock, "PWM_MAX": 255},
        }
    config = SimpleNamespace(
        get={"profile": HOST, "panel": "2.1.3"}.get, get_printer=lambda: printer, error=ValueError
    )
    monkeypatch.setitem(sys.modules, "printing", printing)
    monkeypatch.setitem(sys.modules, "accessories", accessories)
    installed = []
    monkeypatch.setitem(
        sys.modules, "run_log", SimpleNamespace(install=lambda *args: installed.append(args))
    )
    calls = []
    handlers = {}
    timers = []
    monkeypatch.setattr(candidate, "notify", calls.append)
    monkeypatch.setattr(accessories.Accessories, "start", lambda self: calls.append("started"))
    printer.request_exit = calls.append
    printer.get_start_args = lambda: {"apiserver": printing.SOCKET}
    printer.get_reactor = lambda: SimpleNamespace(
        NOW=0, NEVER=100, monotonic=lambda: 1, register_timer=lambda fn, t: timers.append(fn)
    )
    printer.register_event_handler = lambda event, callback: handlers.setdefault(event, []).append(
        callback
    )

    def launch():
        handlers.clear()
        link = candidate.load_config(config)
        assert installed.pop() == (printer, link.instance, HOST)
        for ready in handlers["klippy:ready"]:
            ready()
        assert timers[-1](1) == 2 and calls.pop() == "started"
        assert not calls
        return link

    link = launch()
    link.state = "fault"
    assert timers[-1](2) == 100 and calls.pop() == "error_exit"
    link = launch()
    link.state = "connected"
    assert timers[-1](2) == 5 and calls == [b"READY=1", b"WATCHDOG=1"]
    link.state = "fault"
    assert timers[-1](5) == 8 and calls[-1] == b"WATCHDOG=1"
    for callback in handlers["klippy:shutdown"]:
        callback()
    assert link.stop.is_set()


def test_guard_only_accepts_the_commissioned_lane():
    confirmed = []
    handlers = {"PLUS_FOUR_BOX_ARM": confirmed.append}

    def register(name, callback):
        old = handlers.pop(name, None)
        if callback:
            handlers[name] = callback
        return old

    printer = SimpleNamespace(lookup_object=lambda _: SimpleNamespace(register_command=register))
    accessories.Accessories(
        SimpleNamespace(get={"slot": "slot2"}.get, get_printer=lambda: printer, error=ValueError)
    )
    command = handlers["PLUS_FOUR_BOX_ARM"]
    with pytest.raises(ValueError, match="commissioned"):
        command(SimpleNamespace(get={"SLOT": "slot0"}.get, error=ValueError))
    correct = SimpleNamespace(get={"SLOT": "slot2"}.get)
    command(correct)
    assert confirmed == [correct]


def calibration():
    return {
        "machine": MACHINE,
        "box": BOX,
        "slot": "slot2",
        "rotation_distance": 13.6,
        "invert_dir": True,
        "path_max_mm": 8,
        "total_max_mm": 40,
        "gap_mm": 4,
        "step_mm": 1,
        "trace_sha256": "c" * 64,
    }


@pytest.mark.parametrize(
    "key,value",
    [
        ("machine", "a" * 32),
        ("box", "other"),
        ("slot", "slot1"),
        ("rotation_distance", float("nan")),
        ("step_mm", 0),
        ("gap_mm", True),
        ("total_max_mm", 8),
        ("invert_dir", 1),
        ("path_max_mm", float("inf")),
        ("trace_sha256", ""),
        ("unknown", 5),
    ],
)
def test_reject_unsafe_feed_manifest(profile, key, value):
    doc = json.loads(profile)
    doc.update(slot="slot2", feed=dict(calibration(), **{key: value}))
    data = json.dumps(doc).encode()
    with pytest.raises(ValueError):
        printing.validate(data, printing.digest(data), HOST, MACHINE, BOX)


def test_feed_only_enables_selected_pins(profile, tmp_path):
    doc = json.loads(profile)
    doc.update(slot="slot2", feed=calibration())
    data = json.dumps(doc).encode()
    sha = printing.digest(data)
    settings = printing.validate(data, sha, HOST, MACHINE, BOX)
    cfg = candidate.print_config(
        tmp_path, settings, BOX, sha, **printing.accessories(doc)
    ).read_text()
    assert cfg.count("[plus4_handover plus4_lane") == 1 and "plus4_lane2]" in cfg
    assert "dir_pin: !mcu_box1:PC11" in cfg and "step_pin: mcu_box1:PC12" in cfg
    assert "manual_stepper" not in cfg


@pytest.fixture
def loader(feeder):
    from copy import deepcopy

    p = feeder.printer
    clock = [10.0]

    def pause(until):
        clock[0] = until

    p.get_reactor = lambda: SimpleNamespace(monotonic=lambda: clock[0], pause=pause)
    lookup = p.lookup_object
    feeder.drive.do_set_position = lambda x: None

    def find(name):
        if name == "plus4_handover plus4_lane1":
            return feeder.drive
        if name == MONITOR:
            return SimpleNamespace(changed=1, get_status=lambda _: deepcopy(feeder.obj[name]))
        return lookup(name)

    p.lookup_object = find
    cfg = SimpleNamespace(
        get_printer=lambda: p, get=lambda _: json.dumps(dict(calibration(), slot="slot1"))
    )
    feeder.loader = Loader(cfg, "slot1", "owner")
    feeder.clock = clock
    feeder.client = SimpleNamespace(is_closed=lambda: False)
    return feeder


@pytest.mark.parametrize(
    "fault",
    [
        "abort",
        "lost",
        "counter",
        "heat",
        "swap",
        "sensor",
        "stall",
        "path",
        "total",
        "timeout",
        "early",
        "no-edge",
        "motor",
    ],
)
def test_calibrated_load_latches_and_disables(loader, fault):
    box = loader.obj[MONITOR]

    def simulate(target, **params):
        loader.steps.append(target)
        if fault == "motor":
            raise ValueError("stopped")
        if fault == "abort":
            loader.loader.cancel = True
        if fault == "lost":
            loader.client.is_closed = lambda: True
        if fault == "heat":
            loader.obj["heater_bed"]["target"] = 50
        if fault == "swap":
            box["lane_changes"][1] += 2
        if fault == "counter":
            box["path_changes"] += 2
        if fault == "sensor":
            loader.obj[SWITCH]["enabled"] = False
        if fault == "early":
            loader.obj[SWITCH]["filament_detected"] = True
        if fault == "timeout":
            loader.clock[0] += 2
        if fault in ("path", "total"):
            box["motion_edges"] += 1
        if fault in ("total", "no-edge"):
            box.update(path_changes=1, path_occupied=True)

    loader.drive.do_move = simulate
    with pytest.raises(ValueError):
        loader.loader.run(loader.client)
    assert loader.loader.phase == "fault"
    limit = {"stall": 4, "path": 8, "total": 40}.get(fault, 1)
    assert loader.steps == [*range(1, limit + 1), False]
    with pytest.raises(ValueError):
        loader.loader.run(loader.client)
    assert len(loader.steps) == limit + 1


def test_qualified_load_rejects_repeat_until_empty_reset(loader):
    box = loader.obj[MONITOR]

    def advance(target, **params):
        box.update(path_occupied=True, path_changes=1, motion_edges=int(target))
        loader.obj[SWITCH]["filament_detected"] = target == 2

    loader.drive.do_move = advance
    loader.loader.run(loader.client)
    assert loader.loader.phase == "awaiting_confirmation" and loader.steps == [False]
    with pytest.raises(ValueError):
        loader.loader.run(loader.client, reset=True)
    box.update(path_occupied=False, path_changes=2)
    loader.obj[SWITCH]["filament_detected"] = False
    loader.loader.run(loader.client, reset=True)
    assert loader.loader.phase == "idle" and loader.steps == [False]


@pytest.mark.parametrize(
    "fault", ["digest", "counter", "slot", "gap", "encoder", "early", "short", "source", None]
)
def test_manual_trace_must_replay_one_uninterrupted_lane(loader, tmp_path, fault):
    from copy import deepcopy

    rows = []
    for i in range(4):
        status = {
            n: deepcopy(loader.obj[n])
            for n in (MONITOR, SWITCH, "webhooks", "pause_resume", "print_stats")
        }
        status[MONITOR].update(
            trace_source=printing.trace_source(MACHINE, BOX, "slot1"),
            path_changes=int(i >= 2),
            path_occupied=i >= 2,
            motion_edges=max(i - 1, 0),
        )
        status[SWITCH]["filament_detected"] = i == 3
        rows.append({"now": i / 4, "sampled_at": i / 4, "status": status})
    rows[0].update(slot="slot1", action="select")
    rows[1].update(action="load")
    if fault == "source":
        rows[1]["status"][MONITOR]["trace_source"] = "f" * 64
    if fault == "slot":
        rows[0]["slot"] = "slot0"
    if fault == "counter":
        rows[2]["status"][MONITOR]["lane_changes"][1] = 2
    if fault == "encoder":
        rows[3]["status"][MONITOR]["motion_edges"] = 1
    if fault == "early":
        rows[2]["status"][SWITCH]["filament_detected"] = True
    if fault == "gap":
        rows[3].update(now=5, sampled_at=5)
    if fault == "short":
        rows.pop()
    trace = tmp_path / "load.jsonl"
    trace.write_text("\n".join(map(json.dumps, rows)))
    values = dict(calibration(), slot="slot1", trace_sha256=printing.digest(trace.read_bytes()))
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps(values))
    if fault == "digest":
        trace.write_bytes(trace.read_bytes() + b"\n")
    if fault:
        with pytest.raises(ValueError):
            provision.qualify(path, trace, MACHINE, BOX, "slot1")
    else:
        assert provision.qualify(path, trace, MACHINE, BOX, "slot1") == values


@pytest.mark.parametrize(
    "change",
    [
        "expiry",
        "other_job",
        "rearm",
        "position",
        "file",
        "pause",
        "manual",
        "latch",
        "offline",
        "replay",
        "valid",
        "external-valid",
        "external-direct",
        "external-direct-replaced",
        "external-disabled",
        "external-missing",
        "external-replaced",
        "external-path",
        "external-offline",
        "external-motion",
        "external-crossing",
        "external-manual",
    ],
)
def test_touchscreen_permission_bound_to_one_pause(change):
    from contextlib import nullcontext

    issued = []
    clock = [5.0]
    devices = SimpleNamespace(state="connected", instance="service", slot="slot2")
    mutex = nullcontext()
    mutex.test = lambda: False
    stats = SimpleNamespace(
        print_start_time=2.0, last_pause_time=3.0, get_status=lambda _: {"state": "paused"}
    )
    sd = SimpleNamespace(current_file=object(), file_position=16, is_active=lambda: False)
    guard = SimpleNamespace(slot=devices.slot, reason=None, epoch=object())
    manual = {"pending": False}
    objects = {
        "webhooks": SimpleNamespace(register_endpoint=lambda *a: None),
        "gcode": SimpleNamespace(get_mutex=lambda: mutex, run_script_from_command=issued.append),
        "print_stats": stats,
        "pause_resume": SimpleNamespace(is_paused=True, sd_paused=True, pause_command_sent=True),
        "virtual_sdcard": sd,
        "plus4_box_guard": guard,
        "plus4_job": SimpleNamespace(get_status=lambda _: {"checked": True, "ok": True}),
        "gcode_macro M600": SimpleNamespace(get_status=lambda _: manual),
    }
    printer = SimpleNamespace(
        lookup_object=objects.__getitem__,
        get_reactor=lambda: SimpleNamespace(monotonic=lambda: clock[0]),
        get_state_message=lambda: ("ok", "ready"),
    )
    if change.startswith("external-"):
        devices.slot = None
        del objects["plus4_box_guard"]
        sensor = {"enabled": True, "filament_detected": True}
        box = {"online": True, "path_occupied": False, "path_changes": 0, "motion_edges": 0}
        helper = SimpleNamespace(filament_present=True)

        def edge(now, value):
            helper.filament_present = value
            sensor["filament_detected"] = value

        helper.note_filament_present = edge
        objects[SWITCH] = SimpleNamespace(get_status=lambda _: sensor, runout_helper=helper)
        objects[MONITOR] = SimpleNamespace(get_status=lambda _: box)
    if change.startswith("external-direct"):
        devices.uart_only = True
        del objects[MONITOR]
    gate = accessories.ResumeGate(printer, devices)
    params = {"job": 2000000, "sample": 4.9, "action": "permit", "instance": "service"}
    req = SimpleNamespace(
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        get_int=params.__getitem__,
        send=lambda result: None,
        error=ValueError,
    )
    gate.handle(req)
    params.update(action="resume", token=gate.status(5.0))
    clock[0] = 6.0
    if change == "external-disabled":
        sensor["enabled"] = False
    if change == "external-missing":
        sensor["filament_detected"] = False
    if change == "external-path":
        box["path_occupied"] = True
    if change in ("external-replaced", "external-direct-replaced"):
        helper.note_filament_present(5.1, False)
        assert not sensor["filament_detected"]
        helper.note_filament_present(5.5, True)
        assert sensor["filament_detected"]
    if change == "external-motion":
        box["motion_edges"] += 2
    if change == "external-crossing":
        box["path_changes"] += 2
    if change == "external-offline":
        box["online"] = False
    if change == "external-manual":
        manual["pending"] = True
    if change == "expiry":
        clock[0] = 20.0
    if change == "other_job":
        stats.print_start_time = 2.2
    if change == "rearm":
        guard.epoch = object()
    if change == "position":
        sd.file_position = 17
    if change == "file":
        sd.current_file = object()
    if change == "pause":
        stats.last_pause_time = 4.0
    if change == "manual":
        manual["pending"] = True
    if change == "latch":
        guard.reason = "changed"
    if change == "offline":
        devices.state = "fault"
    if change != "replay":
        params["sample"] = clock[0] - 0.1
    if change in ("valid", "external-valid", "external-direct"):
        gate.handle(req)
        assert issued == ["RESUME"]
        params["sample"] = 6.0
    with pytest.raises(ValueError):
        gate.handle(req)
    assert issued == (
        ["RESUME"] if change in ("valid", "external-valid", "external-direct") else []
    )


def test_cold_load_handles_decimal_steps_without_passing_decimal_to_klipper(loader):
    box = loader.obj[MONITOR]
    loader.loader.limits.update(step_mm=0.3, gap_mm=0.3, path_max_mm=1.2, total_max_mm=1.5)

    def advance(target, **params):
        assert type(target) is float
        loader.steps.append(target)
        box["motion_edges"] += 1
        if target >= 1.2:
            box.update(path_occupied=True, path_changes=1)
        loader.obj[SWITCH]["filament_detected"] = target == 1.5

    loader.drive.do_move = advance
    loader.loader.run(loader.client)
    assert loader.steps == [0.3, 0.6, 0.9, 1.2, 1.5, False]
    assert loader.loader.phase == "awaiting_confirmation"
    assert type(loader.loader.travel) is float


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX staging permissions")
@pytest.mark.parametrize("action", ["start", "prepare-start", "prepare-auto"])
def test_staging_refusal_removes_unsent_private_copy(tmp_path, monkeypatch, action):
    src = tmp_path / "part.gcode"
    src.write_bytes(b"PRINT_START\nPRINT_END\n")
    folder = tmp_path / "printer_data/gcodes"
    folder.mkdir(parents=True)

    def request(work, method, **kwargs):
        assert method == "objects/query"
        return {
            "status": {
                "webhooks": {"state": "ready"},
                "print_stats": {"state": "standby"},
                "pause_resume": {"is_paused": False},
                "virtual_sdcard": {"file_path": None, "is_active": False},
                "idle_timeout": {"state": "Ready"},
                "gcode_macro M600": {"pending": False},
                "bed_mesh": {"mesh_matrix": [[0]]},
                "toolhead": {"homed_axes": "xyz"},
                "z_tilt": {"applied": True},
            }
        }

    monkeypatch.setattr(printctl, "request", request)

    def reject(name):
        assert (folder / name).read_bytes() == src.read_bytes()
        raise ValueError("expired")

    with pytest.raises(ValueError, match="expired"):
        printctl.operate(tmp_path, action, src, staged=reject)
    assert not list(folder.iterdir())


@pytest.fixture
def preparation(gate, monkeypatch, tmp_path):
    gate.obj["bed_mesh"] = {"mesh_matrix": [[42]]}
    gate.obj["z_tilt"] = {"applied": False}
    axes = {"homed_axes": ""}
    gate.tool.get_status = lambda t: axes
    gate.tool.wait_moves = lambda: None
    gate.commands = []
    gate.closed = False
    gate.after = lambda command: None
    gate.sample = 0.5

    def execute(command):
        assert gate.locked
        gate.commands.append(command)
        if command == "BED_MESH_CLEAR":
            gate.obj["bed_mesh"] = {"mesh_matrix": [[]], "probed_matrix": [[]]}
        if command == "G28":
            axes["homed_axes"] = "xyz"
            gate.obj["idle_timeout"]["state"] = "Printing"
        if command == "Z_TILT_ADJUST":
            gate.obj["z_tilt"]["applied"] = True
        if command == "BED_MESH_CALIBRATE":
            mesh = [[0.0] * 9 for _ in range(9)]
            gate.obj["bed_mesh"] = {
                "mesh_matrix": [[0.0] * 25 for _ in range(25)],
                "probed_matrix": mesh,
            }
        gate.after(command)

    gate.gcode.run_script_from_command = execute

    def request(work, method, **params):
        if method == "objects/query":
            return {
                "eventtime": gate.sample,
                "status": {
                    "plus4_handover": {"instance": MACHINE, "preparation": gate.device.preparation}
                },
            }
        assert method == "plus4/prepare"
        replies = []
        gate.handlers[method](
            SimpleNamespace(
                get_str=params.get,
                get_float=params.__getitem__,
                error=ValueError,
                send=replies.append,
                get_client_connection=lambda: SimpleNamespace(is_closed=lambda: gate.closed),
            )
        )
        return replies[0]

    monkeypatch.setattr(printctl, "request", request)
    gate.run = lambda action="prepare": printctl.operate(tmp_path, action)
    return gate


def test_cold_preparation_runs_under_one_lock_and_consumes_request(preparation):
    gate = preparation
    assert gate.run()["phase"] == "complete"
    assert gate.commands == [
        "BED_MESH_CLEAR",
        "G28",
        "Z_TILT_ADJUST",
        "G28 Z",
        "BED_MESH_CALIBRATE",
    ]
    assert not gate.locked
    gate.obj["idle_timeout"]["state"] = "Ready"
    with pytest.raises(ValueError):
        gate.run()
    assert len(gate.commands) == 5


@pytest.mark.parametrize(
    "fault",
    [
        "busy",
        "seal",
        "heated",
        "motion",
        "paused",
        "armed",
        "latched",
        "beacon",
        "stale",
        "different",
        "selected",
    ],
)
def test_prepare_refuses_before_any_command(preparation, fault):
    gate = preparation
    if fault == "busy":
        gate.locked.append(True)
    elif fault == "seal":
        assert gate.call("seal")["sealed"]
    elif fault == "heated":
        gate.obj["heater_bed"]["target"] = 60
    elif fault == "motion":
        gate.tool.check_busy = lambda t: (5, 0, False)
    elif fault == "paused":
        gate.obj["pause_resume"]["is_paused"] = True
    elif fault in ("armed", "latched"):
        gate.device.slot = "slot0"
        gate.obj["plus4_box_guard"] = {
            "state": "armed" if fault == "armed" else "disarmed",
            "latched": fault == "latched",
        }
    elif fault == "beacon":
        lookup = gate.printer.lookup_object
        gate.printer.lookup_object = lambda name, *args: (
            object() if name == "beacon" else lookup(name, *args)
        )
    elif fault == "stale":
        gate.sample = -10
    elif fault == "different":
        gate.device.instance = "another"
    elif fault == "selected":
        gate.obj["virtual_sdcard"]["file_path"] = "test.gcode"
    with pytest.raises(ValueError):
        gate.run()
    assert not gate.commands
    assert bool(gate.locked) == (fault in ("seal", "busy"))


@pytest.mark.parametrize(
    "fault",
    [
        "abort-prepare",
        "cancel",
        "cooldown",
        "disconnect",
        "target",
        "timeout",
        "tram",
        "home",
        "mesh",
        "invalid",
        "exception",
    ],
)
def test_interruption_stops_preparation_and_never_leaves_a_new_mesh(preparation, fault):
    gate = preparation

    def disturb(command):
        if command == "G28" and fault == "home":
            gate.tool.get_status = lambda t: {"homed_axes": "xy"}
        if command == "Z_TILT_ADJUST":
            if fault == "tram":
                gate.obj["z_tilt"]["applied"] = False
            if fault == "exception":
                raise ValueError("Probe error")
        if command != "BED_MESH_CALIBRATE":
            return
        if fault == "mesh":
            gate.obj["bed_mesh"]["probed_matrix"] = [[0.0]]
        elif fault == "invalid":
            gate.obj["bed_mesh"]["mesh_matrix"][1][1] = float("nan")
        else:
            if fault == "disconnect":
                gate.closed = True
            elif fault == "target":
                gate.obj["extruder"]["target"] = 200
            elif fault == "timeout":
                gate.printer.get_reactor = lambda: SimpleNamespace(monotonic=lambda: 1801)
            else:
                gate.sample = 1
                assert gate.run(fault)["phase"] == "stopping"
            with pytest.raises(ValueError):
                gate.handlers["probe:update_results"]([])
            raise ValueError("Probe stopped")

    gate.after = disturb
    with pytest.raises(ValueError):
        gate.run()
    assert not gate.locked and gate.device.preparation["phase"] == "fault"
    assert gate.commands[-1] == {
        "home": "G28",
        "tram": "Z_TILT_ADJUST",
        "exception": "Z_TILT_ADJUST",
    }.get(fault, "BED_MESH_CLEAR")
    assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    gate.handlers["probe:update_results"]([])


@pytest.mark.parametrize(
    "condition",
    [
        "ok",
        "busy",
        "different",
        "replay",
        "stale",
        "moved",
        "wrong_file",
        "heating",
        "disconnected",
        "changed_mode",
        "cancel_overtakes_start",
    ],
)
def test_private_remote_start_rechecks_idle_and_binds_identity(gate, condition):
    params = {
        "instance": MACHINE,
        "sample": 0.9,
        "action": "start",
        "filename": "tmpjob.gcode",
        "uid": "job-71",
        "print_time": 42.0,
    }
    gate.tool.get_status = lambda t: {"print_time": 42.0}
    gate.device.colours = None
    replies = []
    commands = []

    def issue(command):
        assert gate.locked
        commands.append(command)

    gate.gcode.run_script_from_command = issue
    if condition == "busy":
        gate.locked.append(True)
    if condition == "different":
        params["instance"] = "another"
    if condition == "stale":
        params["sample"] = 2
    if condition == "moved":
        params["print_time"] = 40
    if condition == "wrong_file":
        params["filename"] = "part.gcode"
    if condition == "heating":
        gate.obj["heater_bed"]["target"] = 65
    if condition == "changed_mode":
        params["action"] = "start-auto"
    req = SimpleNamespace(
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        error=ValueError,
        send=replies.append,
        get_client_connection=lambda: SimpleNamespace(
            is_closed=lambda: condition == "disconnected"
        ),
    )
    if condition == "cancel_overtakes_start":
        gate.handlers["plus4/remote_barrier"](req)
        assert replies.pop() == {"accepted": True}
    start = gate.handlers["plus4/remote_start"]
    if condition in ("ok", "replay"):
        start(req)
        assert replies == [{"accepted": "start"}]
        assert commands == ["SDCARD_PRINT_FILE FILENAME=tmpjob.gcode"]
        assert gate.device.remote_job == ("tmpjob.gcode", "job-71")
        if condition == "replay":
            with pytest.raises(ValueError):
                start(req)
            assert len(commands) == 1
    else:
        with pytest.raises(ValueError):
            start(req)
        assert not commands
    assert bool(gate.locked) == (condition == "busy")


@pytest.mark.parametrize(
    ("action", "condition", "command"),
    [
        ("pause", "ok", "PAUSE"),
        ("resume", "ok", "RESUME"),
        ("cancel", "ok", "CANCEL_PRINT"),
        ("pause", "another", None),
        ("pause", "wrong_uid", None),
        ("pause", "busy", None),
        ("resume", "manual", None),
        ("resume", "latched", None),
        ("resume", "inactive", None),
        ("cancel", "local", None),
        ("resume", "stale", None),
        ("cancel", "exchange", "ABORT"),
    ],
)
def test_remote_control_checks_exact_selected_job(gate, action, condition, command):
    device = gate.device
    gate.handlers["klippy:ready"]()
    device.remote_job = None if condition == "local" else ("tmpjob.gcode", "request-74")
    device.colours = None
    gate.obj["print_stats"]["state"] = "paused" if action == "resume" else "printing"
    gate.obj["gcode_macro M600"]["pending"] = condition == "manual"
    paused = action == "resume" and condition != "inactive"
    sd = SimpleNamespace(
        is_active=lambda: action != "resume",
        current_file=SimpleNamespace(
            name="/tmp/other.gcode" if condition == "another" else "/tmp/tmpjob.gcode"
        ),
    )
    pause = SimpleNamespace(is_paused=paused, sd_paused=paused, pause_command_sent=paused)
    lookup = gate.printer.lookup_object
    gate.printer.lookup_object = lambda name: {"virtual_sdcard": sd, "pause_resume": pause}.get(
        name, lookup(name)
    )
    if condition == "latched":
        device.slot = "slot1"
        gate.obj["plus4_box_guard"] = {"latched": True, "state": "runout", "slot": "slot1"}
    if condition == "exchange":
        device.colours = SimpleNamespace(phase="cutting", abort=False, file=sd.current_file)
    if condition in ("busy", "exchange"):
        gate.locked.append(True)
    params = {
        "instance": MACHINE,
        "sample": 0.9 if condition != "stale" else -5,
        "action": action,
        "uid": "request-74" if condition != "wrong_uid" else "another",
    }
    commands = []
    gate.gcode.run_script_from_command = commands.append
    replies = []
    req = SimpleNamespace(
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        error=ValueError,
        send=replies.append,
        get_client_connection=lambda: SimpleNamespace(is_closed=lambda: False),
    )
    handle = gate.handlers["plus4/remote_control"]
    if command:
        handle(req)
        assert replies == [{"accepted": action}]
        if command == "ABORT":
            assert device.colours.abort and not commands
        else:
            assert commands == [command] and not gate.locked
        with pytest.raises(ValueError):
            handle(req)
    else:
        with pytest.raises(ValueError):
            handle(req)
        assert not commands


@pytest.mark.parametrize("fault", ["slot", "colour", "invalid-name", "busy", "hot"])
def test_integrated_preparation_rejects_before_motion(preparation, monkeypatch, tmp_path, fault):
    gate = preparation
    gate.device.colours = None
    if fault == "slot":
        gate.device.slot = "slot0"
    if fault == "colour":
        gate.device.colours = object()
    if fault == "busy":
        gate.locked.append(True)
    if fault == "hot":
        gate.obj["heater_bed"]["temperature"] = 62
    monkeypatch.setattr(
        printctl, "stage", lambda *a: "../tmp1.gcode" if fault == "invalid-name" else "tmp1.gcode"
    )
    with pytest.raises(ValueError):
        printctl.operate(tmp_path, "prepare-start", tmp_path / "test.gcode")
    assert not gate.commands


@pytest.mark.parametrize(
    "change",
    ["position", "modified", "disconnected", "replaced", "no-change", "lost-panel", "new-panel"],
)
def test_prepare_start_requires_same_untouched_selection(
    preparation, monkeypatch, tmp_path, change
):
    from unofficial.printer import job, plus4_job

    monkeypatch.setitem(sys.modules, "extras.plus4_job", plus4_job)
    monkeypatch.setitem(sys.modules, "extras.plus4_job_check", job)
    gate = preparation
    gate.device.colours = None
    staged = tmp_path / "tmp123.gcode"
    staged.write_bytes(b"PRINT_START BED=50 HOTEND=205\nM83\nPRINT_END\n")
    monkeypatch.setattr(printctl, "stage", lambda *args: staged.name)
    sd = SimpleNamespace(
        current_file=None,
        file_position=0,
        is_active=lambda: False,
        get_status=lambda t: gate.obj["virtual_sdcard"],
    )
    sd._reset_file = lambda: setattr(sd, "current_file", None)
    check = SimpleNamespace(chamber=False, _lines=lambda f, size: iter(f))
    objects = {"virtual_sdcard": sd, "plus4_job": check}
    panel = {"instance": "c" * 32, "profile": "2.1.3", "job": 0}
    objects["plus4_panel"] = SimpleNamespace(get_status=lambda t: panel)
    gate.device.state = "connected"
    gate.device.panel = "2.1.3"
    lookup = gate.printer.lookup_object
    gate.printer.lookup_object = lambda key, *a: objects.get(key) or lookup(key, *a)

    with staged.open("r+", encoding="ascii") as selected:

        def after(command):
            if command == "M23 " + staged.name:
                sd.current_file = selected
                gate.obj["virtual_sdcard"]["file_path"] = staged.name
            if command == "BED_MESH_CALIBRATE":
                if change == "modified":
                    selected.seek(0, 2)
                    selected.write("; revised\n")
                    selected.flush()
                elif change == "position":
                    sd.file_position = 1
                elif change == "disconnected":
                    gate.closed = True
                elif change == "replaced":
                    sd.current_file = object()
                elif change == "lost-panel":
                    gate.device.state = "fault"
                elif change == "new-panel":
                    panel["instance"] = "d" * 32

        gate.after = after
        if change == "no-change":
            assert printctl.operate(tmp_path, "prepare-start", staged)["phase"] == "started"
            assert gate.commands[-1] == "M24"
        else:
            with pytest.raises(ValueError):
                printctl.operate(
                    tmp_path,
                    "prepare-start",
                    staged,
                    panel=printctl.PanelStart(MACHINE, "c" * 32, gate.sample),
                )
            assert "M24" not in gate.commands
            assert gate.commands[-1] == "BED_MESH_CLEAR"
            assert (sd.current_file is not None) == (change == "replaced")
        assert not gate.locked


def test_dashboard_shutdown_ignores_gcode_lock_but_requires_matching_instance(gate):
    events = []
    gate.printer.invoke_shutdown = events.append
    gate.locked.append(True)
    handler = gate.handlers["plus4/emergency_stop"]
    replies = []

    def dispatch(instance):
        handler(SimpleNamespace(get_str=lambda _: instance, error=ValueError, send=replies.append))

    with pytest.raises(ValueError):
        dispatch("old")
    assert not events
    dispatch(MACHINE)
    assert events and replies == [{"shutdown": True}]
    assert gate.locked == [True]


@pytest.mark.parametrize("command", ["M109", "M190", "TEMPERATURE_WAIT"])
def test_dashboard_interrupt_breaks_native_wait_without_continuing_sd_macro(gate, command):
    device = gate.device
    device.loader = device.colours = None
    device.thermal_wait = None
    native = gate.printer.lookup_object
    sd = SimpleNamespace(is_cmd_from_sd=lambda: True, current_file=object())
    events = []
    heaters = SimpleNamespace(
        _get_temp=lambda now: "T:22", turn_off_all_heaters=lambda: events.append("off")
    )
    gate.printer.lookup_object = lambda name: {"heaters": heaters, "virtual_sdcard": sd}.get(
        name, native(name)
    )

    def interrupt(instance=MACHINE, sample=1, action="breakheater"):
        gate.handlers["plus4/interrupt"](
            SimpleNamespace(
                get_str={"instance": instance, "action": action}.__getitem__,
                get_float=lambda _: sample,
                error=ValueError,
                send=lambda response: events.append(response["accepted"]),
            )
        )

    def warm(gcmd):
        status = gate.handlers["print_stats_manager"].get_status(1)
        assert (
            status["main_status"]
            == {
                "M109": "extruder_heating",
                "M190": "bed_heating",
                "TEMPERATURE_WAIT": "chamber_heating",
            }[command]
        )
        assert status["sub_status"] == "Heating"
        if not events:
            with pytest.raises(ValueError):
                interrupt("stale")
            with pytest.raises(ValueError):
                interrupt(sample=0)
            interrupt()
            if command != "M109":
                heaters._get_temp(1)

    commands = dict.fromkeys(["M109", "M190", "TEMPERATURE_WAIT"], warm)

    def register(name, handler):
        prev = commands.pop(name, None)
        if handler:
            commands[name] = handler
        return prev

    gate.gcode.register_command = register
    gate.handlers["klippy:ready"]()
    gcmd = SimpleNamespace(error=ValueError, get={"SENSOR": "heater_generic chamber"}.get)
    with pytest.raises(ValueError, match="interrupted"):
        commands[command](gcmd)
        events.append("continued")
    assert events == ["off", True]
    assert device.thermal_wait is None
    assert gate.handlers["print_stats_manager"].get_status(1)["main_status"] == "ready"
    interrupt()
    commands[command](gcmd)
    assert events == ["off", True, True]


@pytest.mark.parametrize("phase", ["cutting", "to_inlet", "printing", "idle"])
def test_dashboard_macro_break_targets_active_box_operations(gate, phase):
    device = gate.device
    device.loader = (
        SimpleNamespace(phase=phase, last=0.5, cancel=False) if phase == "to_inlet" else None
    )
    device.colours = None if device.loader else SimpleNamespace(phase=phase, last=0.5, abort=False)
    gate.handlers["klippy:ready"]()
    handler = gate.handlers["plus4/interrupt"]

    def send(stamp, action):
        handler(
            SimpleNamespace(
                get_str={"instance": MACHINE, "action": action}.__getitem__,
                get_float=lambda _: stamp,
                error=ValueError,
                send=lambda response: None,
            )
        )
        return device.loader.cancel if device.loader else device.colours.abort

    assert not send(0.4, "breakmacro")
    assert not send(0.9, "breakheater")
    assert send(1, "breakmacro") == (phase in ("cutting", "to_inlet"))


@pytest.mark.parametrize("waiting", [True, False])
def test_local_cancel_falls_through_if_wait_finished_in_flight(monkeypatch, tmp_path, waiting):
    requests = []

    def request(work, method, **params):
        requests.append(method)
        if method == "objects/query":
            return {
                "status": {"plus4_handover": {"instance": MACHINE, "thermal_wait": 1}},
                "eventtime": 2,
            }
        if method == "plus4/interrupt":
            assert params == {
                "instance": MACHINE,
                "sample": 2,
                "action": "breakheater",
                "timeout": 3,
            }
            return {"accepted": True, "wait_interrupted": waiting}
        assert params == {"script": "CANCEL_PRINT"}

    monkeypatch.setattr(printctl, "request", request)
    assert printctl.operate(tmp_path, "cancel") == {"accepted": "cancel"}
    assert requests == ["objects/query", "plus4/interrupt"] + ([] if waiting else ["gcode/script"])


@pytest.mark.parametrize(
    "change",
    [
        "complete",
        "cancelled",
        "paused",
        "printing",
        "error",
        "replaced",
        "locked",
        "selected",
        "stale",
        "instance",
        "pause",
        "hot",
        "active",
    ],
)
def test_clear_finished_file_rechecks_selection_and_session_under_lock(gate, change):
    device = gate.device
    device.remote_job = ("tmpjob.gcode", "req")
    gate.obj["print_stats"].update(
        state=change if change in ("cancelled", "paused", "printing", "error") else "complete",
        filename="new.gcode" if change == "replaced" else "tmpjob.gcode",
    )
    gate.obj["pause_resume"]["is_paused"] = change == "pause"
    gate.obj["extruder"]["target"] = 200 if change == "hot" else 0
    if change == "locked":
        gate.locked.append(True)
    old = gate.printer.lookup_object
    sd = SimpleNamespace(
        current_file=object() if change == "selected" else None,
        is_active=lambda: change == "active",
    )
    gate.printer.lookup_object = lambda name: sd if name == "virtual_sdcard" else old(name)
    commands = []

    def run(command):
        assert gate.locked
        commands.append(command)

    gate.gcode.run_script_from_command = run
    params = {
        "filename": "tmpjob.gcode",
        "instance": MACHINE if change != "instance" else "other",
        "sample": 1 if change != "stale" else -3,
    }
    replies = []
    request = SimpleNamespace(
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        error=ValueError,
        send=replies.append,
    )
    handler = gate.handlers["plus4/clear_finished"]
    if change in ("complete", "cancelled"):
        handler(request)
        assert commands == ["SDCARD_RESET_FILE"] and replies == [{"cleared": True}]
        assert device.remote_job is None
    else:
        with pytest.raises(ValueError):
            handler(request)
        assert not replies and not commands and device.remote_job
    assert bool(gate.locked) == (change == "locked")


@pytest.mark.parametrize(
    "change",
    ["ok", "wrong_job", "wrong_panel", "early", "stale", "repeated", "off", "pause", "bad_type"],
)
def test_touchscreen_warmup_cancel_binds_current_panel_job_and_wait(gate, change):
    panel = SimpleNamespace(last=0.2, get_status=lambda t: {"job": 7, "instance": "screen"})
    gate.device.panel = None if change == "off" else "2.1.3"
    gate.device.thermal_wait = 0.6
    gate.obj["print_stats"]["state"] = "printing"
    native = gate.printer.lookup_object
    sd = SimpleNamespace(current_file=object(), is_active=lambda: True, is_cmd_from_sd=lambda: True)
    gate.printer.lookup_object = lambda name: {"virtual_sdcard": sd, "plus4_panel": panel}.get(
        name, native(name)
    )
    stopped = []
    native("heaters").turn_off_all_heaters = lambda: stopped.append(True)
    gate.handlers["klippy:ready"]()
    params = {"action": "cancel", "value": 1, "instance": "screen", "sample": 0.9, "job": 7}
    if change == "wrong_job":
        params["job"] = 8
    if change == "wrong_panel":
        params["instance"] = "old"
    if change == "early":
        params["sample"] = 0.4
    if change == "stale":
        params["sample"] = -4
    if change == "repeated":
        panel.last = 0.9
    if change == "pause":
        params["action"] = "pause"
    if change == "bad_type":
        params["value"] = True
    replies = []
    req = SimpleNamespace(get_dict=lambda _: params, error=ValueError, send=replies.append)
    handle = gate.handlers["plus4/panel_interrupt"]
    if change == "ok":
        handle(req)
        assert replies == [{"wait_interrupted": True}] and stopped == [True]
        with pytest.raises(ValueError):
            handle(req)
    else:
        with pytest.raises(ValueError):
            handle(req)
        assert not replies and not stopped


@pytest.mark.parametrize(
    "fault",
    [
        "missing-plan",
        "occupied",
        "absent",
        "counter",
        "encoder",
        "inlet",
        "outside",
        "low-lift",
        "disconnect",
        "modified",
        "abort",
        "ok",
    ],
)
def test_prepare_auto_requires_unchanged_clear_supply_and_measured_travel(
    preparation, monkeypatch, tmp_path, fault
):
    from unofficial.handover import colours
    from unofficial.printer import job, plus4_job

    monkeypatch.setitem(sys.modules, "extras.plus4_job", plus4_job)
    monkeypatch.setitem(sys.modules, "extras.plus4_job_check", job)
    gate = preparation
    staged = tmp_path / "tmp123.gcode"
    staged.write_bytes(b"PRINT_START BED=50 HOTEND=205\nT1\nT0\nPRINT_END\n")
    monkeypatch.setattr(printctl, "stage", lambda *args: staged.name)
    sd = SimpleNamespace(
        current_file=None,
        file_position=0,
        is_active=lambda: False,
        get_status=lambda t: gate.obj["virtual_sdcard"],
    )
    sd._reset_file = lambda: setattr(sd, "current_file", None)
    check = SimpleNamespace(chamber=False, _lines=lambda f, size: iter(f))
    data = {
        "present": [fault != "absent", True, False, False],
        "lane_changes": [0] * 4,
        "online": True,
        "path_changes": 0,
        "motion_edges": 0,
    }
    switch = {"filament_detected": False}
    guard = SimpleNamespace(
        slot=None,
        reason=None,
        get_status=lambda t: {"state": "disarmed", "latched": False},
        _observe=lambda t, require_filament: (
            {},
            [0] if fault == "occupied" else [],
            [0],
            [(tuple(data["lane_changes"]), data["motion_edges"])],
        ),
    )
    objects = {
        "virtual_sdcard": sd,
        "plus4_job": check,
        "plus4_box_guard": guard,
        colours.BOX: SimpleNamespace(changed=-5, get_status=lambda t: data),
        colours.SWITCH: SimpleNamespace(get_status=lambda t: switch),
    }
    lookup = gate.printer.lookup_object
    gate.printer.lookup_object = lambda key, *a: objects.get(key) or lookup(key, *a)
    c = colours.Colours.__new__(colours.Colours)
    gate.device.colours = c
    gate.device.slot = "slot0"
    gate.device.loader = None
    c.lookup = gate.printer.lookup_object
    c.guard = guard
    c.job = check
    c.reactor = gate.printer.get_reactor()
    c.phase = "idle"
    c.tool = gate.tool
    c.automatic = {"engage_mm": 0.5}
    if fault != "missing-plan":
        c.automatic["prepare"] = {"area": [8, 8, 25, 25], "travel_z": 8}
    c.profile = {"automatic": c.automatic, "tools": {"T0": "slot0", "T1": "slot1"}, "hotend": 205}
    c.path = SimpleNamespace(points={"entry": (10, 10)}, z=1)
    pos = [26 if fault == "outside" else 21, 22, 7.5 if fault == "low-lift" else 5, 3]
    gate.tool.get_position = lambda: pos.copy()
    moves = []
    feeds = []
    with staged.open("r+", encoding="ascii") as selected:

        def move(target, speed):
            assert gate.locked and speed == 5 and target[3] == 3
            moves.append(target)
            pos[:] = target
            if fault == "disconnect":
                gate.closed = True
            if fault == "modified":
                selected.seek(0, 2)
                selected.write("; revised\n")
                selected.flush()
            if fault == "abort":
                gate.sample = 1
                assert gate.run("abort-prepare") == {"phase": "stopping", "step": "entry"}

        def after(command):
            if command == "M23 " + staged.name:
                sd.current_file = selected
                gate.obj["virtual_sdcard"]["file_path"] = staged.name
            if command == "Z_TILT_ADJUST":
                if fault == "counter":
                    data["lane_changes"][0] += 2
                if fault == "encoder":
                    data["motion_edges"] += 1
                if fault == "inlet":
                    switch["filament_detected"] = True

        def feed(selection, stamp, plan, client):
            assert gate.locked and selection is sd.current_file is selected
            assert stamp == plus4_job._stamp(selected) and selected.tell() == 0
            assert not client.is_closed()
            assert pos == [10, 10, 1, 3]
            feeds.append(plan.lanes)

        gate.after = after
        gate.tool.manual_move = move
        c.begin_feed = feed
        if fault == "ok":
            result = printctl.operate(tmp_path, "prepare-auto", staged)
            assert result == {"phase": "started", "step": None}
            assert feeds == [["slot1", "slot0"]]
            assert moves[0] == [21, 22, 8, 3]
            assert all(m[2] == 8 for m in moves if m[:2] != [10, 10])
        else:
            with pytest.raises(ValueError):
                printctl.operate(tmp_path, "prepare-auto", staged)
            assert not feeds and sd.current_file is None
            if fault in ("missing-plan", "occupied", "absent"):
                assert "G28" not in gate.commands
            if fault in ("counter", "encoder", "inlet"):
                assert "BED_MESH_CALIBRATE" not in gate.commands
            if fault in ("disconnect", "modified", "abort"):
                assert len(moves) == 1 and gate.commands[-1] == "BED_MESH_CLEAR"
            else:
                assert not moves
        assert not gate.locked and "M24" not in gate.commands


def test_commission_box_environment_is_explicit_and_passive(profile, tmp_path):
    printing.provision(tmp_path, tmp_path / "profile", HOST, MACHINE, BOX, box_environment=True)
    data = (tmp_path / printing.MANIFEST).read_bytes()
    sha = printing.digest(data)
    assert sha != printing.digest(profile)
    settings = printing.validate(data, sha, HOST, MACHINE, BOX)
    options = printing.accessories(json.loads(data))
    path = candidate.print_config(tmp_path, settings, BOX, sha, **options)
    box = (path.parent / "box.cfg").read_text()
    assert "[temperature_sensor box1]" in box and "sensor_type: AHT2X" in box
    assert "i2c_bus: i2c3" in box and "i2c_address: 56" in box
    for side, pin in (("a", "PC1"), ("b", "PC2")):
        assert f"[temperature_sensor heater_temp_{side}_box1]" in box
        assert f"sensor_pin: mcu_box1:{pin}" in box
    assert not any(t in box for t in ("step_pin", "heater_pin", "output_pin", "plus4_box_air"))
    assert "[plus4_box_guard]" not in path.read_text()


@pytest.mark.parametrize("instance,stamp", [(MACHINE, -3), ("a" * 32, 0.5)])
def test_panel_preparation_preserves_original_sample_and_owner(
    preparation, tmp_path, monkeypatch, instance, stamp
):
    monkeypatch.setattr(printctl, "stage", lambda *args: "tmp123.gcode")
    with pytest.raises(ValueError, match="Stale or unrelated"):
        printctl.operate(
            tmp_path,
            "prepare-start",
            tmp_path / "test.gcode",
            panel=printctl.PanelStart(instance, "c" * 32, stamp),
        )
    assert not preparation.commands


def test_remote_cannot_request_cold_start(tmp_path):
    with pytest.raises(ValueError, match="local only"):
        printctl.operate(tmp_path, "prepare-auto", tmp_path / "test.gcode", remote={})


def test_native_print_status_scopes_macro_stack_to_job(gate):
    manager = gate.handlers["print_stats_manager"]
    gate.device.colours = gate.device.loader = None
    stats = gate.obj["print_stats"]

    def command(name, **args):
        gate.handlers[name](SimpleNamespace(get=args.get, get_int=args.get, error=ValueError))

    assert manager.get_status(1) == {
        "main_status": "ready",
        "sub_status": "",
        "main_status_stack": [],
        "sub_status_stack": [],
        "current_step": 0,
    }
    stats.update(state="printing", filename="tmp1.gcode")
    command("SET_PRINT_MAIN_STATUS", MAIN_STATUS="clear_nozzle", SUB_STATUS="Wiping")
    command("PUSH_PRINT_STATUS")
    command("SET_PRINT_MAIN_STATUS", MAIN_STATUS="purging", KEEP_SUB=1)
    assert manager.get_status(1)["sub_status"] == "Wiping"
    command("SET_PRINT_SUB_STATUS", SUB_STATUS="Priming")
    command("PUSH_PRINT_STATUS")
    saved = manager.get_status(1)
    assert saved["main_status_stack"] == ["clear_nozzle", "purging"]
    assert saved["sub_status_stack"] == ["Wiping", "Priming"]
    command("POP_PRINT_STATUS")
    command("POP_PRINT_STATUS")
    command("POP_PRINT_STATUS")
    # Stock POP restores the saved main state but keeps the active sub-status.
    assert manager.get_status(1)["main_status"] == "clear_nozzle"
    assert manager.get_status(1)["sub_status"] == "Priming"
    assert len(saved["main_status_stack"]) == 2
    for args in ({"MAIN_STATUS": "bad"}, {"MAIN_STATUS": "printing", "SUB_STATUS": "x" * 129}):
        with pytest.raises(ValueError):
            command("SET_PRINT_MAIN_STATUS", **args)
    assert manager.get_status(1)["main_status"] == "clear_nozzle"
    for _ in range(32):
        command("PUSH_PRINT_STATUS")
    with pytest.raises(ValueError):
        command("PUSH_PRINT_STATUS")
    stats["filename"] = "tmp2.gcode"
    assert manager.get_status(1)["main_status_stack"] == []
    assert manager.get_status(1)["main_status"] == "printing"
    command("SET_PRINT_MAIN_STATUS", MAIN_STATUS="completing")
    stats["state"] = "complete"
    assert manager.get_status(1)["main_status"] == "ready"


def test_service_status_precedes_macro_labels_and_resets(gate):
    manager = gate.handlers["print_stats_manager"]
    gate.device.loader = gate.device.colours = None
    gate.device.preparation.update(phase="running", step="mesh")
    assert manager.get_status(1)["main_status"] == "meshing"
    gate.device.preparation["phase"] = "started"
    gate.device.loader = SimpleNamespace(phase="to_path", cancel=False)
    assert manager.get_status(1)["main_status"] == "filament_load"
    gate.device.loader.phase = "idle"
    gate.obj["print_stats"].update(state="paused", filename="tmp3.gcode")
    gate.device.colours = SimpleNamespace(
        phase="material_wait",
        abort=False,
        origin="slot0",
        dest="slot1",
        temperature={"slot0": 215, "slot1": 205}.__getitem__,
    )
    assert manager.get_status(1)["main_status"] == "extruder_cooling"
    gate.device.colours.phase = "purging"
    assert manager.get_status(1)["main_status"] == "purging"
    gate.device.colours.abort = True
    assert manager.get_status(1)["main_status"] == "cancelling"
    gate.device.colours = None
    assert manager.get_status(1)["main_status"] == "pausing"
    gate.obj["print_stats"]["state"] = "printing"
    assert manager.get_status(1)["main_status"] == "printing"
    gate.obj["print_stats"]["state"] = "error"
    assert manager.get_status(1)["sub_status"] == "Stopped"


def test_standalone_service_cannot_be_sealed_between_motor_steps(gate):
    gate.device.colours = SimpleNamespace(station=object())
    assert not gate.call("seal")["idle"]
    assert not gate.locked
    gate.device.colours.station = None
    assert gate.call("seal")["sealed"]


@pytest.mark.parametrize("action", ["breakmacro", "breakheater"])
def test_standalone_nozzle_interrupt_stops_heat_and_blocks_engagement(gate, action):
    stopped = []
    gate.printer.lookup_object("heaters").turn_off_all_heaters = lambda: stopped.append(True)
    gate.device.loader = None
    gate.device.colours = SimpleNamespace(phase="box_heat", last=0.5, abort=False)
    gate.handlers["klippy:ready"]()
    replies = []
    for stamp in (0.1, 1):
        gate.handlers["plus4/interrupt"](
            SimpleNamespace(
                get_str={"instance": MACHINE, "action": action}.__getitem__,
                get_float=lambda _, stamp=stamp: stamp,
                error=ValueError,
                send=replies.append,
            )
        )
        assert replies[-1]["wait_interrupted"] is (stamp == 1)
        assert gate.device.colours.abort is (stamp == 1)
    assert stopped == [True]


def test_reader_configuration_requires_an_explicit_lane_pairing(profile, tmp_path):
    for invalid in (True, "1112", "1234", "1122\\n", 1122):
        with pytest.raises(ValueError, match="reader"):
            printing.accessories({"slot": "slot1", "reader_map": invalid})
    with pytest.raises(ValueError, match="reader"):
        printing.accessories({"reader_map": "1212"})
    printing.provision(
        tmp_path, tmp_path / "profile", HOST, MACHINE, BOX, slot="slot1", reader_map="1212"
    )
    data = (tmp_path / printing.MANIFEST).read_bytes()
    sha = printing.digest(data)
    settings = printing.validate(data, sha, HOST, MACHINE, BOX)
    path = candidate.print_config(
        tmp_path, settings, BOX, sha, **printing.accessories(json.loads(data))
    )
    assert "reader_map: 1212" in path.read_text()
    assert "automatic_tags" not in path.read_text()
    with pytest.raises(ValueError):
        printing.accessories({"slot": "slot1", "automatic_tags": True})
    for invalid in ("True", 1, False):
        with pytest.raises(ValueError):
            printing.accessories({"slot": "slot1", "reader_map": "1212", "automatic_tags": invalid})
    auto = tmp_path / "auto"
    auto.mkdir()
    printing.provision(
        auto,
        tmp_path / "profile",
        HOST,
        MACHINE,
        BOX,
        slot="slot1",
        reader_map="1212",
        automatic_tags=True,
    )
    auto_data = (auto / printing.MANIFEST).read_bytes()
    assert printing.digest(auto_data) != sha
    options = printing.accessories(json.loads(auto_data))
    assert options["automatic_tags"] is True
    enabled = candidate.print_config(auto, settings, BOX, printing.digest(auto_data), **options)
    assert "automatic_tags: True" in enabled.read_text()
    config = (path.parent / "box.cfg").read_text()
    assert config.count("[plus4_box_rfid reader") == 2
    assert config.count("retained_protocol: True") == 2
    assert "cs_pin: mcu_box1:PC6" in config and "cs_pin: mcu_box1:PC7" in config


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "pair",
        "empty",
        "counter",
        "path",
        "loaded",
        "inlet",
        "mismatch",
        "stale",
        "late",
        "busy",
        "paused",
        "hot",
        "offline",
        "client",
        "guard",
        "tool",
    ],
)
def test_reader_binds_two_samples_to_idle_unambiguous_lane(gate, fault):
    p = gate.printer
    original = p.lookup_object
    device = original("plus4_handover")
    device.slot = "slot1"
    device.colours = device.loader = None
    now = [10.0]
    p.get_reactor = lambda: SimpleNamespace(monotonic=lambda: now[0])
    gate.tool.get_status = lambda t: {"print_time": 3}
    gate.obj[SWITCH] = {"enabled": True, "filament_detected": False}
    box = {
        "present": [False, True, True, False],
        "lane_changes": [0, 1, 3, 0],
        "path_changes": 3,
        "motion_edges": 9,
        "path_occupied": False,
        "online": True,
    }
    tag = bytes((1, 4, 9, 33))
    reads = []
    guard = SimpleNamespace(
        slot=None, reason=None, epoch=object(), last=9.9, _observe=lambda *a, **k: ({}, [], [], [])
    )

    def sample():
        assert reader.reading == {"lane": 1, "counter": 1}
        reads.append(1)
        if fault == "counter":
            box["lane_changes"][1] += 2
        if fault == "mismatch" and len(reads) == 2:
            return tag[:-1] + b"x"
        if fault == "late":
            now[0] += 3
        if fault == "guard":
            guard.epoch = object()
        return tag

    extra = {
        "plus4_box box1": SimpleNamespace(changed=5, get_status=lambda t: box),
        "plus4_box_guard": guard,
        "plus4_box_rfid reader1": SimpleNamespace(retained=True, query=object(), sample=sample),
    }
    p.lookup_object = lambda name, *args: extra[name] if name in extra else original(name, *args)
    result = []
    params = {
        "sample": 9.7,
        "slot": "slot1",
        "instance": MACHINE,
        "evidence": printing.box_evidence(box, 3, None),
    }
    if fault == "stale":
        params["sample"] = 6
    if fault == "tool":
        params["evidence"]["print_time"] = 4
    if fault == "pair":
        box["present"][0] = True
    if fault == "empty":
        box["present"][1] = False
    if fault == "path":
        box["path_occupied"] = True
    if fault == "loaded":
        guard.slot = "slot1"
    if fault == "inlet":
        gate.obj[SWITCH]["filament_detected"] = True
    if fault == "hot":
        gate.obj["extruder"]["target"] = 180
    if fault == "busy":
        device.preparation["phase"] = "running"
    if fault == "paused":
        gate.obj["pause_resume"]["is_paused"] = True
    if fault == "offline":
        box["online"] = False
    if fault in ("pair", "empty"):
        params["evidence"] = printing.box_evidence(box, 3, None)
    req = SimpleNamespace(
        get_dict=params.__getitem__,
        get_str=params.__getitem__,
        get_float=params.__getitem__,
        error=ValueError,
        send=result.append,
        get_client_connection=lambda: SimpleNamespace(is_closed=lambda: fault == "client"),
    )
    reader = printing.StationaryTags(p, device, "1122")
    if fault == "ok":
        reader.handle(req)
        assert result == [{"material": 1, "color": 4}] and len(reads) == 2
        with pytest.raises(ValueError):
            reader.handle(req)
        assert len(reads) == 2
    else:
        with pytest.raises(ValueError):
            reader.handle(req)
        assert not result and len(reads) == (
            2 if fault == "mismatch" else int(fault in ("counter", "late", "guard"))
        )
    assert reader.reading is None
    assert not gate.locked


@pytest.mark.parametrize(
    "cause",
    [
        "boot",
        "insert",
        "off",
        "busy",
        "bounce",
        "double",
        "late",
        "reconnect",
        "cancel",
        "held",
        "path",
        "skip",
    ],
)
def test_tag_events_require_fresh_unambiguous_idle_spool(cause):
    events = printing.TagEvents("1122")
    box = {
        "online": True,
        "present": [False, False, True, False],
        "motion_edges": 4,
        "lane_changes": [0, 0, 0, 0],
        "path_occupied": False,
        "path_changes": 3,
    }
    flags = {"boot": cause == "boot", "insert": cause != "off"}

    def poll(now, idle=True):
        return events.observe(now, box, flags, idle)

    assert poll(0) is None
    assert poll(1) is None
    if cause == "boot":
        assert poll(2.1) == 2
        assert poll(4.2) is None
        return
    assert poll(2.1) is None
    if cause == "held":
        assert poll(3.1) is None
        return
    if cause == "reconnect":
        box["online"] = False
        assert poll(2.2) is None
        box["online"] = True
    box["present"][1] = True
    box["lane_changes"][1] = 3 if cause == "bounce" else 1
    if cause == "double":
        box["present"][0] = True
        box["lane_changes"][0] = 1
    if cause == "path":
        box["path_changes"] += 2
    assert poll(3, cause != "busy") is None
    if cause == "cancel":
        flags["insert"] = False
    if cause == "skip":
        box["motion_edges"] += 1
    assert poll(4) is None
    assert poll(12 if cause == "late" else 5.2) == (1 if cause == "insert" else None)
    assert poll(15) is None


def test_stock_step_counter_is_scoped_to_the_visible_macro_phase(gate):
    gate.device.loader = gate.device.colours = None
    manager = gate.handlers["print_stats_manager"]

    def send(name, **args):
        gate.handlers[name](SimpleNamespace(get=args.get, get_int=args.get, error=ValueError))
        return manager.get_status(1)["current_step"]

    main = "SET_PRINT_MAIN_STATUS"
    sub = "SET_PRINT_SUB_STATUS"
    assert send(main, MAIN_STATUS="leveling_calibration", SUB_STATUS="Start") == 0
    assert send(sub, SUB_STATUS="Probe") == 1
    assert send(sub, SUB_STATUS="Probe") == 1
    assert send(sub, SUB_STATUS="Adjust") == 2
    assert send(main, MAIN_STATUS="leveling_calibration", KEEP_SUB=1) == 2
    assert send(main, MAIN_STATUS="leveling_calibration", SUB_STATUS="Adjust") == 2
    assert send("PUSH_PRINT_STATUS") == 2
    assert send(sub, SUB_STATUS="Repeat") == 3
    assert send("POP_PRINT_STATUS") == 3
    with pytest.raises(ValueError):
        send(sub, SUB_STATUS="invalid\nline")
    assert manager.get_status(1)["current_step"] == 3
    gate.device.preparation.update(phase="running", step="mesh")
    assert manager.get_status(1)["current_step"] == 0
    gate.device.preparation.update(phase="complete", step=None)
    assert manager.get_status(1)["current_step"] == 3
    assert send(main, MAIN_STATUS="leveling_calibration") == 0
    assert send("PUSH_PRINT_STATUS") == 0
    assert send(main, MAIN_STATUS="input_shaping") == 0
    assert send(sub, SUB_STATUS="Axis X") == 1
    assert send("POP_PRINT_STATUS") == 0
    assert manager.get_status(1)["sub_status"] == "Axis X"
    assert send(sub, SUB_STATUS="Done") == 1
    gate.obj["print_stats"].update(state="printing", filename="tmp.gcode")
    assert manager.get_status(1)["current_step"] == 0


def test_uart_only_manifest_and_render(profile, tmp_path):
    printing.provision(tmp_path, tmp_path / "profile", HOST, MACHINE, "none", panel="2.1.3")
    data = (tmp_path / printing.MANIFEST).read_bytes()
    sha = printing.digest(data)
    settings = printing.validate(data, sha, HOST, MACHINE, "none")
    with pytest.raises(ValueError, match="identity"):
        printing.validate(data, sha, HOST, MACHINE, BOX)
    config = candidate.print_config(tmp_path, settings, "none", sha, panel="2.1.3")
    assert "uart_only: True" in config.read_text()
    assert "box.cfg" not in config.read_text()
    assert not (config.parent / "box.cfg").exists()
    assert "[include printer/operations.cfg]" in config.read_text()


@pytest.mark.parametrize(
    "option",
    [
        {"slot": "slot0"},
        {"box_environment": True},
        {"feed": {}},
        {"colours": {}},
        {"reader_map": "1212"},
        {"automatic_tags": True},
    ],
)
def test_uart_only_refuses_box_options(profile, option):
    with pytest.raises(ValueError, match="without a Box"):
        printing.accessories(dict(json.loads(profile), box="none", **option))


def test_replay_builds_include_all_provisioned_runtime_files():
    from fnmatch import fnmatchcase

    from unofficial.handover import provision

    files = set(provision.RUNTIME) | {"provision.py"}
    arm = (provision.HERE / "arm64.Dockerfile.dockerignore").read_text().splitlines()
    copy = (provision.HERE / "print.Dockerfile").read_text().split()
    assert not {f for f in files if "!unofficial/handover/" + f not in arm}
    assert not {
        f for f in files if not any(fnmatchcase("handover/" + f, pattern) for pattern in copy)
    }


def test_quiet_press_needs_confirmed_speed_and_single_job(monkeypatch, tmp_path):
    from unofficial.screen.protocol import END
    from unofficial.screen.session import _Transcript

    session = accessories.panel_session()
    now = [10.0]
    monkeypatch.setattr(
        accessories,
        "time",
        SimpleNamespace(
            clock_gettime=lambda _: now[0], CLOCK_MONOTONIC_RAW=14, monotonic=time.monotonic
        ),
    )
    speed = {"speed_factor": 1.0}
    devices = {"quiet": False, "panel": "connected", "colour": None, "thermal_wait": None}
    status = {
        "webhooks": {"state": "ready"},
        "plus4_panel": {"instance": "c" * 32, "profile": "2.1.3", "job": 7},
        "plus4_handover": devices,
        "print_stats": {"state": "printing", "filename": "part.gcode"},
        "virtual_sdcard": {"is_active": True, "progress": 0.3},
        "pause_resume": {"is_paused": False},
        "plus4_job": {"checked": True, "ok": True},
        "gcode_macro M600": {"pending": False},
        "gcode_move": speed,
        "extruder": {"temperature": 205, "target": 205},
        "heater_bed": {"temperature": 55, "target": 55},
        "temperature_sensor chamber_probe": {"temperature": 25},
    }
    calls = []

    def request(work, method, **kw):
        if method == "objects/query":
            return {
                "eventtime": now[0],
                "status": dict(status, plus4_panel=status["plus4_panel"].copy()),
            }
        assert method == "plus4/panel_quiet"
        calls.append(kw["event"])
        return {"accepted": True}

    monkeypatch.setattr(printctl, "request", request)
    press = bytes([101, 17, 13, 1]) + END
    release = bytes([101, 17, 13, 0]) + END

    def tick(gesture=b"", delay=1):
        now[0] += delay
        frames = []

        class Display(_Transcript):
            def write(self, frame):
                frames.append(frame)
                return super().write(frame)

        display = Display({"reply_hex": "6611ffffff", "events_hex": gesture.hex()})
        report = accessories.cycle(session, display, tmp_path, threading.Event())
        return report["action"], frames

    assert b"b13.picc=303" + END in tick()[1]
    assert tick(press + release)[0] == "quiet"
    assert calls[-1]["value"] == 50 and calls[-1]["job"] == 7
    speed["speed_factor"] = 0.5
    devices["quiet"] = True
    action, frames = tick(press)
    assert action is None and b"b13.picc=304" + END in frames and b"b13.picc2=73" + END in frames
    assert tick(release)[0] is None
    assert tick(press)[0] == "quiet" and calls[-1]["value"] == 100
    devices["quiet"] = False
    assert tick()[0] is None
    assert tick(press + press)[0] is None
    assert tick(press, 3)[0] is None
    status["plus4_panel"]["job"] = 8
    assert tick(press)[0] is None
    assert tick(press)[0] == "quiet" and calls[-1]["value"] == 50
    devices["colour"] = {"phase": "cutting", "automatic": True}
    tick()
    assert tick(press)[0] is None
    devices["colour"] = None
    status["print_stats"]["state"] = "paused"
    status["pause_resume"]["is_paused"] = True
    status["virtual_sdcard"]["is_active"] = False
    tick()
    assert tick(press)[0] is None
    assert len(calls) == 3


@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "manual",
        "job",
        "lag",
        "bad-action",
        "keypad-speed",
        "keypad-flow",
        "keypad-stale",
        "keypad-limit",
        "keypad-guard",
        "closed",
        "replay",
        "feed",
        "cut",
        "tool",
        "warmup",
        "panel",
        "paused",
        "guard",
        "request",
        "m600",
        "unchecked",
        "stopping",
    ],
)
def test_quiet_gate_rechecks_job_and_speed_inside_gcode_mutex(change):
    from contextlib import contextmanager

    from unofficial.screen.plus4_panel import Panel

    locked = []
    calls = []
    clock = [5.0]

    @contextmanager
    def lock():
        locked.append(True)
        try:
            yield
        finally:
            locked.pop()

    speed = {"speed_factor": 1.0, "extrude_factor": 0.95}

    def issue(command):
        assert locked
        calls.append(command)
        if command == "M221 S94":
            speed["extrude_factor"] = 0.94
        else:
            speed["speed_factor"] = {"M220 S50": 0.5, "M220 S100": 1.0}[command]

    stats = SimpleNamespace(print_start_time=1.1, get_status=lambda _: {"state": "printing"})
    objects = {
        "print_stats": stats,
        "webhooks": SimpleNamespace(register_endpoint=lambda *args: None),
        "gcode": SimpleNamespace(get_mutex=lock, run_script_from_command=issue),
        "gcode_move": SimpleNamespace(get_status=lambda _: speed),
        "virtual_sdcard": SimpleNamespace(is_active=lambda: True, must_pause_work=False),
        "pause_resume": SimpleNamespace(is_paused=False, pause_command_sent=False),
        "gcode_macro M600": SimpleNamespace(
            get_status=lambda _: {"pending": change == "m600" and bool(calls)}
        ),
        "plus4_box_guard": SimpleNamespace(
            get_status=lambda _: {"latched": change in ("guard", "keypad-guard") and bool(calls)}
        ),
        "plus4_job": SimpleNamespace(
            get_status=lambda _: {"checked": True, "ok": not (change == "unchecked" and calls)}
        ),
    }
    printer = SimpleNamespace(
        lookup_object=objects.get,
        get_reactor=lambda: SimpleNamespace(monotonic=lambda: clock[0]),
        get_state_message=lambda: ("ok", "ready"),
    )
    panel = objects["plus4_panel"] = Panel(SimpleNamespace(get_printer=lambda: printer))
    devices = SimpleNamespace(
        state="connected",
        preparation={"phase": "complete"},
        thermal_wait=None,
        loader=None,
        colours=SimpleNamespace(phase="printing", tools=SimpleNamespace(pending=None)),
    )
    gate = accessories.QuietGate(printer, devices)
    fields = {
        "sample": 4.9,
        "job": 1100000,
        "instance": panel.instance,
        "factor": 1.0,
        "action": "speed.percent",
        "value": 50,
    }
    replies = []
    req = SimpleNamespace(
        get_dict=lambda _: fields,
        send=replies.append,
        get_client_connection=lambda: SimpleNamespace(
            is_closed=lambda: change == "closed" and bool(calls)
        ),
    )
    gate.handle(req)
    assert replies.pop() == {"accepted": True} and gate.active(5)
    assert calls == ["M220 S50"]
    clock[0] = 7.0
    fields.update(factor=0.5, sample=6.9, value=100)
    if change.startswith("keypad-"):
        if change == "keypad-speed":
            fields.update(value=50)
        else:
            fields.update(
                action="flow.percent",
                value=89 if change == "keypad-limit" else 94,
                factor=0.96 if change == "keypad-stale" else 0.95,
            )
        gate.tune(req)
        assert replies.pop() == {"accepted": change in ("keypad-speed", "keypad-flow")}
        assert calls[1:] == {"keypad-speed": ["M220 S50"], "keypad-flow": ["M221 S94"]}.get(
            change, []
        )
        assert gate.active(7) is (change != "keypad-speed")
        return
    if change == "manual":
        speed["speed_factor"] = 0.95
        assert not gate.active(6)
        speed["speed_factor"] = 0.5
    elif change == "job":
        stats.print_start_time = 1.2
    elif change == "lag":
        fields["sample"] = 5.1
    elif change == "bad-action":
        fields["action"] = "flow.percent"
    elif change == "replay":
        fields["sample"] = 4.9
    elif change == "feed":
        devices.loader = SimpleNamespace(phase="to_path")
    elif change == "cut":
        devices.colours.phase = "cutting"
    elif change == "tool":
        devices.colours.tools.pending = "T1"
    elif change == "warmup":
        devices.thermal_wait = "extruder"
    elif change == "panel":
        devices.state = "fault"
    elif change == "paused":
        objects["pause_resume"].is_paused = True
    elif change == "request":
        objects["pause_resume"].pause_command_sent = True
    elif change == "stopping":
        objects["virtual_sdcard"].must_pause_work = True
    gate.handle(req)
    assert replies.pop() == {"accepted": change == "valid"}
    if change == "valid":
        assert not gate.active(7)
        assert calls == ["M220 S50", "M220 S100"]
    else:
        assert calls == ["M220 S50"]


@pytest.mark.parametrize(
    "change",
    [
        "ok",
        "motion",
        "panel",
        "late-loss",
        "cancel",
        "wrong-ticket",
        "invalid-ticket",
        "hot",
        "wrong-panel",
        "duplicate",
    ],
)
def test_adjust_panel_runs_only_one_attended_cold_mesh(preparation, change):
    gate = preparation
    gate.device.panel = "2.1.3"
    gate.device.state = "connected"
    gate.obj["plus4_panel"] = {"profile": "2.1.3", "job": 0, "instance": "c" * 32}
    fields = {
        "instance": MACHINE,
        "panel": "c" * 32,
        "sample": 0.5,
        "print_time": 0.0,
        "ticket": "e" * 32,
    }

    def adjust(action="panel-prepare", **kw):
        return printctl.request(None, "plus4/prepare", action=action, **dict(fields, **kw))

    if change == "motion":
        fields["print_time"] = 0.1
    if change == "panel":
        fields["panel"] = ""
    if change == "wrong-panel":
        fields["panel"] = "f" * 32
    if change == "invalid-ticket":
        fields["ticket"] = ""
    if change == "hot":
        gate.obj["heater_bed"]["target"] = 55
    if change in ("motion", "panel", "wrong-panel", "invalid-ticket", "hot"):
        with pytest.raises(ValueError):
            adjust()
        assert not gate.commands
        return

    def intercept(command):
        if command != "BED_MESH_CALIBRATE":
            return
        if change == "late-loss":
            gate.device.state = "fault"
        elif change == "cancel":
            assert adjust("panel-abort", sample=1) == {"phase": "stopping", "step": "mesh"}
        elif change == "wrong-ticket":
            with pytest.raises(ValueError):
                adjust("panel-abort", sample=1, ticket="d" * 32)

    gate.after = intercept
    if change in ("late-loss", "cancel"):
        with pytest.raises(ValueError):
            adjust()
        assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    else:
        assert adjust() == {"phase": "complete", "step": None}
        if change == "duplicate":
            with pytest.raises(ValueError):
                adjust()
        assert gate.commands.count("G28") == 1
    assert not any(cmd.startswith(("M23", "M24", "M104", "M140", "M190")) for cmd in gate.commands)
    assert not gate.locked


@pytest.mark.parametrize(
    "mode,applied,expected",
    [
        ("mesh", False, ["BED_MESH_CLEAR", "Z_TILT_ADJUST", "G28 Z", "BED_MESH_CALIBRATE"]),
        ("mesh", True, ["BED_MESH_CLEAR", "BED_MESH_CALIBRATE"]),
        ("tram", True, ["BED_MESH_CLEAR", "Z_TILT_ADJUST", "G28 Z"]),
        ("clear", True, ["BED_MESH_CLEAR"]),
    ],
)
def test_dashboard_level_steps_are_scoped_and_consumed_once(preparation, mode, applied, expected):
    gate = preparation
    gate.tool.get_status(0)["homed_axes"] = "xyz" if mode != "clear" else ""
    gate.obj["z_tilt"]["applied"] = applied
    args = {"action": "dashboard-" + mode, "sample": 0.5, "instance": MACHINE, "print_time": 0.0}
    result = printctl.request(None, "plus4/prepare", **args)
    assert result == {"phase": "complete" if mode == "mesh" else "idle", "step": None}
    with pytest.raises(ValueError):
        printctl.request(None, "plus4/prepare", **args)
    assert gate.commands == expected
    assert gate.device.panel_mesh is None
    assert not gate.locked
    if mode != "mesh":
        assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]


@pytest.mark.parametrize(
    "fault", ["heat", "job", "unhomed", "moved", "busy", "probe", "disconnect", "late-heat", "box"]
)
def test_dashboard_level_refuses_and_clears_interrupted_mesh(preparation, fault):
    gate = preparation
    gate.tool.get_status(0)["homed_axes"] = "xyz" if fault != "unhomed" else "xy"
    if fault == "heat":
        gate.obj["heater_bed"]["target"] = 60
    if fault == "job":
        gate.obj["virtual_sdcard"]["file_path"] = "other.gcode"
    if fault == "busy":
        gate.obj["idle_timeout"]["state"] = "Printing"
    if fault == "box":
        gate.device.slot = "slot0"
        gate.obj["plus4_box_guard"] = {"state": "armed", "latched": False}

    def intercept(cmd):
        if cmd != "BED_MESH_CALIBRATE":
            return
        if fault == "probe":
            gate.handlers["plus4/prepare"](
                SimpleNamespace(
                    get_str={"action": "abort-prepare", "instance": MACHINE}.get,
                    get_float=lambda _: 1.0,
                    send=lambda _: None,
                    error=ValueError,
                )
            )
            gate.handlers["probe:update_results"]([])
        if fault == "disconnect":
            gate.closed = True
        if fault == "late-heat":
            gate.obj["extruder"]["temperature"] = 46

    gate.after = intercept
    with pytest.raises(ValueError):
        printctl.request(
            None,
            "plus4/prepare",
            action="dashboard-mesh",
            sample=0.5,
            instance=MACHINE,
            print_time=1.0 if fault == "moved" else 0.0,
        )
    if fault in ("disconnect", "probe", "late-heat"):
        assert gate.device.preparation == {"phase": "fault", "step": "mesh"}
        assert gate.commands[-2:] == ["BED_MESH_CALIBRATE", "BED_MESH_CLEAR"]
        assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    else:
        assert not gate.commands
    assert not gate.locked


@pytest.mark.parametrize("invalidate", ["replaced", "probe", "motors", "tram"])
def test_dashboard_session_mesh_profiles_validate_origin_and_rollback(preparation, invalidate):
    gate = preparation
    gate.tool.get_status(0)["homed_axes"] = "xyz"
    gate.obj["z_tilt"]["applied"] = True
    profiles = {}
    point_sets = {}

    def on_command(cmd):
        mesh = gate.obj["bed_mesh"]
        mesh["profiles"] = profiles
        if cmd == "BED_MESH_CALIBRATE":
            mesh["profile_name"] = "default"
            point_sets["default"] = mesh.copy()
            profiles["default"] = {"points": mesh["probed_matrix"]}
        if cmd.startswith("BED_MESH_PROFILE "):
            operation, tail = cmd.split(" ", 1)[1].split("=", 1)
            name = tail.strip('"')
            if operation == "SAVE":
                profiles[name] = {"points": mesh["probed_matrix"]}
                point_sets[name] = mesh.copy()
            if operation == "LOAD":
                mesh.update(point_sets[name], profile_name=name)
            if operation == "REMOVE":
                del profiles[name]

    gate.after = on_command

    def run(action="profile", op="LOAD", name="Plate A"):
        gate.sample += 0.01
        return printctl.request(
            None,
            "plus4/prepare",
            action="dashboard-" + action,
            operation=op,
            profile=name,
            sample=gate.sample,
            instance=MACHINE,
            print_time=0.0,
        )

    run("mesh")
    gate.obj["idle_timeout"]["state"] = "Ready"
    for name in ("a;M112", "a\nG28", 'x" LOAD="a', "..", "default", "  bad", "z" * 41):
        with pytest.raises(ValueError):
            run(op="SAVE", name=name)
    assert gate.commands == ["BED_MESH_CLEAR", "BED_MESH_CALIBRATE"]
    run(op="SAVE")
    run("clear")
    assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    run()
    assert gate.obj["bed_mesh"]["profile_name"] == "Plate A"
    run("clear")
    if invalidate == "probe":
        gate.handlers["probe:update_results"]([])
    elif invalidate == "motors":
        gate.handlers["stepper_enable:motor_off"]()
    elif invalidate == "tram":
        run("tram")
    else:
        profiles["Plate A"] = dict(profiles["Plate A"])
    with pytest.raises(ValueError):
        run()
    assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    if invalidate != "replaced":
        return
    run(name="default")
    run(op="REMOVE", name="Plate A")
    assert set(profiles) == {"default"}
    run("clear")
    point_sets["default"]["mesh_matrix"] = [[0]]
    with pytest.raises(ValueError):
        run(name="default")
    assert gate.commands[-1] == "BED_MESH_CLEAR"
    assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    assert not gate.locked


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "panel",
        "wrong-control",
        "maximum",
        "low",
        "high",
        "prior-bed",
        "stale-before",
        "stale-clear",
        "breakheater",
        "breakmacro",
        "missing",
        "lost",
        "late",
        "interrupt",
        "other-heat",
        "overshoot",
        "stale",
        "target",
        "cold-probe",
        "hot-probe",
        "failure",
        "panel-loss",
        "ignored-zero",
        "early-idle",
        "hot-end",
    ],
)
def test_heated_levelling_uses_only_the_commissioned_bed_and_always_releases(preparation, case):
    gate = preparation
    gate.tool.get_status(0)["homed_axes"] = "xyz"
    gate.device.panel = "2.1.3"
    gate.device.state = "connected"
    gate.obj["plus4_panel"] = {"profile": "2.1.3", "instance": "c" * 32, "job": 0}
    gate.obj["configfile"] = {
        "settings": {
            "heater_bed": {
                "control": "watermark" if case == "wrong-control" else "pid",
                "max_temp": 60 if case == "maximum" else 125,
            }
        }
    }
    bed = gate.obj["heater_bed"]
    if case == "prior-bed":
        bed["target"] = 50
    writes = []
    time = [1.0]

    def set_temp(value):
        assert gate.locked
        writes.append(value)
        if case != "ignored-zero" or value:
            bed["target"] = value

    def get_temp(stamp):
        stale = case == "stale-before" or (case == "stale-clear" and gate.commands)
        return (0 if stale else bed["temperature"], bed["target"])

    heaters = gate.printer.lookup_object("heaters")
    heater = SimpleNamespace(
        set_temp=set_temp,
        get_temp=get_temp,
        check_busy=lambda now: case != "early-idle" and now < 1.5,
    )
    heaters.lookup_heater = lambda key: (
        heater if case != "missing" and key == "heater_bed" else None
    )
    heaters.turn_off_all_heaters = lambda: bed.update(target=0)
    if case in ("breakheater", "breakmacro"):
        gate.device.loader = gate.device.colours = None
        gate.handlers["klippy:ready"]()

    def pause(until):
        assert gate.device.preparation == {"phase": "running", "step": "bed-heating"}
        assert not any(
            cmd.startswith(("G28", "Z_TILT", "BED_MESH_CALIBRATE")) for cmd in gate.commands
        )
        assert not gate.call("seal")["sealed"]
        time[0] = until
        bed["temperature"] = 60
        if case == "lost":
            gate.closed = True
        if case == "late":
            time[0] += 1801
        if case == "interrupt":
            printctl.request(
                None, "plus4/prepare", sample=until, instance=MACHINE, action="abort-prepare"
            )
            assert bed["target"] == 0
        if case in ("breakheater", "breakmacro"):
            replies = []
            for stamp in (0.1, until):
                gate.handlers["plus4/interrupt"](
                    SimpleNamespace(
                        get_str={"instance": MACHINE, "action": case}.__getitem__,
                        get_float=lambda _, stamp=stamp: stamp,
                        error=ValueError,
                        send=replies.append,
                    )
                )
                assert replies[-1]["wait_interrupted"] is (stamp == until)
                assert bed["target"] == (0 if stamp == until else 60)
        if case == "other-heat":
            gate.obj["extruder"]["target"] = 150
        if case == "overshoot":
            bed["temperature"] = 68
        if case == "stale":
            bed["temperature"] = 0
        if case == "target":
            bed["target"] = 61
        if case == "panel-loss":
            gate.device.state = "fault"
        return time[0]

    gate.printer.get_reactor = lambda: SimpleNamespace(monotonic=lambda: time[0], pause=pause)

    def after(command):
        if command == "BED_MESH_CLEAR":
            return
        assert bed["target"] == 60 and time[0] >= 1.5
        if command == "BED_MESH_CALIBRATE":
            if case == "failure":
                raise ValueError("probe failure")
            if case == "cold-probe":
                bed["temperature"] = 54
            if case == "hot-probe":
                bed["temperature"] = 63
            if case == "hot-end":
                gate.obj["extruder"]["temperature"] = 55
            gate.handlers["probe:update_results"]([])

    gate.after = after

    def run():
        return printctl.request(
            None,
            "plus4/prepare",
            action="panel-prepare" if case in ("panel", "panel-loss") else "dashboard-mesh",
            sample=0.5,
            instance=MACHINE,
            print_time=0.0,
            ticket="a" * 32,
            panel="c" * 32,
            bed_target={"low": "34", "high": "121"}.get(case, "60"),
        )

    if case in ("ok", "panel"):
        assert run() == {"phase": "complete", "step": None}
        assert len(gate.obj["bed_mesh"]["mesh_matrix"]) == 25
    else:
        with pytest.raises(ValueError):
            run()
        if "BED_MESH_CALIBRATE" in gate.commands:
            assert gate.obj["bed_mesh"]["mesh_matrix"] == [[]]
    if case in ("low", "high", "maximum", "wrong-control", "prior-bed", "missing", "stale-before"):
        assert not gate.commands and not writes
    elif case == "stale-clear":
        assert gate.commands == ["BED_MESH_CLEAR"] and not writes
    else:
        assert writes[0] == 60 and writes[-1] == 0 and bed["target"] == 0
    assert not gate.locked


@pytest.mark.parametrize(
    "invalid",
    [
        {"box_air_test": True},
        {"box_air_test": 1, "box_environment": True},
        {"box_air_test": False, "box_environment": True},
        {"box_air_test": True, "box_environment": True, "slot": "slot0"},
        {"box_air_test": True, "box_environment": True, "box": "none"},
    ],
)
def test_air_test_requires_dedicated_monitored_box(invalid):
    with pytest.raises(ValueError):
        printing.accessories(invalid)


def test_retained_air_test_bound_to_manifest(profile, tmp_path):
    printing.provision(
        tmp_path, tmp_path / "profile", HOST, MACHINE, BOX, box_environment=True, box_air_test=True
    )
    data = (tmp_path / printing.MANIFEST).read_bytes()
    sha = printing.digest(data)
    settings = printing.validate(data, sha, HOST, MACHINE, BOX)
    opts = printing.accessories(json.loads(data))
    assert opts == {"box_environment": True, "box_air_test": True}
    path = candidate.print_config(tmp_path, settings, BOX, sha, **opts)
    assert "box_air_test: True" in path.read_text()
    assert "box_environment: True" in path.read_text()
    assert "PA3" not in (path.parent / "box.cfg").read_text()
