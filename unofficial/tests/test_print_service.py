"""Exercise print service boundaries without serial, systemd or a printer."""

import json
from types import SimpleNamespace

import pytest

from unofficial import printer
from unofficial.handover import candidate, printctl, printing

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

    return SimpleNamespace(call=call, locked=locked, obj=obj, tool=tool)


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
