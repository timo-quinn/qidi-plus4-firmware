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
