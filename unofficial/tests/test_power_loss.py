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


def test_power_loss_commission_is_explicit_and_external_only():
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


@pytest.mark.parametrize("failure", ["check", "dispatch", "old", "ok"])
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
        assert params["instance"] == info["instance"] and params["sample"] == 10.5
        assert params["checkpoint"] == row["checkpoint"]
        assert (folder / params["filename"]).read_bytes().endswith(TAIL)
        if action == "check":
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
            "power-loss-resume",
            "old" if failure == "old" else row["checkpoint"],
            store.root,
        )

    if failure == "ok":
        assert submit() == {"accepted": "resume"}
    else:
        with pytest.raises((RuntimeError, ValueError)):
            submit()
    if failure in {"old", "check"}:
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
