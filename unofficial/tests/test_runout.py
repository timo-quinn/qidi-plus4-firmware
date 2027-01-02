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
        print_stats=SimpleNamespace(print_start_time=11, last_pause_time=17),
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
    objects = {
        colours.BOX: SimpleNamespace(get_status=lambda _: c.box),
        colours.SWITCH: SimpleNamespace(get_status=lambda _: {"filament_detected": True}),
        "gcode_move": move,
    }
    c.objects = objects
    c.lookup = objects.__getitem__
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
        c.guard.print_stats.print_start_time = 12
    elif field == "pause":
        c.guard.print_stats.last_pause_time = 18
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
        c.guard.print_stats.print_start_time = 12
    elif field == "pause":
        c.guard.print_stats.last_pause_time = 18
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


@pytest.fixture
def paused_service(changing, tmp_path, monkeypatch):
    import sys

    from unofficial.printer import plus4_job

    monkeypatch.setitem(sys.modules, "extras.plus4_job", plus4_job)
    c = changing
    c.phase = "stabilizing"
    c.position, c.pause = 45, 17
    c.guard.pause.sd_paused = c.guard.pause.pause_command_sent = True
    c.abort, c.client, c.deadline = False, None, 42
    c.printer = SimpleNamespace(get_state_message=lambda: ("", "ready"))
    c.tool.get_status = lambda now: {"homed_axes": "xyz"}
    c.tool.get_position = lambda: [*ENTRY, 0]
    c.path = SimpleNamespace(points={"entry": ENTRY[:2]}, z=1)
    c.profile["hotend"] = 205
    c.origin, c.dest, c.before = "slot0", "slot1", 1
    c.box.update(
        present=[True, True, True, False],
        lane_changes=[0] * 4,
        path_changes=3,
        motion_edges=8,
        motion_mode="polling",
        auto_insert=False,
    )
    c.objects[colours.SWITCH].get_status = lambda now: {"enabled": True, "filament_detected": True}
    c.objects["extruder"] = SimpleNamespace(
        get_status=lambda now: {"can_extrude": True, "target": 205, "temperature": 205}
    )
    c.transit.state = c.transit.saved().copy()
    c.reactor = SimpleNamespace(now=21, monotonic=lambda: c.reactor.now)
    c.guard.last = 20.9
    with (tmp_path / "job.gcode").open("w+") as job:
        c.file = c.sd.current_file = SimpleNamespace(fileno=job.fileno)
        c.original = plus4_job._stamp(c.file)
        c.job = SimpleNamespace(selected=c.file, stamp=c.original)
        yield c


def test_guard_polled_during_sd_descriptor_lookup_is_fresh(paused_service):
    c = paused_service
    descriptor = c.file.fileno

    def fileno():
        c.guard.last = 21.0002
        c.reactor.now = 21.0004
        return descriptor()

    c.file.fileno = fileno
    assert c.check() == (True, True, 8)


@pytest.mark.parametrize(
    "event", ["missed", "gap", "backwards", "late", "cancel", "position", "replaced", "expired"]
)
def test_sd_wait_must_not_mask_lost_supervision(paused_service, event):
    c = paused_service
    descriptor = c.file.fileno
    if event == "missed":
        c.guard.last = 19

    def fileno():
        c.reactor.now = 21.2
        if event == "gap":
            c.reactor.now = 22.2
            c.guard.last = 22.1
        elif event == "backwards":
            c.reactor.now = 20.95
        elif event == "late":
            c.guard.last = 20.15
        elif event == "missed":
            c.guard.last = 21.1
        elif event == "cancel":
            c.abort = True
        elif event == "position":
            c.sd.file_position += 1
        elif event == "replaced":
            c.sd.current_file = None
        elif event == "expired":
            c.deadline = 21.1
        return descriptor()

    c.file.fileno = fileno
    with pytest.raises(ValueError):
        c.check()


@pytest.fixture
def parking(paused_service):
    c = paused_service
    c.phase = "parking"
    c.guard.slot = "slot0"
    c.guard.token = (0, (1,))
    c.automatic = c.profile["automatic"] = {"spares": {"T1": "slot2"}}
    c.box.update(path_changes=1, lane_changes=[0, 1, 0, 0], present=[True, False, True, False])
    return c


def test_parked_destination_loss_selects_spare_before_cut(parking):
    c = parking
    assert c.check() == (True, True, 8)
    assert c.tools.mapping == {"T0": "slot0", "T1": "slot2"}
    assert c.dest == "slot2" and c.counters == [0, 1, 0, 0]
    assert c.check() == (True, True, 8)


def test_wait_at_entry_after_late_loss_before_cutting(parking):
    c = parking
    c.tools.source_slot = c.origin
    c.tools.source_changes = 1
    c.box.update(present=[True, True, True, False], lane_changes=[0] * 4)
    c.transit.position, c.transit.pause, c.transit.start_position = 45, 17, (*START, 1)
    c.tool.get_position = lambda: list(c.transit.start_position)
    c.tool.wait_moves = lambda: None
    moves = []

    def move(target, speed):
        c.tool.get_position = lambda: list(target)
        moves.append(target)
        if len(moves) == 1:
            c.box.update(present=[True, False, True, False], lane_changes=[0, 1, 0, 0])

    c.tool.manual_move = move
    c.begin()
    assert c.phase == "spare_wait" and c.dest == "slot2"
    assert moves[-1] == [*ENTRY, 1]
    assert all(m[3] == 1 for m in moves)


@pytest.mark.parametrize(
    "reason",
    [
        "new_spool",
        "counter",
        "other",
        "active",
        "path",
        "inlet",
        "offline",
        "rearmed",
        "guard",
        "no_spare",
        "already_cut",
        "second_loss",
    ],
)
def test_ambiguous_loss_never_reassigns_a_parked_lane(parking, reason):
    c = parking
    if reason == "new_spool":
        c.initial["slot2"] = (False, 0)
    elif reason == "counter":
        c.box["lane_changes"][1] = 3
    elif reason == "other":
        c.box["lane_changes"][2] = 2
    elif reason == "active":
        c.box["present"][0] = False
    elif reason == "path":
        c.box["path_changes"] += 2
    elif reason == "inlet":
        c.lookup(colours.SWITCH).get_status = lambda now: {
            "enabled": True,
            "filament_detected": False,
        }
    elif reason == "offline":
        c.box["online"] = False
    elif reason == "rearmed":
        c.guard.epoch = object()
    elif reason == "guard":
        c.guard.reason = "gap"
    elif reason == "no_spare":
        c.automatic["spares"] = {}
    elif reason == "already_cut":
        c.phase = "unloading"
    elif reason == "second_loss":
        c.automatic["spares"] = {"T1": ["slot2", "slot3"]}
        c.initial["slot3"] = (True, 0)
        c.box["present"][3] = True
        c.check()
        c.box["present"][2] = False
        c.box["lane_changes"][2] += 1
    before = c.tools.mapping.copy()
    with pytest.raises(ValueError):
        c.check()
    assert c.tools.mapping == before


@pytest.mark.parametrize("phase", ["initial_feed", "heating"])
def test_abort_during_sd_lookup_stops_cold_feed_or_heating(paused_service, phase):
    c = paused_service
    c.phase = phase
    c.transit = c.guard.slot = None
    c.guard.pause.is_paused = c.guard.pause.pause_command_sent = False
    c.sd.file_position = 0
    c.sd.is_cmd_from_sd = lambda: True
    c.sd.must_pause_work = False
    c.required = [c.dest]
    c.box["path_changes"] = 2
    c.printer.lookup_object = c.lookup
    actions = []
    c.objects.update(
        heaters=SimpleNamespace(
            get_status=lambda now: {"available_heaters": ["extruder", "heater_bed"]},
            turn_off_all_heaters=lambda: actions.append("off"),
        ),
        heater_bed=SimpleNamespace(get_status=lambda now: {"target": 0, "temperature": 20}),
        extruder=SimpleNamespace(get_status=lambda now: {"target": 0, "temperature": 20}),
        z_tilt=SimpleNamespace(get_status=lambda now: {"applied": True}),
        bed_mesh=SimpleNamespace(get_status=lambda now: {"mesh_matrix": [[0]]}),
    )
    descriptor = c.file.fileno

    def cancel():
        c.abort = True
        return descriptor()

    c.file.fileno = cancel
    if phase == "initial_feed":
        with pytest.raises(ValueError, match="Initial feed interrupted"):
            c.initial_sample()
    else:
        c.native_start = lambda cmd: actions.append("heat")
        with pytest.raises(ValueError, match="Automatic prime stopped"):
            c.print_start(SimpleNamespace(error=ValueError))
        assert actions == ["off"]


@pytest.mark.parametrize(
    "condition",
    ["just_arrived", "unstable", "not_idle", "sample", "moved", "bounce", "spare_lost", "timeout"],
)
def test_spare_wait_keeps_cutter_idle_until_stable_at_entry(parking, condition):
    from contextlib import nullcontext

    c = parking
    c.check()
    c.phase = "spare_wait"
    c.transit.arrived = 18
    c.guard.stable_since = 18
    c.printer.is_shutdown = lambda: False
    commands = []
    lock = nullcontext()
    lock.test = lambda: False
    c.gcode = SimpleNamespace(get_mutex=lambda: lock, run_script_from_command=commands.append)
    c.tool.manual_move = lambda target, speed: pytest.fail("Premature cutter motion")
    if condition == "just_arrived":
        c.transit.arrived = 19.1
    elif condition == "unstable":
        c.guard.stable_since = 19.1
    elif condition == "not_idle":
        c.tools._same_pause = lambda now: False
    elif condition == "sample":
        c.guard.signature = ("paused", 43)
    elif condition == "moved":
        c.tool.get_position = lambda: [*START, 0]
    elif condition == "bounce":
        c.box["present"][1] = True
        c.box["lane_changes"][1] += 1
    elif condition == "spare_lost":
        c.box["present"][2] = False
        c.box["lane_changes"][2] += 1
    elif condition == "timeout":
        c.deadline = 21
    c.poll(21)
    if condition in ("moved", "bounce", "spare_lost", "timeout"):
        assert c.phase == "fault" and c.fault_phase == "spare_wait"
        assert commands == ["CANCEL_PRINT"]
    else:
        assert c.phase == "spare_wait" and not commands


@pytest.fixture
def change_loss(changing):
    return exhaust_at_pause(changing, AUTO["spares"])


def exhaust_at_pause(c, spares):
    c.phase = "settling"
    c.automatic = c.profile["automatic"] = {**AUTO, "transit": c.transit.plan, "spares": spares}
    c.tools.source_slot = c.devices.slot
    c.tools.source_changes = c.active_path
    c.guard.pause.sd_paused = c.guard.pause.pause_command_sent = True
    assert not c.transit.ready(20)
    c.guard.reason = "changed"
    return c


def test_runout_at_pending_colour_change_keeps_the_requested_tool(change_loss):
    c = change_loss
    c.detect_runout(20)
    assert c.phase == "runout_wait" and c.dest == "slot1"
    assert c.tools.pending == "T1" and c.tools.mapping == c.profile["tools"]
    assert not c.recovery.ready(20)
    c.guard.last = 21
    assert c.recovery.ready(21)
    assert c.recovery.tool == "T1" and c.recovery.source == "slot0"
    with pytest.raises(ValueError, match="owns"):
        c.resume(SimpleNamespace(error=ValueError))


@pytest.mark.parametrize(
    "field",
    [
        "position",
        "job",
        "tool",
        "state",
        "guard",
        "owner",
        "source",
        "counter",
        "pause",
        "marker",
        "active",
        "destination",
        "spare",
        "epoch",
        "motion",
    ],
)
def test_overlap_rejects_a_changed_request_or_manual_pause(change_loss, field):
    c = change_loss
    if field == "position":
        c.sd.file_position += 1
    elif field == "job":
        c.tools.job = 12
    elif field == "tool":
        c.tools.pending = "T0"
    elif field == "state":
        c.lookup("gcode_move").saved_states["PAUSE_STATE"]["last_position"][0] += 1
    elif field == "guard":
        c.guard.reason = "gap"
    elif field == "owner":
        c.guard.pause_requested = True
    elif field == "source":
        c.tools.source_slot = "slot2"
    elif field == "counter":
        c.tools.source_changes += 2
    elif field == "pause":
        c.guard.pause.sd_paused = False
    elif field == "marker":
        c.tools.m600.get_status = lambda now: {"pending": False}
    elif field == "active":
        c.sd.is_active = lambda: True
    elif field == "destination":
        c.box["present"][1] = False
    elif field == "spare":
        c.box["present"][2] = False
    elif field == "epoch":
        c.guard.epoch = object()
    elif field == "motion":
        c.guard.motion.stalled = True
    with pytest.raises(ValueError):
        c.detect_runout(20)
        c.recovery.ready(20)
    assert c.tools.mapping == c.profile["tools"]


@pytest.mark.parametrize(
    "field", ["mapping", "marker", "owner", "file", "source", "counter", "state"]
)
def test_request_remains_bound_to_same_pause_while_tail_settles(change_loss, field):
    c = change_loss
    c.detect_runout(20)
    assert not c.recovery.ready(20)
    c.guard.last = 21
    if field == "mapping":
        c.tools.mapping["T0"] = "slot2"
    elif field == "marker":
        c.tools.m600.get_status = lambda now: {"pending": False}
    elif field == "owner":
        c.guard.pause_requested = True
    elif field == "file":
        c.sd.file_position += 1
    elif field == "source":
        c.tools.source_slot = "slot2"
    elif field == "counter":
        c.tools.source_changes += 2
    elif field == "state":
        c.lookup("gcode_move").saved_states["PAUSE_STATE"]["last_position"][2] += 1
    with pytest.raises(ValueError):
        c.recovery.ready(21)


@pytest.mark.parametrize(
    "field", ["no_transit", "no_runout", "parking", "mapping", "coordinates", "pause_time"]
)
def test_combined_recovery_only_during_original_settling_pause(change_loss, field):
    c = change_loss
    if field == "no_transit":
        del c.automatic["transit"]
    elif field == "no_runout":
        del c.automatic["runout"]
    elif field == "parking":
        c.phase = "parking"
    elif field == "mapping":
        c.tools.mapping["T1"] = "slot3"
    elif field == "coordinates":
        c.tool.get_position = lambda: [*ENTRY, 1]
    elif field == "pause_time":
        c.guard.print_stats.last_pause_time += 1
    with pytest.raises(ValueError):
        c.detect_runout(20)
    assert c.recovery is None and c.tools.pending == "T1"


@pytest.mark.parametrize("profile", ["transit", "runout"])
def test_both_travel_areas_must_allow_the_tool_pause(change_loss, profile):
    c = change_loss
    c.path = SimpleNamespace(points={"entry": ENTRY[:2]}, z=1)
    c.automatic[profile] = {**c.automatic[profile], "area": [8, 8, 15, 15]}
    c.reactor = SimpleNamespace(monotonic=lambda: 21)
    c.detect_runout(20)
    c.guard.last = 21
    assert c.recovery.ready(21)
    with pytest.raises(ValueError, match="outside measured"):
        c.recovery.start()
    assert c.phase == "runout_wait" and c.tool.get_position() == [*START, 1]


def test_runout_seen_at_first_poll_of_pending_tool(change_loss):
    from contextlib import nullcontext

    c = change_loss
    c.phase = "printing"
    c.transit = None
    c.abort = False
    c.sd.current_file = c.file = object()
    c.reactor = SimpleNamespace(monotonic=lambda: 20)
    lock = nullcontext()
    lock.test = lambda: False
    c.gcode = SimpleNamespace(get_mutex=lambda: lock)
    c.poll(20)
    assert c.phase == "runout_wait" and c.recovery.commanded
    assert c.tools.pending == "T1" and c.dest == "slot1"


@pytest.mark.parametrize("depleted", ["T0", "T1", None])
def test_runout_routes_by_logical_tool_with_nondefault_lanes(changing, depleted):
    c = changing
    # T1 runs out during a switch back to T0. Either may already be on a spare.
    c.profile["tools"] = {"T0": "slot3", "T1": "slot2"}
    c.tools.mapping = c.profile["tools"].copy()
    spares = {"T1": "slot0"}
    c.initial["slot3"] = (True, 0)
    if depleted:
        spares = {"T1": ["slot1", "slot0"]} if depleted == "T1" else {"T0": "slot1", "T1": "slot0"}
        c.counters[int(c.tools.mapping[depleted][-1])] = 1
        c.tools.mapping[depleted] = "slot1"
    else:
        c.profile["tools"]["T2"] = c.tools.mapping["T2"] = "slot1"
    c.tools.pending = "T0"
    c.transit = runout.PauseRoute(c, "T0", c.transit.plan)
    c.devices.slot = c.guard.lost_slot = c.tools.mapping["T1"]
    counters = c.counters.copy()
    counters[int(c.devices.slot[-1])] += 1
    c.box.update(present=[n == 0 for n in counters], lane_changes=counters)
    exhaust_at_pause(c, spares)
    c.detect_runout(20)
    c.guard.last = 21
    assert c.recovery.ready(21)
    assert c.recovery.tool == "T0"
    assert c.dest == ("slot1" if depleted == "T0" else "slot3")
    assert (
        colours.route("T1", c.profile, c.tools.mapping, c.initial, colours.inventory(c.box))
        == "slot0"
    )


@pytest.fixture
def spare_loss(active):
    c = active
    c.automatic = c.profile["automatic"] = {**AUTO, "spares": {"T0": ["slot2", "slot3"]}}
    c.initial["slot3"] = (True, 0)
    c.box["present"][3] = True
    c.detect_runout(20)
    assert c.dest == "slot2" and not c.recovery.ready(20)
    c.guard.last = 21
    c.box.update(present=[False, True, False, True], lane_changes=[1, 0, 1, 0])
    return c


def test_lost_first_spare_while_paused_waits_for_verified_second(spare_loss):
    c = spare_loss
    assert not c.recovery.ready(21)
    assert c.recovery.destination == c.dest == "slot3"
    assert c.counters == [1, 0, 1, 0]
    assert c.tools.mapping == c.profile["tools"]
    c.guard.last = 22.99
    assert not c.recovery.ready(22.99)
    c.guard.last = 23
    assert c.recovery.ready(23)
    assert c.tools.mapping == c.profile["tools"]


def test_pending_spare_visible_without_publishing_an_active_lane(spare_loss):
    c = spare_loss
    c.ticket = c.reason = None
    c.completed = 0
    assert c.status()["pending_spare"] == "slot2"
    assert not c.recovery.ready(21)
    assert c.status()["pending_spare"] == "slot3"
    assert not c.status()["using_spares"]
    c.phase = "fault"
    assert c.status()["pending_spare"] is None


@pytest.mark.parametrize(
    "event",
    [
        "source_returned",
        "other_loss",
        "spare_replaced",
        "no_counter",
        "double_edge",
        "tail_gone",
        "path_reopened",
        "inlet_clear",
        "offline",
        "missing_backup",
        "changed_mapping",
        "manual_pause",
        "after_motion",
        "both_missing",
    ],
)
def test_unproven_spare_loss_never_changes_destination(spare_loss, event):
    c = spare_loss
    if event == "source_returned":
        c.box["present"][0] = True
        c.box["lane_changes"][0] += 1
    elif event == "other_loss":
        c.box["present"][1] = False
        c.box["lane_changes"][1] += 1
    elif event == "spare_replaced":
        c.box["lane_changes"][3] += 2
    elif event == "no_counter":
        c.box["lane_changes"][2] = 0
    elif event == "double_edge":
        c.box["lane_changes"][2] = 2
    elif event == "tail_gone":
        c.box["path_occupied"] = False
    elif event == "path_reopened":
        c.box["path_changes"] += 2
    elif event == "inlet_clear":
        c.lookup(colours.SWITCH).get_status = lambda now: {"filament_detected": False}
    elif event == "offline":
        c.box["online"] = False
    elif event == "missing_backup":
        c.initial["slot3"] = (False, 0)
        c.box["present"][3] = False
    elif event == "changed_mapping":
        c.tools.mapping["T1"] = "slot3"
    elif event == "manual_pause":
        c.guard.pause_requested = False
    elif event == "after_motion":
        c.phase = "parking"
    elif event == "both_missing":
        c.box["present"][3] = False
        c.box["lane_changes"][3] += 1
    if event == "manual_pause":
        assert not c.recovery.ready(21)
    else:
        with pytest.raises(ValueError):
            c.recovery.ready(21)
    assert c.recovery.destination == c.dest == "slot2"
    assert c.counters == [1, 0, 0, 0]


@pytest.mark.parametrize("lane", [0, 1, 2, 3])
def test_any_later_lane_change_cancels_second_spare_selection(spare_loss, lane):
    c = spare_loss
    assert not c.recovery.ready(21)
    c.guard.last = 23
    c.box["present"][lane] = not c.box["present"][lane]
    c.box["lane_changes"][lane] += 1
    with pytest.raises(ValueError):
        c.recovery.ready(23)
    assert c.tools.mapping == c.profile["tools"]


def test_decimal_runout_steps_respect_both_switch_limits():
    samples = iter(
        [
            FULL,
            PULSE,
            (True, True, 2),
            (True, True, 3),
            (False, True, 4),
            (False, True, 4),
            (False, True, 4),
            (False, False, 4),
        ]
    )
    steps = []
    plan = dict(PLAN, path_max_mm=1.2, tail_min_mm=0.9, tail_max_mm=1.2)
    assert (
        runout.clear_tail(plan, {"step_mm": 0.3, "gap_mm": 0.3}, samples.__next__, steps.append)
        == 2.1
    )
    assert steps == [0.3] * 7


@pytest.fixture
def finishing(paused_service):
    c = paused_service
    c.finishing = True
    c.transit = None
    c.phase = "end_parking"
    c.guard.slot = c.origin = c.dest = "slot0"
    c.guard._mode = lambda _: "printing"
    c.guard.pause.pause_command_sent = c.guard.pause.is_paused = False
    c.tools.pending = None
    c.tools.m600.get_status = lambda _: {"pending": False}
    c.sd.is_active = c.sd.is_cmd_from_sd = lambda: True
    c.sd.must_pause_work = False
    c.sd.next_file_position = 55
    c.worker = c.sd.work_timer = object()
    c.started = 11
    c.terminal = (45, 55, "PRINT_END", "T0")
    c.before = c.active_path = 3
    assert c.check() == (True, True, 8)
    return c


@pytest.mark.parametrize(
    "fault", ["stale", "worker", "job", "next", "guard", "lane", "stall", "abort", "pause", "file"]
)
def test_final_unload_rechecks_live_selection_across_sd_yield(finishing, fault):
    c = finishing
    descriptor = c.file.fileno
    if fault == "stale":
        c.guard.last = 19

    def change():
        c.reactor.now = 21.3
        c.guard.last = 21.2
        if fault == "worker":
            c.sd.work_timer = object()
        elif fault == "job":
            c.guard.print_stats.print_start_time += 1
        elif fault == "next":
            c.sd.next_file_position += 1
        elif fault == "guard":
            c.guard.epoch = object()
        elif fault == "lane":
            c.tools.mapping["T0"] = "slot2"
        elif fault == "stall":
            c.guard.motion.stalled = True
        elif fault == "abort":
            c.abort = True
        elif fault == "pause":
            c.sd.must_pause_work = True
        elif fault == "file":
            c.job.selected = None
        return descriptor()

    c.file.fileno = change
    with pytest.raises(ValueError):
        c.check()


def test_final_path_requires_quiet_encoder_disabled_motor_and_released_inlet(finishing):
    c = finishing
    c.phase = "end_clear"
    c.box.update(path_changes=4, path_occupied=False)
    c.guard.reason = "filament"
    c.guard.slot = None
    c.clear_edges = 8
    c.objects[colours.SWITCH].get_status = lambda _: {"enabled": True, "filament_detected": False}
    stepper = {"plus4_handover plus4_lane0": False}
    c.objects["stepper_enable"] = SimpleNamespace(get_status=lambda _: {"steppers": stepper})
    assert c.check() == (False, False, 8)
    stepper["plus4_handover plus4_lane0"] = True
    with pytest.raises(ValueError):
        c.check()
    stepper["plus4_handover plus4_lane0"] = False
    c.box["motion_edges"] += 1
    with pytest.raises(ValueError):
        c.check()


def test_disabled_auto_reload_prevents_recovery_before_any_travel(active):
    active.reload_override = False
    with pytest.raises(ValueError, match="Active filament path lost"):
        active.detect_runout(20)
    assert active.recovery is None and active.tools.mapping == active.profile["tools"]


def test_disabled_auto_reload_prevents_parked_substitution(parking):
    parking.reload_override = False
    with pytest.raises(ValueError, match="reload disabled"):
        parking.check()
    assert parking.dest == "slot1"
    assert parking.tools.mapping == parking.profile["tools"]


def test_disabled_auto_reload_checks_only_primary_before_feed(active):
    active.automatic = dict(AUTO, auto_reload=False)
    assert active.auto_reload is False
    current = colours.inventory(active.box)
    assert active.select_lane("T1", active.tools.mapping, active.initial, current) == "slot1"
    with pytest.raises(ValueError, match="reload disabled"):
        active.select_lane("T0", active.tools.mapping, active.initial, current)
    active.reload_override = True
    assert active.select_lane("T0", active.tools.mapping, active.initial, current) == "slot2"
