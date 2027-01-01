"""Exercise commissioned tool changes without opening a serial port."""

import json
from types import SimpleNamespace

import pytest

from unofficial import printer
from unofficial.handover import candidate, colours, printctl, printing, provision
from unofficial.printer.service import ServicePath

BOX = "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00"
HOST = "a" * 64
MACHINE = "b" * 32
LIMITS = {"step_mm": 0.25, "path_max_mm": 1, "gap_mm": 0.5, "total_max_mm": 2}


def geometry():
    return {
        "entry": [10, 10],
        "approach": [12, 10],
        "cut": [13, 10],
        "chute": [10, 15],
        "brush_start": [11, 15],
        "brush_end": [12, 15],
        "z": 1,
        "clearance": [8, 8, 18, 18],
        "purge_mm": 2.5,
        "wipes": 2,
    }


def lane_files(root, lane):
    rows = []
    for i in range(4):
        status = {
            "webhooks": {"state": "ready"},
            "print_stats": {"state": "standby"},
            "pause_resume": {"is_paused": False},
            colours.SWITCH: {"enabled": True, "filament_detected": i == 3},
            colours.BOX: {
                "online": True,
                "motion_mode": "polling",
                "auto_insert": False,
                "present": [True] * 4,
                "lane_changes": [0] * 4,
                "path_occupied": i >= 2,
                "path_changes": int(i >= 2),
                "motion_edges": max(0, i - 1),
                "trace_source": printing.trace_source(MACHINE, BOX, lane),
            },
        }
        row = {"now": i / 4, "sampled_at": i / 4, "status": status}
        if i == 0:
            row.update(action="select", slot=lane)
        elif i == 1:
            row.update(action="load")
        rows.append(json.dumps(row) + "\n")
    trace = "".join(rows).encode()
    (root / (lane + ".jsonl")).write_bytes(trace)
    limits = dict(
        LIMITS,
        slot=lane,
        machine=MACHINE,
        box=BOX,
        rotation_distance=13.6,
        invert_dir=lane == "slot2",
        trace_sha256=printing.digest(trace),
    )
    (root / (lane + ".json")).write_text(json.dumps(limits))


@pytest.fixture
def plan(tmp_path):
    for lane in ("slot0", "slot2"):
        lane_files(tmp_path, lane)
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            {
                "tools": {"T0": "slot2", "T1": "slot0"},
                "hotend": 205,
                "park_mm": 0.5,
                "service": geometry(),
            }
        )
    )
    return path


def read(plan):
    return provision.colours_from(plan, MACHINE, BOX, "slot2")


def test_nonsequential_lanes_and_commissioning(plan, tmp_path):
    profile = read(plan)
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
    printing.provision(tmp_path, source, HOST, MACHINE, BOX, slot="slot2", colours=profile)
    data = (tmp_path / printing.MANIFEST).read_bytes()
    sha = printing.digest(data)
    settings = printing.validate(data, sha, HOST, MACHINE, BOX)
    doc = json.loads(data)
    assert doc["mode"] == "commissioned-colour-v1"
    config = candidate.print_config(
        tmp_path, settings, BOX, sha, **printing.accessories(doc)
    ).read_text()
    assert "[plus4_tools]\nt0: slot2\nt1: slot0\n" in config
    assert config.count("[plus4_handover plus4_lane") == 2
    assert all(f"[plus4_handover plus4_lane{i}]" in config for i in (0, 2))
    assert MACHINE not in config and BOX not in config
    doc["mode"] = "commissioned-single-spool-v1"
    modified = json.dumps(doc).encode()
    with pytest.raises(ValueError, match="identity"):
        printing.validate(modified, printing.digest(modified), HOST, MACHINE, BOX)


@pytest.mark.parametrize(
    "fields",
    [
        {"tools": {"T0": "slot2", "T1": "slot2"}},
        {"tools": {"T0": "slot0", "T1": "slot2"}},
        {"tools": {"T0": "slot2", "T2": "slot0"}},
        {"tools": {"T0": "slot2", "T1": "../slot0"}},
        {"hotend": True},
        {"hotend": 301},
        {"park_mm": 1.75},
        {"park_mm": 0},
        {"service": dict(geometry(), cut=[14, 14])},
        {"service": dict(geometry(), chute=[19, 20])},
    ],
)
def test_reject_invalid_plan(plan, fields):
    plan.write_text(json.dumps(dict(json.loads(plan.read_text()), **fields)))
    with pytest.raises(ValueError):
        read(plan)


def test_digest_and_lane_both_required(plan):
    wrong = plan.with_name("slot0.jsonl").read_bytes()
    plan.with_name("slot2.jsonl").write_bytes(wrong)
    with pytest.raises(ValueError, match="digest"):
        read(plan)
    calibration = plan.with_name("slot2.json")
    calibration.write_text(
        json.dumps(dict(json.loads(calibration.read_text()), trace_sha256=printing.digest(wrong)))
    )
    with pytest.raises(ValueError, match="trace"):
        read(plan)


class Rig:
    def __init__(self, delay_at=None):
        self.moves = []
        self.disabled = False
        self.now = 0
        self.delay_at = delay_at

    def do_set_position(self, position):
        assert position == 0

    def do_move(self, value, *, speed, accel, sync):
        assert (speed, accel, sync) == (4, 20, True)
        self.moves.append(value)

    def wait_moves(self):
        pass

    def do_enable(self, enabled):
        assert not enabled
        self.disabled = True

    def monotonic(self):
        return self.now

    def pause(self, until):
        self.now = until + (2 if len(self.moves) == self.delay_at else 0)

    def run(self, samples, loading, park=0.5):
        colours.exchange(self, self, self, iter(samples).__next__, LIMITS, park, loading)


EMPTY = (False, False, 0)
FULL = (True, True, 0)
MID = (True, False, 1)
CLEAR = (False, False, 2)


def test_reverse_parks_only_after_clear_then_drives_forward():
    reverse, forward = Rig(), Rig()
    reverse.run([FULL, MID, CLEAR, CLEAR, CLEAR], False, park=0.375)
    assert reverse.disabled
    assert reverse.moves == [-0.25, -0.5, -0.75, -0.875]
    forward.run([EMPTY, MID, (True, True, 2)], True)
    assert forward.disabled and forward.moves == [0.25, 0.5]


@pytest.mark.parametrize(
    "samples,loading,error,steps",
    [
        ([FULL], True, "initial", 0),
        ([EMPTY, (True, True, 1)], True, "order", 1),
        ([FULL, (False, True, 1)], False, "order", 1),
        ([EMPTY, MID, EMPTY], True, "reset", 2),
        ([EMPTY, MID, CLEAR], True, "Lost first", 2),
        ([EMPTY, (True, False, 0)], True, "First switch", 1),
        ([EMPTY, MID, (True, True, 1)], True, "Second switch", 2),
        ([FULL, FULL, FULL], False, "stalled", 2),
        ([(False, False, i) for i in range(5)], True, "shared", 4),
        ([(True, True, i) for i in range(7)], False, "total", 6),
        ([FULL, MID, CLEAR, (True, False, 3)], False, "parking", 3),
        ([FULL, MID, CLEAR, EMPTY], False, "reset", 3),
    ],
)
def test_refuse_fault_and_release_motor(samples, loading, error, steps):
    rig = Rig()
    with pytest.raises(ValueError, match=error):
        rig.run(samples, loading)
    assert rig.disabled and len(rig.moves) == steps


@pytest.mark.parametrize("step", [1, 2, 3])
def test_lost_supervision_including_park(step):
    rig = Rig(delay_at=step)
    with pytest.raises(ValueError, match="supervision"):
        rig.run([FULL, MID, CLEAR, CLEAR, CLEAR], False)
    assert rig.disabled and len(rig.moves) == step


def test_service_strokes_and_extrusion():
    moves = []
    position = [10, 10, 1, 12]

    def move(target, speed):
        moves.append((target[:2], target[3] - position[3], speed))
        assert target[2] == 1
        position[:] = target

    change = colours.Colours.__new__(colours.Colours)
    change.tool = SimpleNamespace(
        get_position=lambda: position, manual_move=move, wait_moves=lambda: None
    )
    change.check = lambda: None
    change.path = ServicePath(geometry())
    change.stroke("cut")
    assert moves == [(p, 0, 5) for p in [[12, 10], [13, 10], [12, 10], [10, 10]]]
    moves.clear()
    change.stroke("purge")
    assert [m for m in moves if m[1]] == [([10, 15], d, 1) for d in [1, 1, 0.5]]
    assert [p for p, d, _ in moves if not d] == [
        [10, 15],
        [11, 15],
        [12, 15],
        [11, 15],
        [12, 15],
        [11, 15],
        [10, 10],
    ]
    assert position == [10, 10, 1, 14.5]
    position[2] = 1.01
    moves.clear()
    with pytest.raises(ValueError, match="position"):
        change.stroke("cut")
    assert not moves


@pytest.mark.parametrize("action", ["cancel", "cooldown"])
def test_stop_does_not_wait_behind_gcode(monkeypatch, action):
    calls = []

    def request(work, method, **kw):
        calls.append(method)
        if method == "objects/query":
            return {
                "eventtime": 3,
                "status": {
                    "plus4_handover": {
                        "instance": "abc",
                        "colour": {"ticket": None, "phase": "purging"},
                    }
                },
            }
        assert kw["action"] == "abort-change" and kw["instance"] == "abc"
        return {"phase": "purging"}

    monkeypatch.setattr(printctl, "request", request)
    printctl.operate(None, action)
    assert calls == ["objects/query", "objects/query", "plus4/colour"]


def test_four_tool_profile_with_independent_traces(plan):
    for slot in ("slot1", "slot3"):
        lane_files(plan.parent, slot)
    doc = json.loads(plan.read_text())
    doc["tools"].update(T2="slot3", T3="slot1")
    plan.write_text(json.dumps(doc))
    profile = read(plan)
    assert len({lane["trace_sha256"] for lane in profile["lanes"].values()}) == 4
    with pytest.raises(ValueError, match="single-lane"):
        printing.accessories(
            {
                "machine": MACHINE,
                "box": BOX,
                "slot": "slot2",
                "feed": profile["lanes"]["slot2"],
                "colours": profile,
            }
        )


def test_confirmation_requires_current_instance_phase_ticket_and_time():
    from contextlib import nullcontext

    change = colours.Colours.__new__(colours.Colours)
    change.devices = SimpleNamespace(instance="live")
    change.reactor = SimpleNamespace(monotonic=lambda: 10)
    change.last = -1
    mutex = nullcontext()
    mutex.test = lambda: False
    change.gcode = SimpleNamespace(get_mutex=lambda: mutex)
    change.prompt("check_cut")
    change.completed = 0
    change.reason = None
    events = []
    change.transfer = lambda: events.append("transfer")

    def send(sample, action="transfer", ticket=change.ticket, instance="live"):
        values = {"action": action, "instance": instance, "sample": sample, "ticket": ticket}
        change.handle(
            SimpleNamespace(
                get_str=values.get,
                get_float=values.get,
                error=ValueError,
                send=lambda response: None,
                get_client_connection=lambda: None,
            )
        )

    with pytest.raises(ValueError, match="Stale"):
        send(8)
    with pytest.raises(ValueError, match="Stale"):
        send(9, instance="old")
    with pytest.raises(ValueError, match="confirmation"):
        send(9, action="purge")
    with pytest.raises(ValueError, match="confirmation"):
        send(9.1, ticket="previous")
    assert not events
    send(9.2)
    change.prompt("check_cut")
    with pytest.raises(ValueError, match="confirmation"):
        send(9.3)
    assert events == ["transfer"]


AUTO = {"engage_mm": 0.5, "release_mm": 0.5}


def automatic_profile(plan):
    data = json.loads(plan.read_text())
    data["automatic"] = AUTO
    plan.write_text(json.dumps(data))
    return read(plan)


def test_automatic_profile_is_explicit_and_distinct(plan):
    plain = read(plan)
    profile = automatic_profile(plan)
    assert printing.colour_mode(plain) == "commissioned-colour-v1"
    assert printing.colour_mode(profile) == "commissioned-automatic-v1"
    assert profile["automatic"] == AUTO


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        None,
        {},
        {"engage_mm": 0.5},
        dict(AUTO, retry=True),
        dict(AUTO, release_mm=0),
        dict(AUTO, engage_mm=1),
        dict(AUTO, release_mm=51),
        dict(AUTO, release_mm=True),
    ],
)
def test_reject_automatic_without_complete_budget(plan, value):
    data = json.loads(plan.read_text())
    data["automatic"] = value
    plan.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read(plan)


def test_automatic_requires_enough_purge_for_two_observations(plan):
    profile = automatic_profile(plan)
    profile["service"]["purge_mm"] = 0.99
    with pytest.raises(ValueError, match="purge"):
        printing.check_colours(profile, MACHINE, BOX, "slot2")


class Pair(Rig):
    def __init__(self):
        super().__init__()
        self.position = [10, 15, 1, 10]
        self.synced = 0

    def do_move(self, value, *, speed, accel, sync):
        if sync:
            super().do_move(value, speed=speed, accel=accel, sync=sync)
            return
        assert speed == 1 and accel == 20
        self.moves.append(value)

    def sync_print_time(self):
        self.synced += 1

    def get_position(self):
        return self.position

    def manual_move(self, target, speed):
        assert target[:3] == self.position[:3] and speed == 1
        self.position = target


def test_cut_release_limit_stops_both_motors():
    rig = Pair()
    samples = iter([FULL, (True, True, 1), (True, True, 2)])
    with pytest.raises(ValueError, match="release"):
        colours.exchange(rig, rig, rig, samples.__next__, LIMITS, 0.25, False, AUTO)
    assert rig.moves == [-0.25, -0.5] and rig.synced == 2 and rig.disabled
    assert rig.position[3] == 9.5


def test_no_extruder_motion_after_inlet_release():
    rig = Pair()
    samples = iter([FULL, MID, CLEAR, CLEAR])
    colours.exchange(rig, rig, rig, samples.__next__, LIMITS, 0.25, False, AUTO)
    assert rig.moves == [-0.25, -0.5, -0.75] and rig.synced == 1 and rig.disabled
    assert rig.position[3] == 9.75


def test_automatic_reserves_engagement_travel():
    rig = Pair()
    samples = iter([EMPTY] + [(True, False, i) for i in range(1, 7)])
    with pytest.raises(ValueError, match="total"):
        colours.exchange(rig, rig, rig, samples.__next__, LIMITS, 0.25, True, AUTO)
    assert rig.moves[-1] == 1.5 and rig.disabled


@pytest.mark.parametrize(
    "pulses,reason",
    [
        ([0, 0, 0], "No motion"),
        ([0, 1, 2, 2, 3], "after drive release"),
        ([0, 1, 2, 2, 2, 1], "reset"),
        ([0, 1, 2, 2, 2, 2], "stalled"),
        ([0, 1, 2, 2, 2, 5, 5], "independent"),
        ([0, 1, 2, 2, 2, 3, 4], None),
    ],
)
def test_purge_needs_independent_pull_after_drive_disables(pulses, reason):
    rig = Pair()
    change = colours.Colours.__new__(colours.Colours)
    change.tool = change.reactor = rig
    change.lookup = lambda _: rig
    change.profile = {"lanes": {"slot0": LIMITS}}
    change.path = ServicePath(geometry())
    change.automatic = AUTO
    change.dest = "slot0"
    counts = iter(pulses)

    def observe():
        if rig.position[3] > 10.5:
            assert rig.disabled
        return True, True, next(counts)

    change.check = observe
    if reason:
        with pytest.raises(ValueError, match=reason):
            change.pull((10, 15), 1)
    else:
        change.pull((10, 15), 1)
        assert rig.position[3] == 11.5
    assert rig.synced == 2 and rig.disabled


@pytest.fixture
def scan(monkeypatch):
    import sys

    from unofficial.printer import job

    monkeypatch.setitem(sys.modules, "extras.plus4_job_check", job)

    def run(commands):
        mapping = {"T0": "slot2", "T1": "slot0"}
        tools, _ = colours.automatic_job(commands.splitlines(True), mapping, False, 205)
        return [mapping[t] for t in tools]

    return run


def test_automatic_scan_includes_all_required_spools(scan):
    assert scan(
        "; example\nPRINT_START BED_TEMP=50 EXTRUDER_TEMP=205\nT0\nT1\nT0\nEND_PRINT\n"
    ) == ["slot2", "slot0"]


@pytest.mark.parametrize(
    "body",
    [
        "",
        "G1 E1 F90\nT1\n",
        "T0\nT2\n",
        "T0\nM600\n",
        "T0\nPRINT_START BED=50 HOTEND=205\n",
        "T0\nPRINT_END\nT1\n",
        "T0\nCUT_FILAMENT\n",
        "T0\nT1 X1\n",
    ],
)
def test_automatic_scan_rejects_wrong_job_before_feed(scan, body):
    with pytest.raises(ValueError):
        scan("PRINT_START BED=50 HOTEND=205\n" + body + "PRINT_END\n")


@pytest.mark.parametrize(
    "job",
    [
        "T0\nPRINT_END\n",
        "PRINT_START BED=50 HOTEND=206\nT0\nPRINT_END\n",
        "PRINT_START BED=50 HOTEND=205\nT0\n",
    ],
)
def test_automatic_scan_requires_single_matching_lifecycle(scan, job):
    with pytest.raises(ValueError):
        scan(job)


def test_automatic_title_preserves_clear_and_page_boundaries():
    from unofficial.handover.accessories import AutomaticTitle
    from unofficial.screen.protocol import END

    frames = []

    def send(frame):
        frames.append(frame)
        return len(frame)

    session = SimpleNamespace(page=17)
    display = AutomaticTitle(session, SimpleNamespace(write=send))
    status = {
        "plus4_handover": {"colour": {"automatic": True, "phase": "loading"}},
        "plus4_tools": {"pending_tool": "T1"},
    }
    display.update(status)
    original = b't5.txt="Load T1"' + END
    erase = b't5.txt=""' + END
    assert display.write(original) == len(original)
    assert frames[-1] == b't5.txt="Auto Loading - T1"' + END
    display.write(erase)
    assert frames[-1] == erase
    session.page = 3
    display.write(original)
    assert frames[-1] == original
    session.page = 17
    status["plus4_tools"]["pending_tool"] = 'T1" + unexpected'
    display.update(status)
    display.write(original)
    assert frames[-1] == b't5.txt="Auto Loading"' + END
    display.update({})
    display.write(original)
    assert frames[-1] == original
    display.update(status)
    display.port.write = lambda _: 0
    with pytest.raises(OSError, match="Short"):
        display.write(original)


@pytest.fixture
def reserve(plan):
    lane_files(plan.parent, "slot1")
    lane_files(plan.parent, "slot3")
    data = json.loads(plan.read_text())
    data["automatic"] = {**AUTO, "spares": {"T0": "slot1", "T1": "slot3"}, "motion_distance": 8}
    plan.write_text(json.dumps(data))
    return plan


def test_extra_drives_and_print_motion_guard(reserve, tmp_path):
    profile = read(reserve)
    assert set(profile["lanes"]) == {"slot0", "slot1", "slot2", "slot3"}
    assert len({lane["trace_sha256"] for lane in profile["lanes"].values()}) == 4
    settings = {
        "stage": "commission",
        "part_fan": "stock",
        "x_offset": 0,
        "y_offset": 0,
        "z_offset": 1,
        "calibration": {
            "extruder": {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20},
            "heater_bed": {"pid_kp": 30, "pid_ki": 2, "pid_kd": 40},
        },
    }
    config = candidate.print_config(
        tmp_path, settings, BOX, HOST, slot="slot2", colours=profile
    ).read_text()
    assert "motion_distance: 8" in config and "observe_motion:" not in config
    assert config.count("[plus4_handover plus4_lane") == 4
    assert "[plus4_tools]\nt0: slot2\nt1: slot0\n[plus4_handover]" in config


@pytest.mark.parametrize(
    "bad",
    [
        {"spares": True},
        {"spares": {}},
        {"spares": {"T1": "slot0"}},
        {"spares": {"T1": "slot2"}},
        {"spares": {"T1": "slot1", "T0": "slot1"}},
        {"spares": {"T3": "slot1"}},
        {"spares": {"T0": "slot4"}},
        {"spares": {"T0": "../other"}},
        {"motion_distance": True},
        {"motion_distance": 0},
        {"motion_distance": float("nan")},
        {"motion_distance": 31},
        {"retry": True},
    ],
)
def test_refuse_unqualified_recovery_options(reserve, bad):
    data = json.loads(reserve.read_text())
    data["automatic"].update(bad)
    reserve.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read(reserve)


def test_spare_requires_matching_load_evidence(reserve):
    reserve.with_name("slot3.jsonl").write_bytes(reserve.with_name("slot0.jsonl").read_bytes())
    with pytest.raises(ValueError, match="digest"):
        read(reserve)


def test_route_is_sticky_until_end_of_job(reserve):
    profile = read(reserve)
    mapping = profile["tools"].copy()
    initial = {s: (True, 4) for s in profile["lanes"]}
    assert colours.route("T1", profile, mapping, initial, initial) == "slot0"
    current = dict(initial, slot0=(False, 5))
    mapping["T1"] = colours.route("T1", profile, mapping, initial, current)
    assert mapping["T1"] == "slot3"
    current["slot0"] = (True, 6)
    assert colours.route("T1", profile, mapping, initial, current) == "slot3"
    current["slot3"] = (False, 5)
    with pytest.raises(ValueError, match="without an available spare"):
        colours.route("T1", profile, mapping, initial, current)


@pytest.mark.parametrize(
    "primary,spare",
    [
        ((True, 6), (True, 4)),
        ((False, 3), (True, 4)),
        ((False, 7), (True, 4)),
        ((False, 5), (False, 5)),
        ((False, 5), (True, 6)),
        ((False, 5), (True, 3)),
    ],
)
def test_no_substitution_on_ambiguous_identity(reserve, primary, spare):
    profile = read(reserve)
    initial = {s: (True, 4) for s in profile["lanes"]}
    with pytest.raises(ValueError):
        colours.route(
            "T1", profile, profile["tools"], initial, dict(initial, slot0=primary, slot3=spare)
        )


def test_missing_spool_without_designated_spare_stops(plan):
    profile = automatic_profile(plan)
    initial = {"slot2": (True, 1), "slot0": (False, 3)}
    with pytest.raises(ValueError, match="without an available spare"):
        colours.route("T1", profile, profile["tools"], initial, initial)


@pytest.mark.parametrize(
    "bad",
    [
        {"online": False},
        {"present": [True] * 3},
        {"lane_changes": [True] * 4},
        {"present": [1] * 4},
        {"lane_changes": [0, -1, 0, 0]},
    ],
)
def test_bad_inventory_is_never_a_reason_to_swap(bad):
    with pytest.raises(ValueError):
        colours.inventory({"online": True, "present": [True] * 4, "lane_changes": [0] * 4, **bad})


@pytest.fixture
def recovery(monkeypatch):
    clock = Rig()
    commands = []
    change = colours.Colours.__new__(colours.Colours)
    change.reactor = clock
    change.phase = "purging"
    change.completed = 2
    change.abort = True
    change.latch(ValueError("Missing pull evidence"))
    change.tools = SimpleNamespace(pending=None)
    change.profile = {"lanes": {"slot0": {}, "slot1": {}}}
    change.sd = SimpleNamespace(current_file=None)
    change.printer = SimpleNamespace(idle=True)
    change.gcode = SimpleNamespace(run_script_from_command=commands.append)
    evidence = SimpleNamespace(
        commands=commands,
        motors={"plus4_handover plus4_lane0": False, "plus4_handover plus4_lane1": False},
        occupied=False,
        paths=[],
        edges=0,
        closed=False,
    )

    def observe(now, *, require_filament):
        assert not require_filament
        return {}, evidence.paths, [2], [((), evidence.edges)]

    change.guard = SimpleNamespace(
        _observe=observe, pause=SimpleNamespace(pause_command_sent=False)
    )
    objects = {
        "stepper_enable": SimpleNamespace(get_status=lambda _: {"steppers": evidence.motors}),
        colours.SWITCH: SimpleNamespace(
            get_status=lambda _: {"filament_detected": evidence.occupied}
        ),
    }
    change.lookup = objects.__getitem__
    monkeypatch.setattr(printing, "idle", lambda p: p.idle)
    client = SimpleNamespace(is_closed=lambda: evidence.closed)
    return change, evidence, client


def test_reset_fault_only_disarms_after_stable_clearance(recovery):
    change, evidence, client = recovery
    assert change.status()["fault_phase"] == "purging" and change.status()["fault_id"]
    change.reset_fault(client)
    assert change.reactor.now >= 2
    assert evidence.commands == ["PLUS_FOUR_BOX_DISARM"]
    assert change.phase == "idle" and not change.abort and change.completed == 0
    assert change.reason is change.fault_id is change.fault_phase is change.file is None


@pytest.mark.parametrize(
    "problem",
    [
        "hot",
        "missing_drive",
        "enabled_drive",
        "pending",
        "selected",
        "pause",
        "stall",
        "edge",
        "inlet",
        "path",
        "disconnect",
    ],
)
def test_reset_failure_keeps_original_fault(recovery, problem):
    change, evidence, client = recovery
    original = change.status()

    def interrupt(now):
        change.reactor.now = now
        if problem == "hot":
            change.printer.idle = False
        elif problem == "missing_drive":
            evidence.motors.clear()
        elif problem == "enabled_drive":
            evidence.motors["plus4_handover plus4_lane1"] = True
        elif problem == "pending":
            change.tools.pending = "T1"
        elif problem == "selected":
            change.sd.current_file = object()
        elif problem == "pause":
            change.guard.pause.pause_command_sent = True
        elif problem == "stall":
            change.reactor.now += 1
        elif problem == "edge":
            evidence.edges += 1
        elif problem == "inlet":
            evidence.occupied = True
        elif problem == "path":
            evidence.paths = [0]
        elif problem == "disconnect":
            evidence.closed = True

    change.reactor.pause = interrupt
    with pytest.raises(ValueError):
        change.reset_fault(client)
    assert not evidence.commands and change.status() == original


def test_delayed_reset_cannot_acknowledge_a_different_fault(recovery):
    from contextlib import nullcontext

    change, evidence, _ = recovery
    previous = change.fault_id
    change.phase = "loading"
    change.latch(ValueError("New error"))
    mutex = nullcontext()
    mutex.test = lambda: False
    change.gcode.get_mutex = lambda: mutex
    change.devices = SimpleNamespace(instance="current")
    change.last = -1
    values = {"action": "reset-colour", "instance": "current", "ticket": previous, "sample": 0}
    request = SimpleNamespace(get_str=values.get, get_float=values.get, error=ValueError)
    with pytest.raises(ValueError, match="current colour fault"):
        change.handle(request)
    assert not evidence.commands and change.fault_id != previous and change.reason == "New error"


def test_automatic_runout_provisioning_is_explicit(reserve):
    profile = read(reserve)
    assert "runout" not in profile["automatic"]
    data = json.loads(reserve.read_text())
    data["automatic"]["runout"] = {
        "travel_z": 4,
        "area": [8, 8, 25, 25],
        "path_max_mm": 1,
        "tail_min_mm": 0.5,
        "tail_max_mm": 1.5,
    }
    reserve.write_text(json.dumps(data))
    assert read(reserve)["automatic"] == data["automatic"]
    for missing in ("spares", "motion_distance"):
        altered = json.loads(reserve.read_text())
        del altered["automatic"][missing]
        reserve.write_text(json.dumps(altered))
        with pytest.raises(ValueError, match="runout"):
            read(reserve)
        reserve.write_text(json.dumps(data))


@pytest.mark.parametrize(
    "field,value", [("path_max_mm", 0.25), ("tail_max_mm", 3), ("tail_min_mm", 1.4)]
)
def test_runout_budget_must_fit_primary_calibration(reserve, field, value):
    profile = read(reserve)
    profile["automatic"]["runout"] = {
        "travel_z": 4,
        "area": [8, 8, 25, 25],
        "path_max_mm": 1,
        "tail_min_mm": 0.5,
        "tail_max_mm": 1.5,
        field: value,
    }
    profile["lanes"]["slot2"]["step_mm"] = 0.5
    with pytest.raises(ValueError, match="incompatible"):
        printing.check_colours(profile, MACHINE, BOX, "slot2")


@pytest.fixture
def queue(reserve):
    data = json.loads(reserve.read_text())
    data["automatic"]["spares"] = {"T0": ["slot3", "slot1"]}
    data["automatic"]["transit"] = {"area": [8, 8, 25, 25], "travel_z": 4}
    reserve.write_text(json.dumps(data))
    return reserve


def test_two_backups_preserve_operator_order_over_repeated_losses(queue):
    profile = read(queue)
    assert printing.lane_order(profile, "T0") == ["slot2", "slot3", "slot1"]
    assert printing.lane_order(profile, "T1") == ["slot0"]
    mapping = profile["tools"].copy()
    initial = {lane: (True, 2) for lane in profile["lanes"]}
    current = initial.copy()
    for lost, expected in (("slot2", "slot3"), ("slot3", "slot1")):
        current[lost] = (False, 3)
        mapping["T0"] = colours.route("T0", profile, mapping, initial, current)
        assert mapping["T0"] == expected
        current[lost] = (True, 4)
        assert colours.route("T0", profile, mapping, initial, current) == expected
    current["slot1"] = (False, 3)
    with pytest.raises(ValueError, match="without an available spare"):
        colours.route("T0", profile, mapping, initial, current)


def test_skip_empty_spare_but_never_a_swapped_spool(queue):
    profile = read(queue)
    initial = {"slot2": (False, 0), "slot3": (False, 0), "slot1": (True, 2)}
    assert colours.route("T0", profile, profile["tools"], initial, initial) == "slot1"
    for changed in ((True, 1), (False, 2)):
        with pytest.raises(ValueError, match="changed"):
            colours.route("T0", profile, profile["tools"], initial, dict(initial, slot3=changed))


@pytest.mark.parametrize(
    "spares",
    [
        {"T0": []},
        {"T0": ["slot3", "slot3"]},
        {"T0": ["slot3", "slot0"]},
        {"T0": ["slot3", "slot1"], "T1": "slot1"},
        {"T0": [None]},
        {"T0": [["slot1"]]},
        {"T0": ["slot3", "slot1", "slot2"]},
    ],
)
def test_invalid_spare_list_refused_before_reading_lanes(queue, spares):
    data = json.loads(queue.read_text())
    data["automatic"]["spares"] = spares
    queue.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read(queue)


def test_second_spare_requires_independent_evidence(queue):
    queue.with_name("slot1.jsonl").write_bytes(queue.with_name("slot3.jsonl").read_bytes())
    with pytest.raises(ValueError, match="digest"):
        read(queue)


def test_runout_budgets_apply_to_first_spare_when_it_can_run_out(queue):
    profile = read(queue)
    profile["automatic"]["runout"] = {
        "area": [8, 8, 25, 25],
        "travel_z": 4,
        "path_max_mm": 0.25,
        "tail_min_mm": 0.5,
        "tail_max_mm": 1.5,
    }
    profile["lanes"]["slot3"]["step_mm"] = 0.5
    with pytest.raises(ValueError, match="incompatible"):
        printing.check_colours(profile, MACHINE, BOX, "slot2")


@pytest.mark.parametrize(
    "transit",
    [
        False,
        {},
        {"area": [8, 8, 25, 25]},
        {"area": [8, 8, 25, 25], "travel_z": 1.5},
        {"area": [8, 8, 25, 25], "travel_z": float("nan")},
        {"area": [11, 8, 25, 25], "travel_z": 4},
        {"area": [8, 8, 25, 25], "travel_z": 4, "unchecked": True},
    ],
)
def test_invalid_transit_prevents_provisioning(queue, transit):
    data = json.loads(queue.read_text())
    data["automatic"]["transit"] = transit
    queue.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read(queue)


def test_directional_purge_settings_survive_provisioning(reserve):
    plan = json.loads(reserve.read_text())
    table = {"T0": {"T1": 1.25}, "T1": {"T0": 4}}
    plan["automatic"]["purge_by_tool_mm"] = table
    reserve.write_text(json.dumps(plan))
    assert read(reserve)["automatic"]["purge_by_tool_mm"] == table


@pytest.mark.parametrize(
    "table",
    [
        None,
        False,
        {},
        {"T0": {}},
        {"T0": [2]},
        {"T0": {"T0": 2}},
        {"T2": {"T1": 2}},
        {"T1": {"T2": 2}},
        {"T0": {"T1": True}},
        {"T0": {"T1": float("nan")}},
        {"T0": {"T1": 100.1}},
        {"T0": {"T1": 0.99}},
    ],
)
def test_invalid_directional_purge_rejected(reserve, table):
    profile = read(reserve)
    profile["automatic"]["purge_by_tool_mm"] = table
    with pytest.raises(ValueError, match="purge"):
        printing.check_colours(profile, MACHINE, BOX, "slot2")


def test_purge_minimum_includes_the_destination_spare(reserve):
    profile = read(reserve)
    profile["automatic"].update(engage_mm=1, purge_by_tool_mm={"T0": {"T1": 1.25}})
    profile["lanes"]["slot3"].update(gap_mm=1, total_max_mm=4)
    for limits in profile["lanes"].values():
        limits["total_max_mm"] = 4
    with pytest.raises(ValueError, match="purge"):
        printing.check_colours(profile, MACHINE, BOX, "slot2")
    profile["automatic"]["purge_by_tool_mm"] = {"T1": {"T0": 1.25}}
    printing.check_colours(profile, MACHINE, BOX, "slot2")


@pytest.mark.parametrize(
    "source,dest,expected",
    [
        ("slot2", "slot0", 1.25),
        ("slot1", "slot3", 1.25),
        ("slot0", "slot2", 4),
        ("slot3", "slot1", 4),
        ("slot2", "slot1", 2.5),
        ("slot2", "slot2", 2.5),
    ],
)
def test_purge_stroke_uses_logical_colour_direction_including_spares(
    reserve, source, dest, expected
):
    c = colours.Colours.__new__(colours.Colours)
    c.profile = read(reserve)
    c.automatic = c.profile["automatic"]
    c.automatic["purge_by_tool_mm"] = {"T0": {"T1": 1.25}, "T1": {"T0": 4}}
    c.origin, c.dest = source, dest
    c.path = ServicePath(c.profile["service"])
    rig = Pair()
    rig.position = [10, 10, 1, 0]
    c.reactor = rig
    c.lookup = lambda name: rig

    def move(target, speed):
        if target[3] > rig.position[3]:
            assert target[:3] == [10, 15, 1] and speed == 1
        rig.position = target

    c.tool = SimpleNamespace(
        get_position=rig.get_position, manual_move=move, wait_moves=rig.wait_moves
    )
    c.check = lambda: (True, True, int(rig.position[3] * 4))
    c.stroke("purge")
    assert rig.position == [10, 10, 1, 0.5 + expected]
    assert rig.disabled and rig.synced == 2


def test_panel_shows_only_validated_pending_runout_lane():
    from unofficial.handover.accessories import AutomaticTitle
    from unofficial.screen.protocol import END

    frames = []

    def send(frame):
        frames.append(frame)
        return len(frame)

    display = AutomaticTitle(SimpleNamespace(page=17), SimpleNamespace(write=send))
    for lane, expected in (("slot3", "Auto Runout pause - slot3"), ('slot2"', "Auto Runout pause")):
        display.update(
            {
                "plus4_handover": {
                    "colour": {"phase": "runout_wait", "automatic": True, "pending_spare": lane}
                }
            }
        )
        display.write(b't5.txt="Runout"' + END)
        assert frames[-1] == ('t5.txt="' + expected + '"').encode("ascii") + END


def test_decimal_purge_increments_do_not_trigger_a_false_stall():
    rig = Pair()
    c = colours.Colours.__new__(colours.Colours)
    c.tool = c.reactor = rig
    c.lookup = lambda name: rig
    c.profile = {"lanes": {"slot0": dict(LIMITS, gap_mm=0.3)}}
    c.path = ServicePath(geometry())
    c.automatic = AUTO
    c.dest = "slot0"
    pulses = iter([0, 1, 2, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12])
    c.check = lambda: (True, True, next(pulses))
    c.pull((10, 15), 3.0)
    assert rig.position[3] == pytest.approx(13.5)
    assert rig.disabled


def test_decimal_lane_steps_hit_limits_without_extra_motion():
    rig = Pair()
    limits = dict(LIMITS, step_mm=0.3, gap_mm=0.3, path_max_mm=1.2, total_max_mm=1.8)
    samples = iter(
        [
            EMPTY,
            (False, False, 1),
            (False, False, 2),
            (False, False, 3),
            (True, False, 4),
            (True, True, 5),
        ]
    )
    colours.exchange(rig, rig, rig, samples.__next__, limits, 0.3, True, dict(AUTO, engage_mm=0.3))
    assert rig.moves == [0.3, 0.6, 0.9, 1.2, 1.5]
    assert rig.disabled


def test_decimal_engage_stops_exactly_at_measured_travel():
    rig = Pair()
    pulses = iter((True, True, i) for i in range(11))
    colours.engage(rig, rig, rig, pulses.__next__, dict(LIMITS, step_mm=0.3, gap_mm=0.3), 3)
    assert len(rig.moves) == 10 and rig.moves[-1] == 3.0
    assert rig.disabled


def test_decimal_encoder_limit_never_allows_an_extra_step():
    rig = Pair()
    pulses = iter([FULL, (True, True, 1), (True, True, 2), (True, True, 2)])
    with pytest.raises(ValueError, match="Engagement stalled"):
        colours.engage(rig, rig, rig, pulses.__next__, dict(LIMITS, step_mm=0.3, gap_mm=0.3), 3)
    assert rig.moves == [0.3, 0.6, 0.9] and rig.disabled


@pytest.mark.parametrize("name", ["end_unload", "prepare", "standalone"])
def test_automatic_service_requires_explicit_measured_route(reserve, name):
    doc = json.loads(reserve.read_text())
    assert name not in read(reserve)["automatic"]
    for invalid in (
        True,
        {},
        {"area": [8, 8, 20, 20], "travel_z": 1},
        {"area": [11, 11, 20, 20], "travel_z": 6},
    ):
        doc["automatic"][name] = invalid
        reserve.write_text(json.dumps(doc))
        with pytest.raises(ValueError):
            read(reserve)
    plan = {"area": [8, 8, 20, 20], "travel_z": 6}
    doc["automatic"][name] = plan
    reserve.write_text(json.dumps(doc))
    assert read(reserve)["automatic"][name] == plan


@pytest.mark.parametrize("end", ["PRINT_END", "END_PRINT"])
def test_end_unload_pins_actual_last_selection_and_utf8_byte_position(scan, end):
    body = "; café\r\nPRINT_START BED=50 HOTEND=205\r\nT0\nT1\n"
    line = end + "  ; finish\r\n"
    job = body + line + "; footer\n"
    tools, pin = colours.automatic_job(
        job.splitlines(True), {"T0": "slot0", "T1": "slot2"}, False, 205
    )
    assert tools == ["T0", "T1"]
    assert pin == (len(body.encode()), len((body + line).encode()), end, "T1")
    with pytest.raises(ValueError):
        colours.automatic_job(
            (body + "PRINT_END X=0\n" + line).splitlines(True),
            {"T0": "slot0", "T1": "slot2"},
            False,
            205,
        )


def test_terminal_unload_only_owns_planned_inlet_release():
    helper = SimpleNamespace(runout_gcode=object(), sensor_enabled=True, filament_present=True)
    handler = helper.runout_gcode
    with pytest.raises(ValueError, match="stalled"), colours.expected_withdrawal(helper):
        assert helper.sensor_enabled and helper.runout_gcode is None
        raise ValueError("stalled")
    assert helper.runout_gcode is handler
    helper.filament_present = False
    with pytest.raises(ValueError), colours.expected_withdrawal(helper):
        pytest.fail("No inlet evidence")
    assert helper.runout_gcode is handler


def test_start_on_nonzero_tool_before_motion(scan):
    assert scan(
        "PRINT_START BED=50 HOTEND=205\nSET_PRINT_STATS_INFO TOTAL_LAYER=3\nM83\nT1\nT0\nPRINT_END\n"
    ) == ["slot0", "slot2"]
    with pytest.raises(ValueError):
        scan("PRINT_START BED=50 HOTEND=205\nG1 X50 E2 F60\nT1\nPRINT_END\n")


def materials():
    return {
        "T0": {
            "filament_id": "PLA01",
            "hotend": 205,
            "min_temp": 190,
            "max_temp": 220,
            "purge_mm": 1.25,
        },
        "T1": {
            "filament_id": "PLA02",
            "hotend": 215,
            "min_temp": 200,
            "max_temp": 230,
            "purge_mm": 2.75,
        },
    }


def test_commissioned_materials_keep_spare_identity_and_purge_priority(reserve):
    doc = json.loads(reserve.read_text())
    doc["automatic"].update(materials=materials(), purge_by_tool_mm={"T0": {"T1": 3.5}})
    reserve.write_text(json.dumps(doc))
    c = colours.Colours.__new__(colours.Colours)
    c.profile = read(reserve)
    c.automatic = c.profile["automatic"]
    assert c.automatic["materials"] == materials()
    c.origin, c.dest = "slot1", "slot3"
    assert c.purge_length(2.5) == 3.5
    assert c.temperature(c.origin) == 205 and c.temperature(c.dest) == 215
    c.origin, c.dest = "slot0", "slot3"
    assert c.purge_length(2.5) == 2.75
    c.origin, c.dest = "slot0", "slot2"
    assert c.purge_length(2.5) == 1.25


@pytest.mark.parametrize(
    "bad",
    [
        {"min_temp": 201},
        {"max_temp": 219},
        {"min_temp": False},
        {"hotend": 215.1},
        {"hotend": 301},
        {"hotend": 170},
        {"purge_mm": 0.9},
        {"purge_mm": True},
        {"purge_mm": 101},
        {"filament_id": ""},
        {"filament_id": "PL A1"},
        {"extra": 0},
    ],
)
def test_material_table_refuses_unqualified_transitions(reserve, bad):
    p = read(reserve)
    p["automatic"]["materials"] = materials()
    p["automatic"]["materials"]["T1"].update(bad)
    with pytest.raises(ValueError, match="material"):
        printing.check_colours(p, MACHINE, BOX, "slot2")


def test_material_table_requires_all_tools_primary_match_and_spare_gap(reserve):
    p = read(reserve)
    m = materials()
    for table in (
        None,
        {},
        {"T0": m["T0"]},
        dict(m, T2=m["T1"]),
        dict(m, T0=dict(m["T0"], hotend=204)),
    ):
        p["automatic"]["materials"] = table
        with pytest.raises(ValueError, match="material"):
            printing.check_colours(p, MACHINE, BOX, "slot2")
    p["automatic"].update(materials=m, engage_mm=1)
    for lane in p["lanes"].values():
        lane["total_max_mm"] = 4
    p["lanes"]["slot1"]["gap_mm"] = 1
    with pytest.raises(ValueError, match="material"):
        printing.check_colours(p, MACHINE, BOX, "slot2")


@pytest.mark.parametrize(
    "body,valid",
    [
        ("T1\nM109 S215\nT0\nM104S205", True),
        ("T1\nSET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=55", True),
        ("T1\nM104 S205", False),
        ("T1\nM109S210", False),
        ("T1\nT0\nSET_HEATER_TEMPERATURE HEATER=extruder TARGET=215", False),
        ("T1\nTURN_OFF_HEATERS", False),
        ("T0", False),
    ],
)
def test_material_scan_binds_temperatures_before_feed(scan, body, valid):
    def run():
        lines = ("PRINT_START BED=55 HOTEND=215\n" + body + "\nPRINT_END\n").splitlines(True)
        return colours.automatic_job(lines, {"T0": "slot2", "T1": "slot0"}, False, 205, materials())

    if valid:
        assert run()[0][0] == "T1"
    else:
        with pytest.raises(ValueError):
            run()


@pytest.mark.parametrize("source,dest", [("slot2", "slot0"), ("slot3", "slot1")])
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "interrupted",
        "target",
        "overshoot",
        "cold",
        "timeout",
        "stale",
        "movement",
        "guard",
        "gap",
    ],
)
def test_material_wait_holds_station_and_guard_through_ramp(reserve, source, dest, fault):
    c = colours.Colours.__new__(colours.Colours)
    c.profile = read(reserve)
    c.automatic = c.profile["automatic"]
    c.automatic["materials"] = materials()
    c.origin, c.dest = source, dest
    initial = c.temperature(source)
    target = c.temperature(dest)
    clock = [0.0]
    h = {"target": initial, "temperature": initial, "can_extrude": True}
    c.lookup = lambda name: SimpleNamespace(get_status=lambda t: h)
    c.tool = SimpleNamespace(get_status=lambda t: {"homed_axes": "xyz"})
    c.tools = SimpleNamespace(get_status=lambda t: {"change_stage": "confirm"})
    events = []

    def set_heat(script):
        assert events == ["armed"] and script == "M104 S" + str(target)
        h["target"] = target
        events.append("target")

    c.gcode = SimpleNamespace(run_script_from_command=set_heat)
    c.guard = SimpleNamespace(last=0, epoch=object())
    c.arm = lambda: events.append("armed")
    c.stroke = lambda stage: events.append((stage, clock[0]))

    def pause(end):
        assert events == ["armed", "target"]
        clock[0] = end + (2 if fault == "stale" else 0)
        if fault != "gap":
            c.guard.last = clock[0]
        if fault == "guard":
            c.guard.epoch = object()
        if fault == "target":
            h["target"] = initial
        elif fault == "overshoot":
            h["temperature"] = 230
        elif fault == "cold":
            h["can_extrude"] = False
        elif fault == "interrupted":
            raise ValueError("interrupted")
        elif clock[0] >= 1 and fault != "timeout":
            h["temperature"] = target
        assert clock[0] < 250

    c.reactor = SimpleNamespace(monotonic=lambda: clock[0], pause=pause)
    c.phase = "stabilizing"

    def check_station():
        c.check_temperature(clock[0])
        return True, True, 7 + int(fault == "movement" and clock[0] > 0)

    c.check_station = check_station
    if fault:
        with pytest.raises(ValueError):
            c.purge()
        assert events == ["armed", "target"]
    else:
        c.purge()
        assert events[:2] == ["armed", "target"]
        assert len(events) == 3 and events[2][0] == "purge" and events[2][1] >= 3
        assert c.phase == "returning"


@pytest.mark.parametrize("enabled", [True, False, 0, 1, None, "true", {}])
def test_auto_reload_boot_policy_requires_boolean_and_spares(reserve, enabled):
    data = json.loads(reserve.read_text())
    data["automatic"]["auto_reload"] = enabled
    reserve.write_text(json.dumps(data))
    if type(enabled) is bool:
        assert read(reserve)["automatic"]["auto_reload"] is enabled
        del data["automatic"]["spares"]
        reserve.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read(reserve)


@pytest.mark.parametrize(
    "reason",
    [
        "fault",
        "printing",
        "runout_wait",
        "pending",
        "selected",
        "preparing",
        "pause",
        "warm",
        "occupied",
        "inlet",
        "armed",
        "guard",
        "unstable",
        "invalid",
        "no_spares",
        "stale",
        "instance",
        "locked",
    ],
)
def test_reload_setting_refused_without_cold_clear_idle_and_fresh_sample(recovery, reason):
    from contextlib import nullcontext

    change, evidence, _ = recovery
    change.automatic = {"spares": {"T0": "slot1"}} if reason != "no_spares" else AUTO
    change.phase = reason if reason in ("fault", "printing", "runout_wait") else "idle"
    change.devices = SimpleNamespace(
        instance="live", preparation={"phase": "running" if reason == "preparing" else "idle"}
    )
    change.tools.pending = "T1" if reason == "pending" else None
    change.sd.current_file = object() if reason == "selected" else None
    change.guard.pause.pause_command_sent = reason == "pause"
    change.printer.idle = reason != "warm"
    evidence.paths = [1] if reason == "occupied" else []
    evidence.occupied = reason == "inlet"
    change.guard.slot = "slot1" if reason == "armed" else None
    change.guard.reason = "changed" if reason == "guard" else None
    change.preference = SimpleNamespace(write=evidence.commands.append)
    previous = change.lookup
    box = SimpleNamespace(changed=0 if reason == "unstable" else -3)
    change.lookup = lambda name: box if name == colours.BOX else previous(name)
    mutex = nullcontext()
    mutex.test = lambda: reason == "locked"
    change.gcode.get_mutex = lambda: mutex
    change.last = -10
    now = change.reactor.monotonic()
    values = {
        "action": "auto-reload",
        "instance": "other" if reason == "instance" else "live",
        "sample": now - 2 if reason == "stale" else now,
        "enable": "2" if reason == "invalid" else "0",
    }
    req = SimpleNamespace(get_str=values.get, get_float=values.get, error=ValueError)
    with pytest.raises(ValueError):
        change.handle(req)
    assert change.reload_override is None and not evidence.commands


def test_only_measured_standalone_lanes_can_eject(reserve):
    p = read(reserve)
    auto = p["automatic"]
    step = p["lanes"]["slot2"]["step_mm"]
    auto["eject_mm"] = {"slot2": step}
    with pytest.raises(ValueError, match="eject"):
        printing.check_colours(p, MACHINE, BOX, "slot2")
    auto["standalone"] = {"area": [8, 8, 20, 20], "travel_z": 6}
    printing.check_colours(p, MACHINE, BOX, "slot2")
    for bad in (
        None,
        {},
        True,
        {"slot16": step},
        {"slot2": True},
        {"slot2": step / 2},
        {"slot2": 1000},
        {"slot2": float("nan")},
    ):
        auto["eject_mm"] = bad
        with pytest.raises(ValueError, match="eject"):
            printing.check_colours(p, MACHINE, BOX, "slot2")


def test_insert_needs_measured_lane_and_room_for_three_passes(reserve):
    p = read(reserve)
    auto = p["automatic"]
    auto["insert_mm"] = {"slot2": 0.75}
    with pytest.raises(ValueError, match="insert"):
        printing.check_colours(p, MACHINE, BOX, "slot2")
    p["lanes"]["slot2"]["total_max_mm"] = 5.75
    printing.check_colours(p, MACHINE, BOX, "slot2")
    for value in (
        None,
        {},
        True,
        {"slot1": 0.25},
        {"slot2": True},
        {"slot2": 0.2},
        {"slot2": 0.76},
        {"slot2": float("nan")},
    ):
        auto["insert_mm"] = value
        with pytest.raises(ValueError, match="insert"):
            printing.check_colours(p, MACHINE, BOX, "slot2")


def test_power_loss_requires_automatic_transit(plan):
    profile = automatic_profile(plan)
    doc = {"power_loss": True, "box": BOX, "machine": MACHINE, "colours": profile, "slot": "slot2"}
    with pytest.raises(ValueError, match="measured travel"):
        printing.accessories(doc)
    profile["automatic"]["transit"] = {"area": [8, 8, 25, 25], "travel_z": 9}
    assert printing.accessories(doc)["power_loss"] is True
    profile["automatic"]["transit"]["travel_z"] = 1
    with pytest.raises(ValueError, match="travel bounds"):
        printing.accessories(doc)
