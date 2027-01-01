"""Stock 2.1.3 dashboard controls against a fake commissioned Klipper."""

from types import SimpleNamespace

import pytest

from unofficial.handover import manual


class Bench:
    command_error = ValueError

    def __init__(self):
        self.now = 42
        self.locked = False
        self.scripts = []
        self.device = SimpleNamespace(
            instance="session", slot=None, loader=None, colours=None, preparation={"phase": "idle"}
        )
        self.sd = SimpleNamespace(
            is_active=lambda: self.active, current_file=None, must_pause_work=False
        )
        self.active = False
        self.state = {
            "toolhead": {
                "homed_axes": "xyz",
                "position": [10, 20, 3, 0],
                "axis_minimum": [-1, -2, -2, 0],
                "axis_maximum": [305, 305, 285, 0],
                "print_time": 17.0,
            },
            "gcode_move": {"gcode_position": [10, 20, 3, 0], "position": [10, 20, 3, 0]},
            "print_stats": {"state": "standby", "filename": ""},
            "gcode_macro M600": {"pending": False},
            "plus4_job": {"checked": True, "ok": True},
            "idle_timeout": {"state": "Ready"},
            "configfile": {"settings": {}},
            "heaters": {"available_heaters": ["extruder", "heater_bed", "heater_generic chamber"]},
        }
        for name, limit in (("heater_bed", 125), ("extruder", 370), ("heater_generic chamber", 75)):
            self.state["configfile"]["settings"][name] = {
                "control": "pid",
                "max_temp": limit,
                "min_extrude_temp": 175,
            }
            self.state[name] = {"temperature": 23, "target": 0, "can_extrude": False}
        self.cmd = SimpleNamespace(get_mutex=lambda: self, run_script_from_command=self.run)
        self.pause = SimpleNamespace(is_paused=False, pause_command_sent=False)
        self.objects = {
            "plus4_handover": self.device,
            "gcode": self.cmd,
            "virtual_sdcard": self.sd,
            "pause_resume": self.pause,
        }
        self.handler = manual.Manual(self).handle

    def run(self, script):
        assert self.locked
        self.scripts.append(script)

    def test(self):
        return self.locked

    def lock(self):
        self.locked = True

    def unlock(self, *args):
        self.locked = False

    def get_reactor(self):
        return SimpleNamespace(monotonic=lambda: self.now)

    def get_state_message(self):
        return ("ok", "ready")

    def lookup_object(self, name, default=None):
        if name in self.state:
            return SimpleNamespace(
                last=getattr(self, "panel_last", -10),
                get_status=lambda t: self.state[name],
                check_busy=lambda t: (17, 18, True),
            )
        return self.objects.get(name, default)

    def invoke(self, script, **changes):
        params = {
            "instance": "session",
            "sample": self.now,
            "command": script,
            "filename": self.state["print_stats"]["filename"],
            "state": self.state["print_stats"]["state"],
            "print_time": 17.0,
        }
        params.update(changes)
        results = []
        req = SimpleNamespace(
            get_dict=params.__getitem__,
            get_str=params.__getitem__,
            get_float=params.__getitem__,
            error=ValueError,
            send=results.append,
            get_client_connection=lambda: SimpleNamespace(
                is_closed=lambda: getattr(self, "closed", False)
            ),
        )
        self.handler(req)
        assert results == [{"accepted": True}]
        self.now += 0.1


@pytest.mark.parametrize(
    "script",
    [
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=370",
        "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=125",
        "SET_HEATER_TEMPERATURE HEATER=chamber TARGET=66",
        "SET_HEATER_TEMPERATURE HEATER=bad TARGET=30",
        "M104 SNaN",
        "M104 S2e2",
        "M220 S0",
        "M221 S-10",
        "M106 S256",
        "M106 P1 S150",
        "SET_PIN PIN=beeper VALUE=1",
        "SET_PIN PIN=caselight VALUE=2",
        "SET_FAN_SPEED FAN=auxiliary_cooling_fan SPEED=1.1",
        "G28\nM104 S150",
        "G28 X Y Z E",
        "G91\nG1 X10 F7800",
        "G91\nG1 X1 Z2 F60\nG90",
        "G90\nG1 Y4 F0",
        "G91\nG1 X101 F120\nG90",
        "M83\nG1 E120 F150",
        "M83\nG1 E10 F300\nM82",
        "G1 X23",
        "G90\nG1 Y5 F700 ; G28",
        "G28\u0000",
    ],
)
def test_no_arbitrary_scripts_or_unsafe_arguments(script):
    with pytest.raises(ValueError):
        manual.decode(script)


@pytest.mark.parametrize(
    "script,expected",
    [
        ("M106 S179", "M106 P0 S179"),
        ("M107", "M106 P0 S0"),
        ("SET_FAN_SPEED FAN=cooling_fan SPEED=0.70", "M106 P0 S178"),
        ("SET_FAN_SPEED FAN=auxiliary_cooling_fan SPEED=0.5", "M106 P2 S128"),
        ("SET_FAN_SPEED FAN=chamber_circulation_fan SPEED=1", "M106 P3 S255"),
        ("SET_HEATER_TEMPERATURE HEATER=chamber TARGET=42", "M141 S42"),
        ("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=205", "M104 S205"),
        ("SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=60", "M140 S60"),
        ("SET_PIN PIN=caselight VALUE=1", "SET_PIN PIN=caselight VALUE=1"),
        ("G28 X", "G28 X"),
        ("G28", "G28"),
        ("TURN_OFF_HEATERS", "TURN_OFF_HEATERS"),
    ],
)
def test_only_reconstructed_commands_run(script, expected):
    bench = Bench()
    bench.invoke(script)
    assert bench.scripts == [expected] and not bench.locked


@pytest.mark.parametrize(
    "field,value",
    [
        ("instance", "old"),
        ("sample", 40),
        ("sample", 44),
        ("print_time", 15),
        ("filename", "previous"),
        ("state", "complete"),
    ],
)
def test_stale_motion_is_rejected(field, value):
    bench = Bench()
    with pytest.raises(ValueError):
        bench.invoke("G91\nG1 X1 F7800\nG90", **{field: value})
    assert not bench.scripts and not bench.locked


def test_motion_preserves_state_even_on_native_refusal():
    bench = Bench()

    def fail(script):
        bench.run(script)
        if "G1 X" in script:
            raise ValueError("motion refused")

    bench.cmd.run_script_from_command = fail
    with pytest.raises(ValueError, match="motion refused"):
        bench.invoke("G91\nG1 X1 F7800\nG90")
    assert bench.scripts[0].startswith("SAVE_GCODE_STATE")
    assert bench.scripts[-1].startswith("RESTORE_GCODE_STATE")
    assert not bench.locked


@pytest.mark.parametrize(
    "case",
    [
        "unhomed",
        "below",
        "outside",
        "offset",
        "busy",
        "selected",
        "pending",
        "fault",
        "cold",
        "box",
        "watermark",
        "lowmax",
        "chamber",
    ],
)
def test_motion_and_heat_interlocks(case):
    bench = Bench()
    command = "G91\nG1 Z-1 F600\nG90"
    if case == "unhomed":
        bench.state["toolhead"]["homed_axes"] = "xy"
    if case == "below":
        command = "G91\nG1 Z-5 F600\nG90"
    if case == "outside":
        command = "G90\nG1 X306 F7800"
    if case == "offset":
        command = "G90\nG1 X300 F7800"
        bench.state["gcode_move"]["gcode_position"][0] = 0
    if case == "busy":
        bench.locked = True
    if case == "selected":
        bench.sd.current_file = object()
    if case == "pending":
        bench.pause.pause_command_sent = True
    if case == "fault":
        bench.device.preparation["phase"] = "fault"
    if case in ("cold", "box"):
        command = "M83\nG1 E10 F300"
        if case == "box":
            bench.device.slot = "slot0"
            bench.state["extruder"].update(can_extrude=True, target=210, temperature=210)
    if case in ("watermark", "lowmax"):
        command = "M104 S200"
        cfg = bench.state["configfile"]["settings"]["extruder"]
        if case == "watermark":
            cfg["control"] = "watermark"
        else:
            cfg["max_temp"] = 190
    if case == "chamber":
        command = "M141 S50"
        bench.state["toolhead"]["position"][2] = 270
    with pytest.raises(ValueError):
        bench.invoke(command)
    assert not bench.scripts and bench.locked == (case == "busy")


def test_active_tuning_requires_checked_running_job_and_never_allows_jogging():
    bench = Bench()
    bench.state["print_stats"].update(state="printing", filename="tmpjob.gcode")
    bench.active = True
    bench.sd.current_file = SimpleNamespace(name="/jobs/tmpjob.gcode")
    for command in ("M220 S95", "M221 S98", "M106 S179"):
        bench.invoke(command)
    assert bench.scripts == ["M220 S95", "M221 S98", "M106 P0 S179"]
    for command in ("G28", "G90\nG1 X20 F7800", "M104 S0", "TURN_OFF_HEATERS", "M83\nG1 E-10 F300"):
        with pytest.raises(ValueError):
            bench.invoke(command)
    bench.state["plus4_job"]["ok"] = False
    with pytest.raises(ValueError):
        bench.invoke("M221 S99")
    assert len(bench.scripts) == 3


@pytest.mark.parametrize(
    "change", ["wait", "stale", "replaced", "disconnected", "ordinary", "warmup"]
)
def test_tuning_revalidates_after_buffered_sd_command(change):
    bench = Bench()
    bench.state["print_stats"].update(state="printing", filename="tmpjob.gcode")
    bench.sd.current_file = SimpleNamespace(name="/jobs/tmpjob.gcode")
    bench.active = True
    bench.locked = True
    bench.sd.is_cmd_from_sd = lambda: change != "ordinary"
    bench.device.thermal_wait = 40 if change == "warmup" else None

    def acquire():
        if change == "stale":
            bench.now += 2.1
        if change == "replaced":
            bench.state["print_stats"]["filename"] = "other.gcode"
        if change == "disconnected":
            bench.closed = True

    bench.lock = acquire
    if change == "wait":
        bench.invoke("M220 S98")
        assert bench.scripts == ["M220 S98"] and not bench.locked
    else:
        with pytest.raises(ValueError):
            bench.invoke("M220 S98")
        assert bench.locked == (change in ("ordinary", "warmup")) and not bench.scripts


@pytest.mark.parametrize(
    "script", ["G90\nG1 X100 F0.001", "G91\nG1 Z1 F0.01\nG90", "M83\nG1 E20 F0.1"]
)
def test_no_unbounded_manual_move(script):
    bench = Bench()
    bench.state["extruder"].update(can_extrude=True, target=200, temperature=200)
    with pytest.raises(ValueError):
        bench.invoke(script)
    assert not bench.scripts


@pytest.fixture
def objects():
    bench = Bench()
    bench.state["print_stats"].update(state="printing", filename="pair.gcode")
    bench.sd.current_file = SimpleNamespace(name="/jobs/pair.gcode")
    bench.active = True
    bench.device.thermal_wait = None
    bench.state["exclude_object"] = {
        "current_object": "CUBE_0",
        "objects": [{"name": "CUBE_0"}, {"name": "LID.STL_1"}],
        "excluded_objects": [],
    }
    bench.objects["tuning_tower"] = SimpleNamespace(is_active=lambda: False)
    return bench


def test_exclude_named_object_during_verified_print(objects):
    objects.invoke("EXCLUDE_OBJECT NAME=LID.STL_1")
    assert objects.scripts == ["EXCLUDE_OBJECT NAME=LID.STL_1"]


@pytest.mark.parametrize(
    "case",
    ["missing", "duplicate", "last", "already", "pause", "job", "slot", "tower", "heat", "ended"],
)
def test_reject_ambiguous_or_unsafe_object_exclusion(objects, case):
    status = objects.state["exclude_object"]
    if case == "missing":
        status["objects"].pop()
    if case == "duplicate":
        status["objects"].append({"name": "LID.STL_1"})
    if case == "last":
        status["excluded_objects"] = ["CUBE_0"]
    if case == "already":
        status["excluded_objects"] = ["LID.STL_1"]
    if case == "pause":
        objects.pause.pause_command_sent = True
    if case == "job":
        objects.state["plus4_job"]["ok"] = False
    if case == "slot":
        objects.device.slot = "slot0"
    if case == "tower":
        objects.objects["tuning_tower"].is_active = lambda: True
    if case == "heat":
        objects.device.thermal_wait = 1
    if case == "ended":
        objects.active = False
        objects.sd.current_file = None
        objects.state["print_stats"]["state"] = "complete"
    with pytest.raises(ValueError):
        objects.invoke("EXCLUDE_OBJECT NAME=LID.STL_1")
    assert not objects.scripts


@pytest.mark.parametrize(
    "tail",
    [
        "CURRENT=1",
        "RESET=1",
        "NAME=X RESET=1",
        "NAME=a;b",
        "NAME=X\nG28",
        "NAME=foo#",
        "NAME=" + "A" * 129,
    ],
)
def test_no_raw_exclusion_commands(tail):
    with pytest.raises(ValueError):
        manual.decode("EXCLUDE_OBJECT " + tail)


@pytest.mark.parametrize("amount", ["10", "-10"])
def test_studio_relative_extrusion_is_rebuilt_with_explicit_e_mode(amount):
    gesture = "G91\nG1 E" + amount + " F300\nG90"
    bench = Bench()
    with pytest.raises(ValueError, match="hot external-spool"):
        bench.invoke(gesture)
    assert not bench.scripts
    bench.now += 0.1
    bench.state["extruder"].update(can_extrude=True, target=210, temperature=210)
    bench.device.slot = "slot0"
    with pytest.raises(ValueError, match="hot external-spool"):
        bench.invoke(gesture)
    assert not bench.scripts
    bench.now += 0.1
    bench.device.slot = None
    bench.invoke(gesture)
    assert bench.scripts == [
        "SAVE_GCODE_STATE NAME=plus4_manual",
        "M220 S100\nM221 S100\nM83\nG1 E" + amount + " F300",
        "RESTORE_GCODE_STATE NAME=plus4_manual",
    ]


@pytest.mark.parametrize(
    "line",
    ["E1 F300\nG28", "E1 F300.1", "E101 F300", "E0 F300", "E1 X10 F300", "E-2 F300\nM104 S220"],
)
def test_refuse_other_studio_extrusion_scripts(line):
    with pytest.raises(ValueError):
        manual.decode("G91\nG1 " + line + "\nG90")


@pytest.mark.parametrize(
    ("widget", "value", "script"),
    [
        (0, 215, "M104 S215"),
        (0, 0, "M104 S0"),
        (1, 0, "M140 S0"),
        (2, 0, "M141 S0"),
        (1, 55, "M140 S55"),
        (2, 45, "M141 S45"),
        (10, 0, "G28"),
        (11, 0, "M84"),
        (14, 10, "G1 Y10 F6000"),
        (15, 1, "G1 Y-1 F6000"),
        (16, 1, "G1 X-1 F6000"),
        (17, 100, "G1 X100 F6000"),
        (18, 1, "G1 Z-1 F600"),
        (19, 50, "G1 Z50 F600"),
        (20, 10, "G1 E-10 F300"),
        (21, 1, "G1 E1 F300"),
        (22, 25, "M106 P0 S63"),
        (23, 50, "M106 P2 S127"),
        (24, 100, "M106 P3 S255"),
    ],
)
def test_panel_controls_reuse_manual_dispatch(widget, value, script):
    bench = Bench()
    bench.device.state = "connected"
    bench.device.panel = "2.1.3"
    bench.device.thermal_wait = None
    bench.state["plus4_panel"] = {"profile": "2.1.3", "instance": "b" * 32, "job": 0}
    if widget in (20, 21):
        bench.state["extruder"].update(can_extrude=True, temperature=210, target=210)
    for name in ("fan", "fan_generic auxiliary_cooling_fan", "fan_generic chamber_circulation_fan"):
        bench.state[name] = {"speed": 0}
    bench.handler = manual.Manual(bench).panel
    bench.invoke(None, panel="b" * 32, gesture={"widget": widget, "value": value, "target": 0})
    assert script in "\n".join(bench.scripts)


@pytest.mark.parametrize(
    ("widget", "value"),
    [
        (0, 370),
        (0, -1),
        (1, 121),
        (2, 44),
        (2, 66),
        (2, 1),
        (6, 1),
        (10, 1),
        (11, 1),
        (15, 500),
        (18, 2),
        (20, 0),
        (21, True),
        (22, 101),
        (23, 1.5),
        (24, -1),
        ("0", 200),
    ],
)
def test_panel_controls_reject_other_commands(widget, value):
    with pytest.raises(ValueError):
        manual.panel_operation(widget, value)


@pytest.mark.parametrize(
    "change",
    [
        "disconnected",
        "swap",
        "active",
        "changed-fan",
        "missing-fan",
        "newer-off",
        "new-target",
        "queued",
        "wrong-clock",
        "m600",
        "cold",
        "axis",
        "passive",
        "wait",
        "no-pid",
        "stale",
        "collision",
        "tool",
    ],
)
def test_panel_control_lost_conditions_refuse_without_side_effects(change):
    bench = Bench()
    bench.device.state = "connected"
    bench.device.panel = "2.1.3"
    bench.device.thermal_wait = None
    bench.state["plus4_panel"] = {"profile": "2.1.3", "instance": "b" * 32, "job": 0}
    bench.handler = manual.Manual(bench).panel
    widget, value = 0, 200
    if change == "disconnected":
        bench.device.state = "fault"
    if change == "swap":
        bench.state["plus4_panel"]["instance"] = "c" * 32
    if change == "active":
        bench.active = True
    if change in ("changed-fan", "missing-fan"):
        widget, value = 22, 100
        if change == "changed-fan":
            bench.state["fan"] = {"speed": 0.5}
    if change == "newer-off":
        bench.panel_last = 42
    if change == "new-target":
        bench.state["extruder"]["target"] = 180
    if change == "queued":
        bench.locked = True
    if change == "wrong-clock":
        bench.state["toolhead"]["print_time"] += 1
    if change == "m600":
        bench.state["gcode_macro M600"]["pending"] = True
    if change == "cold":
        widget, value = 21, 10
    if change == "axis":
        widget, value = 16, 50
    if change == "passive":
        widget, value = 2, 55
        del bench.state["heater_generic chamber"]
    if change == "wait":
        bench.device.thermal_wait = "extruder"
    if change == "no-pid":
        bench.state["configfile"]["settings"]["extruder"]["control"] = "watermark"
    if change == "collision":
        widget, value = 2, 55
        bench.state["toolhead"]["position"][2] = 270
    if change == "tool":
        bench.device.colours = SimpleNamespace(phase="cutting")
    with pytest.raises(ValueError):
        bench.invoke(
            None,
            panel="b" * 32,
            gesture={"widget": widget, "value": value, "target": 0},
            sample=39 if change == "stale" else 42,
        )
    assert not bench.scripts


@pytest.mark.parametrize(
    "change", ["slot", "colours", "guard", "hot", "target", "wait", "moving", "paused", "loading"]
)
def test_motor_release_requires_idle_cold_external_spool(change):
    bench = Bench()
    bench.device.thermal_wait = None
    if change == "slot":
        bench.device.slot = "slot1"
    if change == "colours":
        bench.device.colours = SimpleNamespace(phase="idle")
    if change == "guard":
        bench.state["plus4_box_guard"] = {"latched": False}
    if change == "hot":
        bench.state["heater_bed"]["temperature"] = 49
    if change == "target":
        bench.state["extruder"]["target"] = 200
    if change == "wait":
        bench.device.thermal_wait = "bed"
    if change == "moving":
        bench.state["idle_timeout"]["state"] = "Printing"
    if change == "paused":
        bench.pause.is_paused = True
    if change == "loading":
        bench.device.loader = SimpleNamespace(phase="idle")
    with pytest.raises(ValueError):
        bench.invoke("M84")
    assert not bench.scripts


def test_dashboard_motor_release():
    bench = Bench()
    bench.device.thermal_wait = None
    bench.invoke("M84")
    assert bench.scripts == ["M84"]
    for command in ("M84 X", "M84 S0", "M18", "M84\nG28"):
        with pytest.raises(ValueError):
            bench.invoke(command)
