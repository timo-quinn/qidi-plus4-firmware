"""Exercise print service boundaries without serial, systemd or a printer."""

import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from unofficial import printer
from unofficial.handover import accessories, candidate, printctl, printing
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

    def lookup(name):
        if name == "webhooks":
            return SimpleNamespace(register_endpoint=handlers.__setitem__)
        if name == "gcode":
            return SimpleNamespace(get_mutex=lambda: mutex)
        if name == "toolhead":
            return tool
        return SimpleNamespace(get_status=lambda t: obj[name])

    klippy = SimpleNamespace(
        get_reactor=lambda: SimpleNamespace(monotonic=lambda: 1),
        get_state_message=lambda: ("ok", "ready"),
        lookup_object=lookup,
    )
    printing.register(klippy, HOST)

    def call(action):
        replies = []
        handlers["plus4/ownership"](SimpleNamespace(send=replies.append, get_str=lambda _: action))
        return replies[0]

    return SimpleNamespace(call=call, locked=locked, obj=obj, tool=tool, printer=klippy)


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


def test_panel_clock_and_missing_chamber(monkeypatch, tmp_path):
    # Klippy's RAW time and the Python deadline clock can differ by seconds.
    from unofficial.screen.session import _Session, _Transcript

    now = time.monotonic() - 120
    monkeypatch.setattr(
        accessories,
        "time",
        SimpleNamespace(
            clock_gettime=lambda clock: now, CLOCK_MONOTONIC_RAW=14, monotonic=time.monotonic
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
def test_panel_thread_exclusive_serial_and_disconnect(monkeypatch):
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
    events = {}
    device = accessories.Accessories(
        SimpleNamespace(
            get={"panel": "2.1.3"}.get,
            get_printer=lambda: SimpleNamespace(register_event_handler=events.__setitem__),
        )
    )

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
    state["plus4_handover"] = {"instance": "a" * 32, "slot": "slot1"}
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
        handlers["klippy:ready"][0]()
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
