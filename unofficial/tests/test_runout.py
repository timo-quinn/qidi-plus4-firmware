"""Runout continuity, service routing and sensor limits without physical hardware."""

from types import SimpleNamespace

import pytest

from unofficial.handover import colours, printing, runout

PLAN = {
    "area": [8, 8, 25, 25],
    "travel_z": 4,
    "path_max_mm": 1,
    "tail_min_mm": 0.5,
    "tail_max_mm": 1.5,
}
AUTO = {"runout": PLAN, "motion_distance": 8, "spares": {"T0": "slot2"}}
SERVICE = {"entry": [10, 10], "z": 1}
START = (20, 20, 1.5)
ENTRY = (10, 10, 1)
LIMITS = {"step_mm": 0.25, "gap_mm": 0.5}


@pytest.mark.parametrize(
    "override",
    [
        {"runout": True},
        {"motion_distance": None, "spares": {}},
        {"spares": None},
        *(
            {"runout": {**PLAN, **fields}}
            for fields in [
                {"travel_z": 1.5},
                {"travel_z": 286},
                {"travel_z": float("nan")},
                {"area": [12, 12, 20, 20]},
                {"area": [8, 8, 306, 25]},
                {"area": [8, 25, 10, 8]},
                {"area": [8, 8, 20]},
                {"path_max_mm": 0},
                {"path_max_mm": True},
                {"tail_min_mm": 2},
                {"tail_max_mm": 1601},
                {"extra": True},
            ]
        ),
    ],
)
def test_runout_requires_measured_clearance_and_bounded_tail(override):
    with pytest.raises(ValueError):
        printing.check_runout({**AUTO, **override}, SERVICE)


@pytest.mark.parametrize(
    "start", [(7, 12, 2), (26, 10, 1), (11, 7, 1), (10, 26, 2), (20, 20, 3.1), (9, 9, -1)]
)
def test_refuse_pause_outside_qualified_volume(start):
    with pytest.raises(ValueError, match="clearance"):
        runout.itinerary(PLAN, start, ENTRY)


def test_lift_and_reverse_without_extrusion():
    printing.check_runout(AUTO, SERVICE)
    points = runout.itinerary(PLAN, START, ENTRY)
    assert points == (START, (20, 20, 4), (10, 10, 4), ENTRY)
    moves = [[*START, 17.25]]

    def move(target, speed):
        assert target[3] == 17.25 and speed == 5
        previous = moves[-1]
        assert sum((x - y) ** 2 for x, y in zip(previous, target)) <= 25.0001
        if target[:2] != previous[:2]:
            assert target[2] == previous[2] == 4
        moves.append(target)

    tool = SimpleNamespace(
        get_position=lambda: moves[-1], manual_move=move, wait_moves=lambda: None
    )
    runout.travel(tool, points, lambda: None)
    assert moves[-1] == [*ENTRY, 17.25]
    runout.travel(tool, points[::-1], lambda: None)
    assert moves[-1] == [*START, 17.25]


def test_abort_after_lift_has_no_further_motion():
    moves = [[*START, 0]]
    tool = SimpleNamespace(
        get_position=lambda: moves[-1],
        manual_move=lambda pos, _: moves.append(pos),
        wait_moves=lambda: None,
    )

    def check():
        if len(moves) > 1:
            raise ValueError("Aborted")

    with pytest.raises(ValueError, match="Aborted"):
        runout.travel(tool, runout.itinerary(PLAN, START, ENTRY), check)
    assert moves == [[*START, 0], [20, 20, 4, 0]]


FULL = (True, True, 0)
PULSE = (True, True, 1)
RELEASE = (False, True, 2)
EMPTY = (False, False, 2)


def test_tail_release_uses_ordered_distinct_switches():
    samples = iter([FULL, PULSE, RELEASE, RELEASE, EMPTY])
    steps = []
    assert runout.clear_tail(PLAN, LIMITS, samples.__next__, steps.append) == 1
    assert steps == [0.25] * 4


@pytest.mark.parametrize(
    "samples,reason,count",
    [
        ([EMPTY], "Missing tail", 0),
        ([FULL, (True, False, 1)], "before or with", 1),
        ([FULL, EMPTY], "before or with", 1),
        ([FULL, PULSE, FULL], "reset", 2),
        ([FULL, (False, True, 0)], "No motion", 1),
        ([FULL, FULL, FULL], "stalled", 2),
        ([(True, True, i) for i in range(5)], "did not clear", 4),
        ([FULL, PULSE, RELEASE, EMPTY], "too early", 3),
        ([FULL, PULSE, RELEASE, (True, True, 2)], "Unexpected motion", 3),
        ([FULL, PULSE, RELEASE, (False, True, 3)], "Unexpected motion", 3),
        ([FULL, PULSE] + [RELEASE] * 7, "did not clear inlet", 8),
    ],
)
def test_tail_disposal_stops_without_retry(samples, reason, count):
    steps = []
    with pytest.raises(ValueError, match=reason):
        runout.clear_tail(PLAN, LIMITS, iter(samples).__next__, steps.append)
    assert len(steps) == count


@pytest.fixture
def active():
    c = colours.Colours.__new__(colours.Colours)
    c.automatic = AUTO
    c.profile = {"automatic": AUTO, "tools": {"T0": "slot0", "T1": "slot1"}}
    c.devices = SimpleNamespace(slot="slot0")
    c.initial = {"slot0": (True, 0), "slot1": (True, 0), "slot2": (True, 0), "slot3": (False, 0)}
    c.counters = [0] * 4
    c.active_path = 1
    c.active_epoch = object()
    c.guard = SimpleNamespace(
        epoch=c.active_epoch,
        reason="changed",
        lost_slot="slot0",
        stats=SimpleNamespace(print_start_time=11, last_pause_time=17),
        motion=SimpleNamespace(stalled=False, invalid=False),
        pause_requested=True,
        pause=SimpleNamespace(is_paused=True),
        last=20,
        stable_since=19,
        _mode=lambda _: "paused",
        signature=("paused", 42),
        _observe=lambda *a, **kw: 42,
    )
    c.tools = SimpleNamespace(
        pending=None,
        mapping=c.profile["tools"].copy(),
        m600=SimpleNamespace(get_status=lambda _: {"pending": False}),
    )
    c.sd = SimpleNamespace(file_position=45)
    c.tool = SimpleNamespace(get_position=lambda: [*START, 1])
    move = SimpleNamespace(
        last_position=[*START, 1], saved_states={"PAUSE_STATE": {"last_position": [*START, 1]}}
    )
    c.box = {
        "present": [False, True, True, False],
        "online": True,
        "lane_changes": [1, 0, 0, 0],
        "path_changes": 1,
        "path_occupied": True,
    }
    c.lookup = {
        colours.BOX: SimpleNamespace(get_status=lambda _: c.box),
        colours.SWITCH: SimpleNamespace(get_status=lambda _: {"filament_detected": True}),
        "gcode_move": move,
    }.__getitem__
    return c


def test_change_is_bound_to_original_guard_pause(active):
    c = active
    c.detect_runout(20)
    assert c.phase == "runout_wait" and c.dest == "slot2"
    assert c.tools.mapping == c.profile["tools"]
    assert not c.recovery.ready(20)
    c.guard.last = 21
    assert c.recovery.ready(21)


@pytest.mark.parametrize(
    "reason", ["motion_stall", "gap", "path", "filament", "offline", "pause_failed"]
)
def test_no_recovery_from_unrelated_fault(active, reason):
    active.guard.reason = reason
    with pytest.raises(ValueError):
        active.detect_runout(20)
    assert active.recovery is None


@pytest.mark.parametrize(
    "fields",
    [
        {"present": [True, True, True, False], "lane_changes": [2, 0, 0, 0]},
        {"path_changes": 3},
        {"path_occupied": False},
        {"lane_changes": [1, 2, 0, 0]},
        {"lane_changes": [1, 0, 2, 0]},
        {"present": [False, True, False, False]},
    ],
)
def test_no_recovery_from_ambiguous_path_or_replaced_spool(active, fields):
    active.box.update(fields)
    with pytest.raises(ValueError):
        active.detect_runout(20)
    assert active.recovery is None


def test_manual_pause_is_not_a_runout_pause(active):
    active.guard.pause_requested = False
    active.detect_runout(20)
    assert not active.recovery.ready(20)
    assert active.recovery.state is None


@pytest.mark.parametrize(
    "field", ["job", "pause", "file", "state", "position", "epoch", "stale", "stall", "pending"]
)
def test_waiting_recovery_rejects_changes(active, field):
    c = active
    c.detect_runout(20)
    assert not c.recovery.ready(20)
    c.guard.last = 21
    if field == "job":
        c.guard.stats.print_start_time = 12
    elif field == "pause":
        c.guard.stats.last_pause_time = 18
    elif field == "file":
        c.sd.file_position += 1
    elif field == "state":
        c.lookup("gcode_move").saved_states["PAUSE_STATE"]["last_position"][0] += 1
    elif field == "position":
        c.tool.get_position = lambda: [*ENTRY, 1]
    elif field == "epoch":
        c.guard.epoch = object()
    elif field == "stale":
        c.guard.last = 19
    elif field == "stall":
        c.guard.motion.stalled = True
    elif field == "pending":
        c.tools.pending = "T1"
    with pytest.raises(ValueError):
        c.recovery.ready(21)
    assert c.tools.mapping == c.profile["tools"]


def test_early_resume_refused_during_runout(active):
    active.detect_runout(20)
    with pytest.raises(ValueError, match="owns"):
        active.resume(SimpleNamespace(error=ValueError))


@pytest.fixture
def changing(active):
    c = active
    c.guard.reason = None
    c.guard.pause_requested = False
    c.tools.pending = "T1"
    c.tools.job = 11
    c.tools.m600.get_status = lambda now: {"pending": True}
    c.tools._same_pause = lambda now: now >= 21
    c.sd.is_active = lambda: False
    c.transit = runout.PauseRoute(c, "T1", {"area": PLAN["area"], "travel_z": 4})
    return c


def test_change_waits_for_sd_to_stop_and_original_pause_to_settle(changing):
    c = changing
    c.sd.is_active = lambda: True
    assert not c.transit.ready(20)
    assert c.transit.state is None
    c.sd.file_position += 1
    c.sd.is_active = lambda: False
    assert not c.transit.ready(20)
    with pytest.raises(ValueError, match="owns"):
        c.resume(SimpleNamespace(error=ValueError))
    assert c.transit.ready(21)
    assert c.transit.position == 46


@pytest.mark.parametrize(
    "field",
    [
        "job",
        "pause",
        "sd",
        "state",
        "position",
        "epoch",
        "tool",
        "m600",
        "guard",
        "resume",
        "transform",
    ],
)
def test_automatic_parking_requires_an_unchanged_tool_pause(changing, field):
    c = changing
    assert not c.transit.ready(20)
    if field == "job":
        c.guard.stats.print_start_time = 12
    elif field == "pause":
        c.guard.stats.last_pause_time = 18
    elif field == "sd":
        c.sd.file_position += 1
    elif field == "state":
        c.lookup("gcode_move").saved_states["PAUSE_STATE"]["last_position"][0] += 1
    elif field == "position":
        c.tool.get_position = lambda: [*ENTRY, 1]
    elif field == "epoch":
        c.guard.epoch = object()
    elif field == "tool":
        c.tools.pending = "T0"
    elif field == "m600":
        c.tools.m600.get_status = lambda now: {"pending": False}
    elif field == "guard":
        c.guard.reason = "changed"
    elif field == "resume":
        c.guard.pause.is_paused = False
    elif field == "transform":
        c.lookup("gcode_move").last_position[2] += 1
    with pytest.raises(ValueError):
        c.transit.ready(21)
    assert c.tools.mapping == c.profile["tools"]


@pytest.mark.parametrize("source", ["slot2", "slot3"])
def test_active_spare_can_only_advance_to_a_later_spare(active, source):
    c = active
    c.automatic = c.profile["automatic"] = {**AUTO, "spares": {"T0": ["slot2", "slot3"]}}
    c.initial["slot3"] = (True, 0)
    c.tools.mapping["T0"] = c.guard.lost_slot = c.devices.slot = source
    c.counters = [1, 0, int(source == "slot3"), 0]
    c.box.update(
        present=[False, True, False, source == "slot2"],
        lane_changes=[1, 0, 1, int(source == "slot3")],
    )
    if source == "slot3":
        with pytest.raises(ValueError, match="exhausted"):
            c.detect_runout(20)
        assert c.recovery is None
    else:
        c.detect_runout(20)
        assert c.phase == "runout_wait" and c.dest == "slot3"
        assert c.recovery.ready(20) is False
    assert c.tools.mapping["T0"] == source


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("stale", "Stale Box guard"),
        ("missing", "Stale Box guard"),
        ("future", "Stale Box guard"),
        ("rearmed", "Box guard changed"),
        ("invalid", "Invalid Box motion"),
        ("stall", "Box motion stalled"),
        ("job", "Service job changed"),
        ("mapping", "Service job changed"),
        ("stamp", "Service job changed"),
    ],
)
def test_travel_identifies_lost_supervision(changing, fault, message):
    c = changing
    c.job = SimpleNamespace(stamp="file")
    c.original = "file"
    assert c.transit.ready(21)
    c.transit.verify_service(21)
    if fault == "stale":
        c.guard.last = 19.99
    elif fault == "missing":
        c.guard.last = None
    elif fault == "future":
        c.guard.last = 21.01
    elif fault == "rearmed":
        c.guard.epoch = object()
    elif fault == "invalid":
        c.guard.motion.invalid = True
    elif fault == "stall":
        c.guard.motion.stalled = True
    elif fault == "job":
        c.tools.job += 1
    elif fault == "mapping":
        c.tools.pending = "T0"
    elif fault == "stamp":
        c.job.stamp = "changed"
    with pytest.raises(ValueError, match=message):
        c.transit.verify_service(21)
