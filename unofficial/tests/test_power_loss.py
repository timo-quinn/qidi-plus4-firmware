"""Reboot and continuation checks with synthetic jobs and no device access."""

import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from unofficial.handover import power_loss as plr
from unofficial.handover import printctl, printing, run_log

PROFILE = "a" * 64
INSTANCE = "b" * 32
NAME = "tmpabcde123.gcode"
FIRST = (
    b"PRINT_START BED=53 HOTEND=215\nG90\nM82\n"
    b"SET_PRINT_STATS_INFO TOTAL_LAYER=4\nM106 S33\nM106 S120\nM107 P2\n"
    b"G1 X25 Y32 Z3 E17 F900\nM400\nSET_PRINT_STATS_INFO CURRENT_LAYER=2\n"
)
TAIL = b"G1 X40 Y36 E17.3 F550\nM73 P100\nPRINT_END\n"
JOB = FIRST + TAIL


def snapshot():
    return {
        "offset": len(FIRST),
        "xyz": [25, 32, 3],
        "e": 17,
        "absolute": True,
        "extrude": True,
        "feed": 900,
        "speed": 85,
        "flow": 101,
        "hotend": 215,
        "bed": 53,
        "chamber": 0,
        "fans": [120, 0, 60],
        "total": 4,
        "layer": 2,
        "mesh": "d" * 64,
        "accel": 2000,
        "progress": None,
    }


@pytest.fixture
def recovery(tmp_path):
    root = tmp_path / "protected"
    root.mkdir(mode=0o700)
    data = tmp_path / NAME
    data.write_bytes(JOB)
    store = plr.Store(root, PROFILE)
    with data.open("rb") as handle:
        store.archive(handle.fileno(), len(JOB))
    store.commit(INSTANCE, NAME, snapshot())
    last = run_log.Run(INSTANCE, NAME, "interrupted", 100, 0, 0, 0, len(JOB))
    return store, last


def test_resume_binds_tail_and_restores_effective_state(recovery, tmp_path):
    store, last = recovery
    summary = store.inspect(last)
    assert summary["layer"] == 2 and summary["xyz"] == [25, 32, 3]
    assert summary["sha256"] == hashlib.sha256(JOB).hexdigest()
    out = tmp_path / "resume.gcode"
    record = store.build(last, summary["checkpoint"], out)
    assert record["offset"] == len(FIRST)
    generated = out.read_bytes()
    assert generated.startswith(b"PRINT_START BED=53 HOTEND=215 CHAMBER=0\n")
    assert generated.endswith(TAIL)
    assert generated.count(b"M106 ") == 3 and b"M106 P0 S120\n" in generated
    assert b"S33\n" not in generated
    assert b"G1 X25 Y32 Z3 E17" not in generated
    for cmd in (b"G92 E17\n", b"M220 S85\n", b"M221 S101\n", b"M82\n", b"G1 F900\n"):
        assert cmd in generated
    store.consume(summary["checkpoint"])
    with pytest.raises((OSError, ValueError)):
        store.build(last, summary["checkpoint"], tmp_path / "again")


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-source",
        "instance",
        "outcome",
        "file",
        "profile",
        "digest",
        "offset",
        "size",
        "corrupt",
        "hotend",
        "stale",
        "truncated",
        "bad-mode",
    ],
)
def test_no_continuation_from_unverified_selection(recovery, tmp_path, fault):
    store, last = recovery
    if fault == "wrong-source":
        last = last._replace(source="tmpabcd5678.gcode")
    if fault == "instance":
        last = last._replace(instance="e" * 32)
    if fault == "outcome":
        last = last._replace(outcome="completed")
    if fault == "size":
        last = last._replace(size=len(JOB) + 1)
    if fault == "file":
        store.source.write_bytes(JOB.replace(b"X40", b"X41"))
    if fault == "truncated":
        store.source.write_bytes(JOB[:-1])
    if fault == "profile":
        store = plr.Store(store.root, "a" * 63 + "b")
    if fault == "corrupt":
        store.path.write_bytes(b"{}")
    if fault in ("offset", "hotend", "bad-mode"):
        data = json.loads(store.path.read_bytes())
        data.update(
            {"offset": {"offset": 7}, "hotend": {"hotend": 500}, "bad-mode": {"absolute": 1}}[fault]
        )
        data.pop("checksum")
        data["checksum"] = hashlib.sha256(plr.encode(data)).hexdigest()
        store.path.write_text(json.dumps(data))
    out = tmp_path / "rejected"
    with pytest.raises((OSError, ValueError)):
        key = store.inspect(last)["checkpoint"]
        if fault == "digest":
            key = "f" * 64
        if fault == "stale":
            store.commit(INSTANCE, NAME, dict(snapshot(), flow=95))
        store.build(last, key, out)
    assert not out.exists()


def test_power_loss_commission_rejects_unqualified_box():
    assert printing.accessories({"box": "none"}) == {}
    assert printing.accessories({"box": "none", "power_loss": True}) == {"power_loss": True}
    for options in ({"power_loss": 1}, {"power_loss": True, "slot": "slot0"}):
        with pytest.raises(ValueError):
            printing.accessories(options)


def test_motion_deadline_and_closed_worker(recovery, tmp_path):
    store, _ = recovery
    store.path.unlink()
    worker = plr.Writer(store)
    try:
        with (tmp_path / NAME).open("rb") as src:
            event = worker.start(INSTANCE, NAME, src, len(JOB))
            event.due(21.0, snapshot())
            event.tick(20.99)
            assert not store.path.exists() and not event.durable
            assert src.tell() == 0
        event.tick(21.0)
        assert event.saved.wait(4)
        assert json.loads(store.path.read_bytes())["offset"] == len(FIRST)
        event.due(24, dict(snapshot(), offset=2))
        worker.finish()
        event.tick(30)
    finally:
        worker.close()
    assert not store.path.exists() and not store.source.exists()


@pytest.mark.parametrize(
    "change",
    ["z", "xy", "axes", "mesh", "tilt", "origin", "endstop", "path", "excluded", "slot", "ok"],
)
def test_resume_requires_live_clearance_and_matching_setup(change):
    state = {
        "toolhead": {"homed_axes": "xyz", "position": [10, 10, 12, 0]},
        "gcode_move": {
            "position": [10, 10, 12, 0],
            "gcode_position": [10, 10, 12, 0],
            "homing_origin": [0] * 4,
        },
        "bed_mesh": {"mesh_matrix": [[0, 0], [0, 0]]},
        "z_tilt": {"applied": True},
        "filament_switch_sensor filament": {"enabled": True, "filament_detected": True},
        "plus4_box box1": {"online": True, "path_occupied": False},
        "exclude_object": {"excluded_objects": []},
    }
    point = dict(snapshot(), mesh=plr.geometry(state))
    device = SimpleNamespace(slot=None, uart_only=False)
    if change == "z":
        state["gcode_move"]["gcode_position"][2] = 3.2
        state["gcode_move"]["position"][2] = 3.2
        state["toolhead"]["position"][2] = 3.2
    if change == "xy":
        state["gcode_move"]["gcode_position"][0] = 2
    if change == "axes":
        state["toolhead"]["homed_axes"] = "xy"
    if change == "mesh":
        state["bed_mesh"]["mesh_matrix"][1][0] = 0.25
    if change == "tilt":
        state["z_tilt"]["applied"] = False
    if change == "origin":
        state["gcode_move"]["homing_origin"][2] = 0.05
    if change == "endstop":
        state["filament_switch_sensor filament"]["filament_detected"] = False
    if change == "path":
        state["plus4_box box1"]["path_occupied"] = True
    if change == "excluded":
        state["exclude_object"]["excluded_objects"] = ["PART"]
    if change == "slot":
        device.slot = "slot0"
    if change == "ok":
        plr.ready(state, point, device)
    else:
        with pytest.raises(ValueError):
            plr.ready(state, point, device)


def test_bit_change_to_valid_coordinate_fails_checksum(recovery):
    store, last = recovery
    data = json.loads(store.path.read_bytes())
    data["xyz"][2] += 1
    store.path.write_bytes(plr.encode(data))
    with pytest.raises(ValueError, match="Damaged"):
        store.inspect(last)


def test_valid_but_different_layer_fails_boundary_check(recovery, tmp_path):
    store, last = recovery
    store.commit(INSTANCE, NAME, dict(snapshot(), layer=3))
    with pytest.raises(ValueError, match="progress boundary"):
        store.build(last, store.inspect(last)["checkpoint"], tmp_path / "wrong")


def test_installed_isolated_cli_imports_its_own_modules():
    subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            """
import runpy, sys
recover=runpy.run_path(sys.argv[1])['recovery']
recover.__globals__['request']=lambda *args,**kwargs: {'state':'empty'}
assert recover(None,'power-loss-status')=={'state':'empty'}
""",
            printctl.__file__,
        ],
        check=True,
    )


@pytest.mark.parametrize("case", ["accept", "timeout", "stall", "old", "change", "disconnect"])
def test_panel_release_consumes_one_fresh_touch(case):
    approval = plr.PanelApproval()
    clock = [10.0]
    req = SimpleNamespace(
        error=ValueError, get_float=lambda key: clock[0] if case != "old" else 9.9
    )
    permits = set()

    def pause(deadline):
        clock[0] = deadline + (2 if case == "stall" else 0)
        if case == "timeout":
            return
        approval.confirm(req, clock[0])
        with pytest.raises(ValueError):
            approval.confirm(req, clock[0])

    def verify(now):
        status = approval.get_status(now)
        assert set(status) == {"offer", "permit"} and status["permit"]
        permits.add(status["permit"])
        if now > 10 and case in ("change", "disconnect"):
            raise ValueError("Operator or evidence lost")

    reactor = SimpleNamespace(monotonic=lambda: clock[0], pause=pause)
    if case == "accept":
        assert approval.wait(req, reactor, verify) == 10.1
    else:
        with pytest.raises(ValueError):
            approval.wait(req, reactor, verify)
    assert len(permits) == 1 and not approval.get_status(clock[0])["permit"]
    assert approval.touched is None
    with pytest.raises(ValueError):
        approval.confirm(req, clock[0])


@pytest.mark.parametrize("failure", ["check", "dispatch", "old", "ok", "panel", "timeout"])
def test_operator_is_single_use_after_admission(recovery, tmp_path, monkeypatch, failure):
    store, last = recovery
    row = store.inspect(last)
    info = {"instance": "c" * 32, "profile": PROFILE, "last": list(last), "record": row}
    folder = tmp_path / "printer_data/gcodes"
    folder.mkdir(parents=True)
    actions = []

    def send(work, method, **params):
        if method == "objects/query":
            return {"eventtime": 10.5, "status": {"toolhead": {"print_time": 42}}}
        assert method == "plus4/power_loss"
        action = params["action"]
        actions.append(action)
        if action == "inspect":
            return info
        assert params["instance"] == info["instance"]
        assert params["sample"] == (19.5 if action == "resume" and failure == "panel" else 10.5)
        assert params["checkpoint"] == row["checkpoint"]
        assert (folder / params["filename"]).read_bytes().endswith(TAIL)
        if action == "permit":
            assert store.path.exists()
            if failure == "timeout":
                raise RuntimeError("Touch timed out")
            return {"accepted": "permit", "sample": 19.5}
        if action == "check":
            assert failure not in ("panel", "timeout")
            assert store.path.exists()
            if failure == "check":
                raise RuntimeError("cold gate refused")
        elif action == "resume":
            assert not store.path.exists()
            if failure == "dispatch":
                raise RuntimeError("lost connection")
        return {"accepted": action}

    def stage(work, out):
        (folder / NAME).write_bytes(out.read_bytes())
        return NAME

    monkeypatch.setattr(printctl, "request", send)
    monkeypatch.setattr(printctl, "stage", stage)

    def submit():
        return printctl.recovery(
            tmp_path,
            "power-loss-permit" if failure in ("panel", "timeout") else "power-loss-resume",
            "old" if failure == "old" else row["checkpoint"],
            store.root,
        )

    if failure in ("ok", "panel"):
        assert submit() == {"accepted": "resume"}
    else:
        with pytest.raises((RuntimeError, ValueError)):
            submit()
    if failure in {"old", "check", "timeout"}:
        assert store.path.exists() and not list(folder.iterdir())
        assert "resume" not in actions
    else:
        with pytest.raises(OSError):
            submit()
        assert actions.count("resume") == 1


def test_relative_percent_marker_keeps_utf8_crlf_byte_offset(recovery, tmp_path):
    store, last = recovery
    prefix = "PRINT_START BED=53 HOTEND=215\r\n; café\r\nG91\r\nM83\r\nG1 Z3 F500\r\nM73 P5 R61\r\n".encode()
    src = tmp_path / "source"
    src.write_bytes(prefix + TAIL)
    size = src.stat().st_size
    with src.open("rb") as handle:
        store.archive(handle.fileno(), size)
    store.commit(
        INSTANCE,
        NAME,
        dict(
            snapshot(),
            offset=len(prefix),
            progress=5,
            layer=None,
            total=None,
            absolute=False,
            extrude=False,
        ),
    )
    last = last._replace(size=size)
    out = tmp_path / "new"
    store.build(last, store.inspect(last)["checkpoint"], out)
    assert out.read_bytes().endswith(b"G91\nM83\nM73 P5 R61\n" + TAIL)


@pytest.mark.parametrize(
    "change", ["ok", "duplicate", "unbalanced", "unknown", "excluded", "malformed", "nested"]
)
def test_preserve_studio_objects_without_replaying_exclusion(recovery, tmp_path, change):
    store, last = recovery
    shape = b"EXCLUDE_OBJECT_DEFINE NAME=Part CENTER=20,20 POLYGON=[[18,18],[20,23],[22,18]]\n"
    begin = b"EXCLUDE_OBJECT_START NAME=Part\n"
    block = shape + begin + b"EXCLUDE_OBJECT_END NAME=Part\n" + begin
    if change == "duplicate":
        block += shape
    if change == "unbalanced":
        block += b"EXCLUDE_OBJECT_END NAME=Other\n"
    if change == "unknown":
        block = begin
    if change == "excluded":
        block += b"EXCLUDE_OBJECT NAME=Part\n"
    if change == "malformed":
        block = block.replace(b"18,18", b"700,18")
    if change == "nested":
        block += begin
    prefix = FIRST.replace(b"G90\n", b"G90\n" + block)
    src = tmp_path / "objects"
    src.write_bytes(prefix + TAIL)
    size = src.stat().st_size
    with src.open("rb") as handle:
        store.archive(handle.fileno(), size)
    store.commit(INSTANCE, NAME, dict(snapshot(), offset=len(prefix)))
    last = last._replace(size=size)
    out = tmp_path / "recovered"

    def generate():
        store.build(last, store.inspect(last)["checkpoint"], out)

    if change != "ok":
        with pytest.raises(ValueError):
            generate()
        assert not out.exists()
    else:
        generate()
        generated = out.read_bytes().upper()
        assert generated.endswith(shape.upper() + begin.upper() + TAIL)
        assert generated.count(b"EXCLUDE_OBJECT_") == 2


def box_point():
    return {
        "tool": "T1",
        "mapping": {"T0": "slot0", "T1": "slot2"},
        "present": [True, False, True, False],
        "auto_reload": True,
    }


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "active",
        "aliased",
        "unknown",
        "missing",
        "type",
        "unmapped",
        "without-tool",
        "missing-future",
        "external",
    ],
)
def test_multicolour_prefix_restores_only_selected_tool(recovery, tmp_path, fault):
    store, last = recovery
    prefix = FIRST.replace(b"G90\n", b"T0\nG90\nT1\nT1\n")
    if fault == "without-tool":
        prefix = FIRST
    data = prefix + b"T0\n" + TAIL
    src = tmp_path / "colours"
    src.write_bytes(data)
    with src.open("rb") as handle:
        store.archive(handle.fileno(), len(data))
    last = last._replace(size=len(data))
    state = box_point()
    if fault == "active":
        state["tool"] = "T0"
    if fault == "missing-future":
        state["present"][0] = False
    if fault == "aliased":
        state["mapping"]["T1"] = "slot0"
    if fault == "unknown":
        state["mapping"]["T1"] = "slot4"
    if fault == "missing":
        state["present"][2] = False
    if fault == "type":
        state["present"][1] = 0
    if fault == "unmapped":
        state["tool"] = "T3"
    point = dict(snapshot(), offset=len(prefix))
    if fault != "external":
        point["box"] = state
    out = tmp_path / "resumed"

    def generate():
        store.commit(INSTANCE, NAME, point)
        store.build(last, store.inspect(last)["checkpoint"], out)

    if fault != "ok":
        with pytest.raises(ValueError):
            generate()
        assert not out.exists()
        return
    generate()
    result = out.read_bytes()
    assert result.startswith(b"PRINT_START BED=53 HOTEND=215 CHAMBER=0\nT1\nG90\n")
    assert result.endswith(b"T0\n" + TAIL)
    assert result.count(b"T1\n") == result.count(b"T0\n") == 1


def test_lane_change_retires_old_motion_and_ignores_late_callback(recovery, tmp_path):
    store, last = recovery
    worker = plr.Writer(store)
    try:
        with (tmp_path / NAME).open("rb") as src:
            job = worker.start(INSTANCE, NAME, src, len(JOB))
        job.due(1, snapshot())
        job.tick(1)
        assert job.saved.wait(3)
        pending = job.callback(dict(snapshot(), offset=len(FIRST) + 1))
        job.due(3, dict(snapshot(), offset=len(FIRST) + 2))
        job.retire()
        assert job.retired.wait(3)
        assert not store.path.exists() and store.source.exists()
        pending(4)
        job.tick(5)
        assert job.latest is None and job.durable is None
        job.callback(dict(snapshot(), speed=92))(6)
        job.tick(6)
        assert job.saved.wait(3)
        assert store.inspect(last)["speed"] == 92
    finally:
        worker.close()


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "inventory",
        "spare",
        "material",
        "policy",
        "entry",
        "lift",
        "area",
        "busy",
        "inlet",
        "path",
        "unstable",
    ],
)
def test_box_release_only_from_qualified_station(fault):
    from unofficial.handover import colours

    c = object.__new__(colours.Colours)
    c.automatic = {"spares": {"T1": "slot2"}, "transit": {"area": [8, 8, 35, 35], "travel_z": 10}}
    c.profile = {"tools": {"T0": "slot0", "T1": "slot1"}, "hotend": 215, "automatic": c.automatic}
    point = dict(snapshot(), box=box_point(), xyz=[25, 32, 3])
    c.path = SimpleNamespace(points={"entry": [10, 10]}, z=1)
    c.phase = "heating" if fault == "busy" else "idle"
    c.abort = False
    c.tool = SimpleNamespace(get_position=lambda: [10, 10, 2 if fault == "entry" else 1, 0])
    values = [True, False, True, fault == "inventory"]
    c.guard = SimpleNamespace(
        reason=None,
        slot=None,
        _observe=lambda *a, **kw: ({}, [0] if fault == "path" else [], [0], [()]),
    )
    c.lookup = {
        colours.BOX: SimpleNamespace(
            changed=9 if fault == "unstable" else 0, get_status=lambda t: {"present": values}
        ),
        colours.SWITCH: SimpleNamespace(
            get_status=lambda t: {"filament_detected": fault == "inlet"}
        ),
    }.__getitem__
    if fault == "material":
        point["hotend"] = 205
    if fault == "spare":
        c.automatic["spares"]["T1"] = "slot3"
    if fault == "policy":
        c.reload_override = False
    if fault == "lift":
        point["xyz"][2] = 5.1
    if fault == "area":
        point["xyz"][0] = 36
    if fault == "ok":
        assert c.recovery_ready(point, 10) == ({}, [], [0], [()])
        assert c.recovery_route(point) == ((10, 10, 1), (10, 10, 10), (25, 32, 10))
    else:
        with pytest.raises(ValueError):
            c.recovery_ready(point, 10)


@pytest.mark.parametrize(
    "fault", ["ok", "stale", "stalled", "runout", "token", "other", "mode", "paused", "unarmed"]
)
def test_guarded_lane_evidence(fault):
    token = (5, (7,))
    g = SimpleNamespace(
        slot=None if fault == "unarmed" else "slot1",
        reason="changed" if fault == "runout" else None,
        pause_requested=fault == "paused",
        epoch=object(),
        last=7 if fault == "stale" else 9.8,
        token=(3, (7,)) if fault == "token" else token,
        motion=SimpleNamespace(stalled=fault == "stalled"),
        _mode=lambda now: "printing" if fault == "mode" else "idle",
        _read=lambda now: ({"slot1": token}, (1, 2, 3, 4)),
    )
    lane = "slot2" if fault == "other" else "slot1"
    if fault == "ok":
        assert plr.armed_lane(g, lane, 10, "idle") == (g.epoch, (1, 2, 3, 4))
    else:
        with pytest.raises(ValueError):
            plr.armed_lane(g, lane, 10, "idle")


def test_retirement_waits_for_commit_already_in_flight(recovery, tmp_path, monkeypatch):
    import threading

    store, _ = recovery
    started, release = threading.Event(), threading.Event()
    commit = store.commit

    def blocked(*args):
        started.set()
        if not release.wait(5):
            raise OSError("Test write expired")
        commit(*args)

    monkeypatch.setattr(store, "commit", blocked)
    worker = plr.Writer(store)
    try:
        with (tmp_path / NAME).open("rb") as src:
            job = worker.start(INSTANCE, NAME, src, len(JOB))
        job.callback(snapshot())(1)
        job.tick(1)
        assert started.wait(3)
        job.retire()
        assert not job.retired.is_set()
        release.set()
        assert job.retired.wait(3)
        assert not job.saved.is_set() and job.durable is None
        assert not store.path.exists() and store.source.exists()
    finally:
        release.set()
        worker.close()


def test_single_lane_binds_the_same_recovery_profile(recovery, tmp_path):
    store, last = recovery
    store.commit(INSTANCE, NAME, dict(snapshot(), lane="slot1"))
    record = store.inspect(last)
    for slot in (None, "slot0", "slot1"):
        assert plr.matches(record, SimpleNamespace(slot=slot, colours=None)) is (slot == "slot1")
    assert not plr.matches(record, SimpleNamespace(slot="slot1", colours=object()))
    with pytest.raises(ValueError):
        plr.validate(dict(snapshot(), lane="slot4"))
    with pytest.raises(ValueError):
        plr.validate(dict(snapshot(), lane="slot1", box=box_point()))
    out = tmp_path / "single"
    store.build(last, record["checkpoint"], out)
    assert out.read_bytes().endswith(TAIL) and b"\nT0\n" not in out.read_bytes()
