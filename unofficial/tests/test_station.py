"""Standalone Box commands use live lane evidence, never a staged file."""

from types import SimpleNamespace

import pytest

from unofficial.handover import colours, printing, station


def status(**fields):
    return SimpleNamespace(data=fields, get_status=lambda t: fields)


@pytest.fixture
def change(monkeypatch):
    c = colours.Colours.__new__(colours.Colours)
    c.reactor = SimpleNamespace(monotonic=lambda: 10)
    c.last = 9.5
    c.automatic = {"standalone": {"area": [8, 8, 30, 30], "travel_z": 6}}
    c.profile = {
        "tools": {"T0": "slot0", "T1": "slot1"},
        "lanes": {"slot0": {}, "slot1": {}},
        "automatic": c.automatic,
        "hotend": 205,
    }
    c.path = SimpleNamespace(points={"entry": (10, 10)}, z=1)
    c.devices = SimpleNamespace(preparation={"phase": "idle"}, slot="slot0")
    c.tools = SimpleNamespace(
        pending=None, mapping=c.profile["tools"].copy(), m600=status(pending=False)
    )
    c.phase = "idle"
    c.sd = SimpleNamespace(current_file=None, is_active=lambda: False)
    c.tool = status(print_time=7, homed_axes="xyz")
    c.tool.get_position = lambda: [18, 20, 1, 0]
    c.guard = SimpleNamespace(
        reason=None,
        slot=None,
        last=10,
        epoch=object(),
        stable_since=4,
        stats=status(state="standby"),
        pause=SimpleNamespace(is_paused=False, pause_command_sent=False),
        _observe=lambda *args, **kw: ({}, [], [0], []),
    )
    c.printer = SimpleNamespace(get_state_message=lambda: ("ok", "ready"), idle=True)
    monkeypatch.setattr(printing, "idle", lambda p: p.idle)
    c.hardware = {
        "heaters": status(available_heaters=["extruder", "heater_bed"]),
        "extruder": status(target=0, temperature=23, can_extrude=False),
        "heater_bed": status(target=0, temperature=23),
        "bed_mesh": status(mesh_matrix=[[1]]),
        "z_tilt": status(applied=True),
        "gcode_move": SimpleNamespace(saved_states={}),
        colours.BOX: status(
            path_occupied=False,
            path_changes=5,
            present=[True, True, False, False],
            lane_changes=[0] * 4,
            motion_edges=3,
            online=True,
            auto_insert=False,
            motion_mode="polling",
        ),
        colours.SWITCH: status(enabled=True, filament_detected=False),
    }
    c.lookup = c.printer.lookup_object = c.hardware.__getitem__
    c.lookup(colours.BOX).changed = 5
    c.commands = []
    c.gcode = SimpleNamespace(run_script_from_command=c.commands.append)
    return c


@pytest.mark.parametrize(
    "cause",
    [
        "not_commissioned",
        "unknown_lane",
        "selected",
        "printing",
        "pending",
        "hot",
        "pause",
        "busy",
        "unhomed",
        "position",
        "outside",
        "mesh",
        "tilt",
        "occupied",
        "guard",
        "unstable",
        "empty",
        "saved",
    ],
)
def test_reject_before_scheduling(change, cause):
    c = change
    slot = "slot1"
    if cause == "not_commissioned":
        c.automatic = {"prepare": c.automatic["standalone"]}
    elif cause == "unknown_lane":
        slot = "slot3"
    elif cause == "selected":
        c.sd.current_file = object()
    elif cause == "printing":
        c.phase = "printing"
    elif cause == "pending":
        c.tools.pending = "T1"
    elif cause == "hot":
        c.printer.idle = False
    elif cause == "pause":
        c.guard.pause.pause_command_sent = True
    elif cause == "busy":
        c.devices.preparation["phase"] = "running"
    elif cause == "unhomed":
        c.tool.data["homed_axes"] = "xy"
    elif cause == "position":
        c.tool.data["print_time"] = 8
    elif cause == "outside":
        c.tool.get_position = lambda: [10, 10, 6, 0]
    elif cause == "mesh":
        c.lookup("bed_mesh").data["mesh_matrix"] = []
    elif cause == "tilt":
        c.lookup("z_tilt").data["applied"] = False
    elif cause == "occupied":
        c.lookup(colours.SWITCH).data["filament_detected"] = True
    elif cause == "guard":
        c.guard.reason = "offline"
    elif cause == "unstable":
        c.lookup(colours.BOX).changed = 9
    elif cause == "empty":
        c.lookup(colours.BOX).data["present"][1] = False
    elif cause == "saved":
        c.lookup("gcode_move").saved_states["PLUS4_BOX_SERVICE"] = {}
    previous = c.phase
    with pytest.raises(ValueError):
        station.Station(c, slot, True, 7, 10)
    assert not c.commands and c.phase == previous


@pytest.mark.parametrize(
    "cause",
    [
        "cancel",
        "delay",
        "selector",
        "pause",
        "file",
        "pending",
        "motion",
        "mesh",
        "guard_gap",
        "guard_epoch",
        "heat",
        "temperature",
        "switch",
        "lane",
        "path",
        "encoder",
        "mapping",
        "mode",
        "offline",
        "stepper",
    ],
)
def test_recheck_before_first_travel(change, cause):
    c = change
    c.station = station.Station(c, "slot1", True, 7, 10)
    assert c.operation_slot() == "slot1" and c.phase == "box_start"
    assert c.check() == (False, False, 3) and c.station.deadline == 11.5
    box = c.lookup(colours.BOX).data
    if cause == "cancel":
        c.abort = True
    elif cause == "delay":
        c.reactor.monotonic = lambda: 11.5
        c.guard.last = 11.5
    elif cause == "selector":
        c.sd.current_file = object()
    elif cause == "pause":
        c.guard.pause.is_paused = True
    elif cause == "file":
        c.sd.is_active = lambda: True
    elif cause == "pending":
        c.tools.m600.data["pending"] = True
    elif cause == "motion":
        c.tool.data["print_time"] = 8
    elif cause == "mesh":
        c.lookup("bed_mesh").data["mesh_matrix"] = []
    elif cause == "guard_gap":
        c.guard.last = 8
    elif cause == "guard_epoch":
        c.guard.epoch = object()
    elif cause == "heat":
        c.lookup("heater_bed").data["target"] = 60
    elif cause == "temperature":
        c.lookup("extruder").data["temperature"] = 45
    elif cause == "switch":
        c.lookup(colours.SWITCH).data["enabled"] = False
    elif cause == "lane":
        box["lane_changes"][0] += 2
    elif cause == "path":
        box["path_changes"] += 2
    elif cause == "encoder":
        box["motion_edges"] += 1
    elif cause == "mapping":
        c.tools.mapping["T1"] = "slot0"
    elif cause == "mode":
        box["motion_mode"] = "interrupt"
    elif cause == "offline":
        box["online"] = False
    elif cause == "stepper":
        c.tool.get_position = lambda: [18, 22, 1, 0]
    with pytest.raises(ValueError):
        c.station.advance()
    assert not c.commands


@pytest.mark.parametrize(
    "bad", ["slot", "epoch", "identity", "changed", "stability", "mapping", None]
)
def test_unload_pins_guarded_lane_and_requires_live_epoch(change, bad):
    c = change
    c.lookup(colours.SWITCH).data["filament_detected"] = True
    c.lookup(colours.BOX).data["path_occupied"] = True
    c.guard.slot = "slot0"
    c.guard.token = (0, (5,))
    c.guard._read = lambda now: ({"slot0": (0, (5,))}, None)
    if bad == "slot":
        c.devices.slot = "slot1"
    elif bad == "identity":
        c.guard.token = (1, (5,))
    elif bad == "changed":
        c.guard.reason = "changed"
    elif bad == "stability":
        c.guard.stable_since = 9
    elif bad == "mapping":
        c.tools.mapping["T0"] = "slot1"
    if bad in ("epoch", None):
        c.station = station.Station(c, "slot0", False, 7, 10)
        assert c.check() == (True, True, 3)
        if bad:
            c.guard.epoch = object()
            with pytest.raises(ValueError):
                c.station.advance()
    else:
        with pytest.raises(ValueError):
            station.Station(c, "slot0", False, 7, 10)
    assert not c.commands


def test_switch_pins_both_lanes_before_authorising_any_cut(change):
    c = change
    c.guard.slot = "slot0"
    c.guard.token = (0, (5,))
    c.guard._read = lambda now: ({"slot0": c.guard.token}, None)
    c.lookup(colours.SWITCH).data["filament_detected"] = True
    box = c.lookup(colours.BOX).data
    box["path_occupied"] = True
    box["present"][1] = False
    with pytest.raises(ValueError):
        station.Station(c, "slot1", True, 7, 10)
    box["present"][1] = True
    c.station = station.Station(c, "slot1", True, 7, 10)
    assert c.operation_slot() == "slot1"
    assert c.check() == (True, True, 3)
    box["lane_changes"][1] += 2
    with pytest.raises(ValueError):
        c.station.advance()
    assert not c.commands


@pytest.mark.parametrize(
    "cause",
    [
        "ok",
        "counter",
        "path",
        "loaded",
        "encoder",
        "job",
        "identity",
        "connection",
        "profile",
        "missing",
    ],
)
def test_panel_evidence_and_disconnect(change, cause):
    c = change
    c.devices.panel = "2.1.3"
    c.devices.state = "connected"
    c.hardware["plus4_panel"] = status(profile="2.1.3", instance="c" * 32, job=0)
    box = c.hardware[colours.BOX].data
    evidence = printing.box_evidence(box, 7, None)
    if cause == "counter":
        box["lane_changes"][1] += 2
    elif cause == "path":
        box["path_changes"] += 2
    elif cause == "encoder":
        box["motion_edges"] += 2
    elif cause == "loaded":
        evidence["loaded"] = "slot0"
    elif cause == "job":
        c.hardware["plus4_panel"].data["job"] = 1
    elif cause == "identity":
        c.hardware["plus4_panel"].data["instance"] = "d" * 32
    elif cause == "connection":
        c.devices.state = "fault"
    elif cause == "profile":
        c.devices.panel = None
    elif cause == "missing":
        evidence = {}

    def create():
        return station.Station(c, "slot1", True, 7, 10, panel="c" * 32, evidence=evidence)

    if cause != "ok":
        with pytest.raises(ValueError, match="panel"):
            create()
        assert c.phase == "idle" and not c.commands
        return
    c.station = create()
    c.devices.state = "fault"
    with pytest.raises(ValueError, match="panel"):
        c.station.advance()
    assert not c.commands


@pytest.mark.parametrize(
    "cause",
    [
        "ok",
        "no_edge",
        "bounce",
        "wrong_lane",
        "other_replaced",
        "encoder",
        "path",
        "abort",
        "delay",
        "lost",
        "heater",
        "stop_settle",
        "reinsert",
        "motor",
    ],
)
def test_eject_requires_one_release_and_no_shared_motion(change, cause):
    c = change
    c.automatic["eject_mm"] = {"slot1": 0.75}
    c.profile["lanes"]["slot1"] = {"step_mm": 0.25, "total_max_mm": 2}
    box = c.lookup(colours.BOX).data
    c.guard._observe = lambda *a, **k: ({}, [], [box["path_changes"]], [])
    c.tool.wait_moves = lambda: None
    c.reactor.pause = lambda t: None
    moves = []
    power = []

    def move(target, **kwargs):
        moves.append(target)
        if cause == "motor":
            raise RuntimeError("stopped")
        if cause == "abort":
            c.abort = True
        if cause == "delay":
            c.reactor.monotonic = lambda: 12
        if cause == "lost":
            c.guard.epoch = object()
        if cause == "heater":
            c.lookup("heater_bed").data["target"] = 30
        if cause == "encoder":
            box["motion_edges"] += 1
        if cause == "path":
            box["path_changes"] += 2
        if cause == "other_replaced":
            box["lane_changes"][0] += 2
        if cause == "wrong_lane":
            box["present"][0] = False
            box["lane_changes"][0] += 1
        if cause == "bounce":
            box["lane_changes"][1] += 2
        if target == -0.5 and cause in ("ok", "reinsert", "stop_settle"):
            box["present"][1] = False
            box["lane_changes"][1] += 1

    c.hardware["plus4_handover plus4_lane1"] = SimpleNamespace(
        do_move=move, do_enable=power.append, do_set_position=lambda n: None
    )
    task = c.station = station.Station(c, "slot1", False, 7, 10, eject=True)
    if cause in ("ok", "reinsert", "stop_settle"):
        task.advance()
        assert c.phase == "box_eject_settle"
        task.advance()
        assert c.station is task
        c.reactor.monotonic = lambda: 12.5
        c.guard.last = 12.5
        if cause == "ok":
            task.advance()
            assert c.phase == "idle" and c.station is None
        else:
            if cause == "reinsert":
                box["present"][1] = True
                box["lane_changes"][1] += 1
            else:
                c.abort = True
            with pytest.raises(ValueError):
                task.advance()
        assert moves == [-0.25, -0.5]
    else:
        with pytest.raises(RuntimeError if cause == "motor" else ValueError):
            task.advance()
        assert moves == ([-0.25, -0.5, -0.75] if cause == "no_edge" else [-0.25])
    assert power == [False] and not c.commands


@pytest.mark.parametrize(
    "cause",
    ["missing", "unmeasured", "loaded_elsewhere", "empty", "busy", "occupied", "stale_panel"],
)
def test_eject_invalid_request_never_starts(change, cause):
    c = change
    c.profile["lanes"]["slot1"] = {"step_mm": 0.25, "total_max_mm": 2}
    if cause != "missing":
        c.automatic["eject_mm"] = {"slot1": 0.5}
    if cause == "loaded_elsewhere":
        c.guard.slot = "slot0"
    if cause == "empty":
        c.lookup(colours.BOX).data["present"][1] = False
    if cause == "busy":
        c.sd.current_file = object()
    if cause == "occupied":
        c.lookup(colours.SWITCH).data["filament_detected"] = True
    panel = None
    if cause == "stale_panel":
        panel = "a" * 32
        c.devices.panel = "2.1.3"
        c.devices.state = "connected"
        c.hardware["plus4_panel"] = status(profile="2.1.3", instance=panel, job=0)
    with pytest.raises(ValueError):
        station.Station(
            c,
            "slot0" if cause == "unmeasured" else "slot1",
            False,
            7,
            10,
            eject=True,
            panel=panel,
            evidence={},
        )
    assert c.phase == "idle" and not c.commands
