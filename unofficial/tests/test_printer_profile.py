"""Exercise the X-7 renderer and actual macro templates without hardware."""

import configparser
import json
import re
import sys
from itertools import product

import jinja2
import pytest

from unofficial.printer import OBJECTS, assess, inspect_job, render, verify
from unofficial.printer.__main__ import main

STOCK = {
    "stage": "commission",
    "part_fan": "stock",
    "x_offset": 25.0,
    "y_offset": 1.3,
    "z_offset": 1.7,
}
BEACON = {
    "stage": "commission",
    "probe": "beacon",
    "part_fan": "pb4",
    "beacon_serial": "/dev/serial/by-id/usb-Beacon_Test-if00",
    "x_offset": 14,
    "y_offset": -11,
}
# Synthetic parser fixtures only.
PID = {"pid_kp": 11.25, "pid_ki": 2, "pid_kd": 3.41}
SHAPER = {"shaper_type_x": "mzv", "shaper_freq_x": 40.2}


def config(out, *, operations=False, **settings):
    render(out, **settings)
    verify(out)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(out / "printer.cfg", encoding="utf-8")
    if operations:
        cfg.read(out / "operations.cfg", encoding="utf-8")
    return cfg


@pytest.mark.parametrize("options", [STOCK, BEACON])
def test_inspector_tracks_actual_profile_heater_limits_and_fans(tmp_path, options):
    cfg = config(tmp_path / "commission", **options, operations=True, chamber=True)

    def accepts(line):
        return inspect_job([line + "\n"], {}, chamber=True)["ok"]

    for heater, command in (("heater_bed", "M140"), ("extruder", "M104")):
        maximum = cfg.getfloat(heater, "max_temp")
        assert cfg.getfloat(heater, "min_temp") == 0
        assert accepts(f"{command} S{maximum}")
        assert not accepts(f"{command} S{maximum + 0.1}")
        assert accepts(f"SET_HEATER_TEMPERATURE HEATER={heater} TARGET={maximum}")
        assert not accepts(f"SET_HEATER_TEMPERATURE HEATER={heater} TARGET={maximum + 0.1}")
    minimum = cfg.getfloat("extruder", "min_extrude_temp")
    assert accepts(f"PRINT_START BED=60 HOTEND={minimum}")
    assert not accepts(f"PRINT_START BED=60 HOTEND={minimum - 0.1}")
    for section in cfg.sections():
        if section.startswith("fan_generic "):
            assert accepts(f"SET_FAN_SPEED FAN={section.split()[1]} SPEED=1")


def test_default_diagnostics_is_inputs_only(tmp_path):
    out = tmp_path / "d"
    cfg = config(out)
    assert cfg["mcu"]["serial"] == "/dev/ttyS2"
    assert cfg["mcu U_1"]["serial"] == "/dev/ttyS0"
    assert cfg["printer"]["kinematics"] == "none"
    assert cfg["gcode_button contact_input"]["pin"] == "U_1:PC1"
    assert cfg["gcode_button primary_input"]["pin"] == "!PA10"
    assert cfg["temperature_sensor hotend_probe"]["sensor_type"] == "MAX6675"
    assert cfg["temperature_sensor chamber_guard"]["sensor_pin"] == "U_1:PC2"
    assert not (out / "operations.cfg").exists()
    assert not any(
        s.startswith(("heater", "fan", "output_pin", "stepper", "extruder", "gcode_macro"))
        for s in cfg.sections()
    )
    beacon = config(tmp_path / "beacon", probe="beacon")
    assert "gcode_button contact_input" not in beacon
    assert "gcode_button primary_input" not in beacon


@pytest.mark.parametrize(
    "probe,fan,chamber", list(product((STOCK, BEACON), ("stock", "pb4"), (False, True)))
)
def test_wiring_and_mutually_exclusive_options(tmp_path, probe, fan, chamber):
    cfg = config(tmp_path / "x", **(probe | {"part_fan": fan}), chamber=chamber)
    assert cfg["stepper_x"]["step_pin"] == "U_1:PB4"
    assert cfg["stepper_z1"]["step_pin"] == "U_1:PC10"
    assert cfg["extruder"]["control"] == cfg["heater_bed"]["control"] == "watermark"
    assert cfg["fan"]["pin"] == ("PB4" if fan == "pb4" else "PA8")
    assert ("tachometer_pin" in cfg["fan"]) == ("heater_fan hotend_fan2" in cfg) == (fan == "stock")
    assert ("heater_generic chamber" in cfg) == ("heater_fan chamber_heater_fan" in cfg) == chamber
    assert ("temperature_sensor chamber_probe" in cfg) != chamber
    if chamber:
        assert cfg["heater_generic chamber"].getfloat("max_power") == 0.4
        assert not cfg["verify_heater chamber"]
    assert not cfg["verify_heater heater_bed"] and not cfg["verify_heater extruder"]
    assert "virtual_sdcard" not in cfg and "gcode_macro PRINT_START" not in cfg
    assert not any(section.startswith(("force_move", "include")) for section in cfg)
    assert [s for s in cfg if s.startswith("delayed_gcode")] == (
        ["delayed_gcode _PLUS4_CHAMBER_GUARD"] if chamber else []
    )
    if probe == BEACON:
        assert "probe" not in cfg and "safe_z_home" not in cfg
        assert cfg["beacon"]["home_method"] == "proximity"
        assert cfg["beacon"]["serial"] == BEACON["beacon_serial"]
        assert cfg["beacon"]["home_xy_position"] == "152.5,152.5"
        assert cfg["beacon"]["home_y_before_x"] == "true"
        assert cfg["beacon"]["home_autocalibrate"] == "never"
        assert cfg["screws_tilt_adjust"]["screw2"] == "271.00000,32.00000"
        assert "36.00000,163.50000" in cfg["z_tilt"]["points"]
    else:
        assert cfg["probe"]["pin"] == "!PA10"
        assert cfg["safe_z_home"]["home_xy_position"] == "127.50000,151.20000"
        assert cfg["bed_mesh"]["mesh_min"].startswith("25.")
        assert "beacon" not in cfg


def test_optional_sensors_are_local_and_disabled_until_calibrated(tmp_path):
    cfg = config(tmp_path / "commission", **STOCK, hall_raw=[11220, 15400], adxl345=True)
    assert cfg["adxl345"]["cs_pin"] == "PA4"
    hall = cfg["hall_filament_width_sensor"]
    assert hall["raw_dia1"] == "11220" and hall["raw_dia2"] == "15400"
    assert not hall.getboolean("enable_flow_compensation")
    assert not hall.getboolean("enable")


@pytest.mark.parametrize("probe", [STOCK, BEACON])
def test_local_calibration_changes_only_selected_controls(tmp_path, probe):
    out = tmp_path / "tuned"
    calibration = {
        "heater_generic chamber": PID | {"pid_kp": 44},
        "heater_bed": PID | {"pid_kp": 33},
        "extruder": PID,
        "input_shaper": SHAPER
        | {"shaper_type_y": "ei", "shaper_freq_y": 48.5, "damping_ratio_y": 0.18},
    }
    cfg = config(out, **probe, chamber=True, calibration=calibration)
    base = config(tmp_path / "base", **probe, chamber=True)
    for section, options in calibration.items():
        if section != "input_shaper":
            base[section]["control"] = "pid"
        base[section].update({k: str(v) for k, v in options.items()})
    assert cfg == base
    assert json.loads((out / "profile.json").read_bytes())["settings"]["calibration"] == calibration
    assert "include operations.cfg" not in cfg
    assert cfg["heater_generic chamber"].getfloat("max_power") == 0.4
    assert "[verify_heater chamber]" in (out / "printer.cfg").read_text()
    assert (out / "operations.cfg").read_bytes() == (tmp_path / "base/operations.cfg").read_bytes()
    # Verification replays the recorded measurements, independent of the source JSON.
    metadata = out / "profile.json"
    metadata.write_text(metadata.read_text().replace("11.25", "21.25"))
    with pytest.raises(ValueError, match="differ"):
        verify(out)


@pytest.mark.parametrize("kind", ["zv", "mzv", "zvd", "ei", "2hump_ei", "3hump_ei"])
def test_partial_calibration_preserves_unmeasured_heaters_and_axes(tmp_path, kind):
    values = {"extruder": PID, "input_shaper": SHAPER | {"shaper_type_x": kind}}
    cfg = config(tmp_path / "x", **STOCK, chamber=True, calibration=values)
    assert cfg["extruder"]["control"] == "pid"
    assert cfg["heater_bed"]["control"] == cfg["heater_generic chamber"]["control"] == "watermark"
    assert dict(cfg["input_shaper"]) == {"shaper_type_x": kind, "shaper_freq_x": "40.2"}


@pytest.mark.parametrize(
    "calibration",
    [
        {},
        [],
        False,
        {"heater_generic chamber": PID},
        {"extruder": None},
        {"heater_bed": {"pid_kp": 1}},
        {"extruder": PID | {"max_temp": 999}},
        {"heater_bed": PID | {"pid_ki": True}},
        {"heater_bed": PID | {"pid_kd": -1}},
        {"heater_bed": PID | {"pid_kd": 0}},
        {"heater_bed": PID | {"pid_kp": 10**1000}},
        {"extruder": PID | {"pid_kp": float("inf")}},
        {"extruder": PID | {"pid_kp": float("nan")}},
        {"extruder": PID | {"pid_kp": "5\n[force_move]"}},
        {"verify_heater extruder": PID},
        {"input_shaper": {}},
        {"input_shaper": {"shaper_type_y": "zv"}},
        {"input_shaper": SHAPER | {"shaper_freq_x": 0}},
        {"input_shaper": SHAPER | {"shaper_freq_x": float("nan")}},
        {"input_shaper": SHAPER | {"shaper_type_x": "mzv\n[force_move]"}},
        {"input_shaper": SHAPER | {"shaper_type_x": ["mzv"]}},
        {"input_shaper": SHAPER | {"damping_ratio_y": 0.1}},
        {"input_shaper": SHAPER | {"shaper_type_x": "ei", "damping_ratio_x": 0.41}},
        {"input_shaper": SHAPER | {"shaper_freq_z": 48}},
    ],
)
def test_invalid_calibration_leaves_no_output(tmp_path, calibration):
    out = tmp_path / "invalid"
    with pytest.raises(ValueError):
        render(out, **STOCK, calibration=calibration)
    assert not out.exists()


def test_calibration_cli_reads_only_unambiguous_json(tmp_path, monkeypatch):
    data = tmp_path / "measurements.json"
    out = tmp_path / "review"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "printer",
            "render",
            "--out",
            str(out),
            "--stage",
            "commission",
            "--part-fan",
            "stock",
            "--x-offset",
            "0",
            "--y-offset",
            "1",
            "--z-offset",
            "2",
            "--calibration",
            str(data),
        ],
    )
    for raw in ("null", "[]", '{"extruder": {"pid_kp": 1, "pid_kp": 2, "pid_ki": 3, "pid_kd": 4}}'):
        data.write_text(raw)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2 and not out.exists()
    data.write_text(json.dumps({"heater_bed": PID}))
    main()
    data.unlink()
    verify(out)
    assert "[heater_bed]\ncontrol: pid" in (out / "printer.cfg").read_text()


@pytest.mark.parametrize("axis,reduced", [("y", "0.856"), ("x", "0.642")])
def test_beacon_sensorless_homing_hooks(tmp_path, axis, reduced):
    cfg = config(tmp_path / "homing", **BEACON)
    env = jinja2.Environment("{%", "%}", "{", "}", undefined=jinja2.StrictUndefined)
    printer = {"configfile": {"settings": cfg}}

    def commands(stage):
        template = env.from_string(cfg["beacon"][f"home_gcode_{stage}_{axis}"])
        return template.render(printer=printer).strip().splitlines()

    set_current = f"SET_TMC_CURRENT STEPPER=stepper_{axis} CURRENT="
    assert commands("pre") == [set_current + reduced, "G4 P2000"]
    assert commands("post") == [
        "SAVE_GCODE_STATE NAME=plus4_backoff",
        "G90",
        f"G1 {axis.upper()}20 F3000",
        "M400",
        set_current + "1.07",
        "RESTORE_GCODE_STATE NAME=plus4_backoff MOVE=0",
    ]
    cfg[f"tmc2240 stepper_{axis}"]["run_current"] = "1.0"
    assert commands("pre")[0] == set_current + ("0.8" if axis == "y" else "0.6")
    assert commands("post")[-2] == set_current + "1.0"


def test_beacon_accelerometer_and_homing_model_gate(tmp_path):
    cfg = config(tmp_path / "rev-h", **BEACON, beacon_axes="-y,x,z")
    assert cfg["beacon"]["accel_axes_map"] == "-y,x,z"
    assert cfg["resonance_tester"]["accel_chip"] == "beacon"
    assert "adxl345" not in cfg
    template = jinja2.Environment("{%", "%}", "{", "}").from_string(
        cfg["beacon"]["home_gcode_pre_z"]
    )

    def reject(msg):
        raise ValueError(msg)

    with pytest.raises(ValueError, match="Calibrate"):
        template.render(printer={"beacon": {"model": None}}, action_raise_error=reject)
    assert not template.render(
        printer={"beacon": {"model": "local"}}, action_raise_error=reject
    ).strip()


@pytest.mark.parametrize(
    "options",
    [
        {"chamber": True},
        {"calibration": {"heater_bed": PID}},
        {"stage": "commission"},
        {"probe": "unknown"},
        STOCK | {"part_fan": "../fan"},
        STOCK | {"beacon_serial": BEACON["beacon_serial"]},
        STOCK | {"x_offset": float("nan")},
        STOCK | {"z_offset": 0},
        STOCK | {"z_offset": 5},
        STOCK | {"x_offset": 26},
        STOCK | {"y_offset": -26},
        STOCK | {"hall_raw": [7, 7]},
        STOCK | {"hall_raw": [1, 2, 3]},
        BEACON | {"beacon_serial": "/dev/serial/by-id/usb-Beacon_ABC\n[force_move]"},
        BEACON | {"beacon_serial": "/dev/ttyS1"},
        BEACON | {"z_offset": 1.2},
        BEACON | {"beacon_axes": "x,y,x"},
        BEACON | {"beacon_axes": "x,y,z\n[force_move]"},
        BEACON | {"beacon_axes": "-x,z,y", "adxl345": True},
        STOCK | {"beacon_axes": "-x,z,y"},
        {"probe": "beacon", "beacon_axes": "x,y,z"},
    ],
)
def test_reject_invalid_layout_before_output(tmp_path, options):
    out = tmp_path / "bad"
    with pytest.raises(ValueError):
        render(out, **options)
    assert not out.exists()


def test_verifier_detects_edits_and_never_overwrites(tmp_path):
    out = tmp_path / "new"
    render(out, **BEACON)
    with pytest.raises(FileExistsError):
        render(out)
    extra = out / "extra.cfg"
    extra.write_text("[force_move]")
    with pytest.raises(ValueError):
        verify(out)
    extra.unlink()
    printer = out / "printer.cfg"
    printer.write_text(printer.read_text().replace("!U_1:PB5", "U_1:PB5"))
    with pytest.raises(ValueError):
        verify(out)


@pytest.fixture
def macros(tmp_path):
    cfg = config(tmp_path / "commission", **BEACON, operations=True)
    env = jinja2.Environment("{%", "%}", "{", "}", undefined=jinja2.StrictUndefined)
    templates = {
        name.split()[1]: env.from_string(cfg[name]["gcode"])
        for name in cfg.sections()
        if name.startswith("gcode_macro ")
    }
    settings = {
        "extruder": {"control": "pid", "min_extrude_temp": 175, "max_temp": 370},
        "heater_bed": {"control": "pid", "max_temp": 125},
    }
    printer = {
        "configfile": {"settings": settings},
        "pause_resume": {"is_paused": False},
        "gcode_macro M600": {"pending": cfg["gcode_macro M600"].getboolean("variable_pending")},
        "print_stats": {"state": "printing"},
        "virtual_sdcard": {"is_active": True, "file_size": 300, "file_position": 100},
        "extruder": {"target": 220, "can_extrude": True},
        "z_tilt": {"applied": True},
        "toolhead": {"homed_axes": "xyz", "position": {"z": 100}},
        "bed_mesh": {"mesh_matrix": [[0.1]]},
        "filament_switch_sensor filament": {"enabled": True, "filament_detected": True},
    }

    def fail(msg):
        raise ValueError(msg)

    def execute(name, *, rawparams="", **params):
        text = templates[name].render(
            printer=printer, params=params, rawparams=rawparams, action_raise_error=fail
        )
        return [line.strip() for line in text.splitlines() if line.strip()]

    return execute, printer


def test_print_start_validates_before_heating(macros):
    execute, printer = macros
    valid = {"BED": "60", "HOTEND": "220"}
    assert execute("PRINT_START", **valid) == ["M141 S0.0", "M190 S60.0", "M109 S220.0", "G92 E0"]
    for params in (
        {},
        {"HOTEND": "NaN"},
        {"BED": "125", "HOTEND": "220"},
        valid | {"CHAMBER": "70"},
    ):
        with pytest.raises(ValueError):
            execute("PRINT_START", **params)
    for obj, field, value in (
        ("toolhead", "homed_axes", "xy"),
        ("z_tilt", "applied", False),
        ("pause_resume", "is_paused", True),
        ("bed_mesh", "mesh_matrix", [[]]),
        ("filament_switch_sensor filament", "filament_detected", False),
    ):
        original = printer[obj][field]
        printer[obj][field] = value
        with pytest.raises(ValueError):
            execute("PRINT_START", **valid)
        printer[obj][field] = original
    printer["configfile"]["settings"]["extruder"]["control"] = "watermark"
    with pytest.raises(ValueError):
        execute("PRINT_START", **valid)


def test_stop_is_first_on_cancel_no_blind_park_or_motor_release(macros):
    execute, printer = macros
    assert execute("CANCEL_PRINT") == ["PLUS_FOUR_STOP CANCEL=1"]
    assert execute("PLUS_FOUR_STOP", CANCEL="1")[-3:] == [
        "CANCEL_PRINT_BASE",
        "M220 S100",
        "M221 S100",
    ]
    assert execute("PLUS_FOUR_STOP") == [
        "TURN_OFF_HEATERS",
        "M107 P0",
        "M107 P2",
        "M107 P3",
        "SET_PIN PIN=beeper VALUE=0",
    ]
    assert execute("PRINT_END")[:2] == ["M400", "PLUS_FOUR_STOP"]
    with pytest.raises(ValueError):
        execute("RESUME")
    printer["pause_resume"]["is_paused"] = True
    printer["print_stats"]["state"] = "paused"
    printer["virtual_sdcard"]["is_active"] = False
    assert execute("RESUME") == ["RESUME_BASE"]
    printer["filament_switch_sensor filament"]["filament_detected"] = False
    with pytest.raises(ValueError, match="filament"):
        execute("RESUME")
    printer["filament_switch_sensor filament"]["filament_detected"] = True
    printer["extruder"]["target"] = 0
    with pytest.raises(ValueError):
        execute("RESUME")


@pytest.mark.parametrize("probe", [STOCK, BEACON])
def test_operations_use_dispatchable_macro_names(tmp_path, probe):
    cfg = config(tmp_path / "review", **probe, operations=True)
    assert cfg["idle_timeout"]["gcode"].strip() == "PLUS_FOUR_STOP"
    assert cfg["virtual_sdcard"]["on_error_gcode"] == "CANCEL_PRINT"
    assert not cfg["gcode_macro M600"].getboolean("variable_pending")
    for section in cfg.sections():
        if section.startswith("gcode_macro "):
            # Pinned gcode.py parses a digit as the beginning of a traditional command suffix.
            name = section.split()[1]
            assert re.fullmatch("[A-Z_]+[0-9]*", name)


def pause_for_change(execute, printer):
    # Traditional Klipper M commands include an M parameter even without options.
    commands = execute("M600", M="600", rawparams="; manual colour change")
    assert commands[:2] == ["SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=True", "PAUSE"]
    assert len(commands) == 3 and commands[2].startswith("RESPOND ")
    assert "RESUME CONFIRM=FILAMENT_CHANGED" in commands[2]
    printer["gcode_macro M600"]["pending"] = True
    printer["pause_resume"]["is_paused"] = True
    printer["print_stats"]["state"] = "paused"
    printer["virtual_sdcard"]["is_active"] = False


def test_manual_change_requires_one_shot_confirmation(macros):
    execute, printer = macros
    with pytest.raises(ValueError):
        execute("M600", M="600", E="4", rawparams="E4")
    pause_for_change(execute, printer)
    assert assess(printer)["filament_change_pending"] is True
    assert assess({})["filament_change_pending"] is None
    for command in ("M600", "RESUME", "M24", "CLEAR_PAUSE", "SDCARD_PRINT_FILE"):
        with pytest.raises(ValueError):
            execute(command)
    for params in ({"CONFIRM": "YES"}, {"CONFIRM": "FILAMENT_CHANGED", "VELOCITY": 1000}):
        with pytest.raises(ValueError):
            execute("RESUME", **params)
    assert execute("RESUME", CONFIRM="FILAMENT_CHANGED") == [
        "RESUME_BASE",
        "SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=False",
    ]
    printer["gcode_macro M600"]["pending"] = False
    with pytest.raises(ValueError):
        execute("RESUME", CONFIRM="FILAMENT_CHANGED")
    assert execute("RESUME") == ["RESUME_BASE"]


@pytest.mark.parametrize(
    "obj,field,value",
    [
        ("pause_resume", "is_paused", False),
        ("print_stats", "state", "printing"),
        ("print_stats", "state", "cancelled"),
        ("virtual_sdcard", "is_active", True),
        ("virtual_sdcard", "file_size", 0),
        ("toolhead", "homed_axes", "xy"),
        ("filament_switch_sensor filament", "enabled", False),
        ("filament_switch_sensor filament", "filament_detected", False),
        ("extruder", "can_extrude", False),
        ("extruder", "target", 0),
        ("extruder", "target", float("nan")),
        ("gcode_macro M600", "pending", None),
    ],
)
def test_conflicting_manual_change_resume_is_refused(macros, obj, field, value):
    execute, printer = macros
    pause_for_change(execute, printer)
    printer[obj][field] = value
    with pytest.raises(ValueError):
        execute("RESUME", CONFIRM="FILAMENT_CHANGED")
    with pytest.raises(ValueError):
        execute("RESUME")


def test_only_active_jobs_can_enter_manual_change(macros):
    execute, printer = macros
    for obj, field, value in (
        ("print_stats", "state", "standby"),
        ("pause_resume", "is_paused", True),
        ("virtual_sdcard", "is_active", False),
        ("gcode_macro M600", "pending", True),
    ):
        original = printer[obj][field]
        printer[obj][field] = value
        with pytest.raises(ValueError):
            execute("M600")
        printer[obj][field] = original
    printer["gcode_macro M600"]["pending"] = True
    with pytest.raises(ValueError):
        execute("PRINT_START", HOTEND=220, BED=60)


def test_end_cancel_and_timeout_abort_pending_change(macros):
    execute, printer = macros
    pause_for_change(execute, printer)
    assert execute("CANCEL_PRINT") == ["PLUS_FOUR_STOP CANCEL=1"]
    assert execute("PRINT_END")[:2] == ["M400", "PLUS_FOUR_STOP"]
    assert execute("PLUS_FOUR_STOP") == [
        "TURN_OFF_HEATERS",
        "M107 P0",
        "M107 P2",
        "M107 P3",
        "SET_PIN PIN=beeper VALUE=0",
        "CANCEL_PRINT_BASE",
        "M220 S100",
        "M221 S100",
        "SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=False",
    ]
    # Controls without the operations include have no change state.
    del printer["gcode_macro M600"]
    assert execute("PLUS_FOUR_STOP", CANCEL="1")[-1] == "CANCEL_PRINT_BASE"
    assert execute("PLUS_FOUR_STOP")[-1] == "SET_PIN PIN=beeper VALUE=0"


@pytest.mark.parametrize(
    "state,latched",
    [("runout", True), ("disarmed", True), ("armed", None), ("runout", False), ("unknown", False)],
)
def test_guard_fault_blocks_start_and_both_resume_paths(macros, state, latched):
    execute, printer = macros
    printer["plus4_box_guard"] = {"latched": latched, "state": state}
    with pytest.raises(ValueError, match="Box"):
        execute("PRINT_START", BED=60, HOTEND=220)
    pause_for_change(execute, printer)
    with pytest.raises(ValueError, match="Box"):
        execute("RESUME", CONFIRM="FILAMENT_CHANGED")
    printer["gcode_macro M600"]["pending"] = False
    with pytest.raises(ValueError, match="Box"):
        execute("RESUME")


@pytest.mark.parametrize("state", ["disarmed", "armed"])
def test_guard_rechecks_immediately_before_heating_or_native_resume(macros, state):
    execute, printer = macros
    printer["plus4_box_guard"] = {"latched": False, "state": state}
    printer["plus4_job"] = {"checked": False}
    assert execute("M24") == ["M99024"]
    assert execute("SDCARD_PRINT_FILE", rawparams='FILENAME="a b.gcode"') == [
        'SDCARD_PRINT_FILE_BASE FILENAME="a b.gcode"',
    ]
    assert execute("PRINT_START", BED=60, HOTEND=220)[:2] == [
        "PLUS_FOUR_BOX_GUARD_CHECK",
        "M141 S0.0",
    ]
    pause_for_change(execute, printer)
    assert execute("RESUME", CONFIRM="FILAMENT_CHANGED")[:2] == [
        "PLUS_FOUR_BOX_GUARD_CHECK",
        "RESUME_BASE",
    ]


@pytest.mark.parametrize("mapped", [True, False])
def test_sd_starts_require_native_preflight_and_forward_filename(macros, mapped):
    execute, printer = macros
    if mapped:
        printer["plus4_tools"] = {"pending_tool": None, "pending_slot": None}
        printer["plus4_box_guard"] = {"latched": False, "state": "armed"}
    for command in ("M24", "SDCARD_PRINT_FILE"):
        with pytest.raises(ValueError, match="preflight"):
            execute(command)
    printer["plus4_job"] = {"checked": False}
    assert execute("M24") == ["M99024"]
    assert execute("SDCARD_PRINT_FILE", rawparams='FILENAME="a b.gcode"') == [
        'SDCARD_PRINT_FILE_BASE FILENAME="a b.gcode"'
    ]


def test_guarded_tool_change_requires_m600_and_ordered_native_restore(macros):
    execute, printer = macros
    tools = printer["plus4_tools"] = {"pending_tool": None, "pending_slot": None}
    with pytest.raises(ValueError, match="guard"):
        execute("PRINT_START", BED=60, HOTEND=220)
    guard = printer["plus4_box_guard"] = {"latched": False, "state": "disarmed"}
    with pytest.raises(ValueError, match="guard"):
        execute("PRINT_START", BED=60, HOTEND=220)
    guard.update(state="armed")
    assert execute("PRINT_START", BED=60, HOTEND=220)[0] == "PLUS_FOUR_BOX_GUARD_CHECK"
    tools.update(pending_tool="T15", pending_slot="slot0")
    for command in ("M23", "M26", "SDCARD_RESET_FILE"):
        assert execute(command)[0] == "_PLUS_FOUR_SD_EDIT_CHECK"
    with pytest.raises(ValueError):
        execute("_PLUS_FOUR_SD_EDIT_CHECK")
    for command in ("M24", "CLEAR_PAUSE", "SDCARD_PRINT_FILE"):
        with pytest.raises(ValueError):
            execute(command)
    with pytest.raises(ValueError):
        execute("PRINT_START", BED=60, HOTEND=220)
    pause_for_change(execute, printer)
    with pytest.raises(ValueError):
        execute("RESUME")
    guard.update(state="runout", latched=True)
    with pytest.raises(ValueError):
        execute("RESUME", CONFIRM="FILAMENT_CHANGED")
    guard.update(state="armed", latched=False)
    assert execute("RESUME", CONFIRM="FILAMENT_CHANGED") == [
        "PLUS_FOUR_BOX_GUARD_CHECK",
        "PLUS_FOUR_TOOL_CHECK",
        "RESUME_BASE",
        "PLUS_FOUR_TOOL_CLEAR",
        "SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=False",
    ]
    printer["gcode_macro M600"]["pending"] = False
    with pytest.raises(ValueError):
        execute("RESUME")
    with pytest.raises(ValueError):
        execute("RESUME", CONFIRM="FILAMENT_CHANGED")


@pytest.mark.parametrize(
    "m600,tool,cancel",
    [(True, True, False), (False, True, False), (True, False, True), (False, False, True)],
)
def test_stop_only_clears_after_native_cancel(macros, m600, tool, cancel):
    execute, printer = macros
    printer["gcode_macro M600"]["pending"] = m600
    printer["plus4_tools"] = {
        "pending_tool": "T1" if tool else None,
        "pending_slot": "slot3" if tool else None,
    }
    result = execute("PLUS_FOUR_STOP", **({"CANCEL": "1"} if cancel else {}))
    assert result.count("CANCEL_PRINT_BASE") == 1 and result.count("PLUS_FOUR_TOOL_CLEAR") == 1
    assert (
        result.index("TURN_OFF_HEATERS")
        < result.index("CANCEL_PRINT_BASE")
        < result.index("PLUS_FOUR_TOOL_CLEAR")
    )
    assert ("SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=False" in result) is m600


def test_status_returns_only_canonical_pending_pair():
    assert "plus4_tools" in OBJECTS
    status = {"plus4_tools": {"pending_tool": "T10", "pending_slot": "slot15", "serial": "private"}}
    report = assess(status)
    assert (report["pending_tool"], report["pending_slot"]) == ("T10", "slot15")
    assert "private" not in json.dumps(report)
    for tool, slot in [
        ("T01", "slot0"),
        ("T0", "slot16"),
        (None, "slot0"),
        ("private", "slot0"),
        ("T0", []),
    ]:
        report = assess({"plus4_tools": {"pending_tool": tool, "pending_slot": slot}})
        assert report["pending_tool"] is report["pending_slot"] is None


def test_print_start_requires_current_beacon_model(macros):
    execute, printer = macros
    printer["configfile"]["settings"]["beacon"] = {}
    printer["beacon"] = {"model": None}
    with pytest.raises(ValueError, match="proximity"):
        execute("PRINT_START", BED="55", HOTEND="200")
    printer["beacon"]["model"] = "local"
    assert "M190 S55.0" in execute("PRINT_START", BED="55", HOTEND="200")


def test_fan_and_chamber_macros(macros):
    execute, printer = macros
    assert execute("M106", P="2", S="255") == ["SET_FAN_SPEED FAN=auxiliary_cooling_fan SPEED=1.0"]
    assert execute("M107", P="3") == ["M106 P3 S0"]
    for command, params in (("M107", {"P": "1"}), ("M106", {"S": "nan"}), ("M141", {"S": "45"})):
        with pytest.raises(ValueError):
            execute(command, **params)
    printer["configfile"]["settings"]["heater_generic chamber"] = {"control": "pid"}
    assert execute("M141", S="45") == ["SET_HEATER_TEMPERATURE HEATER=chamber TARGET=45.0"]


@pytest.mark.parametrize("axes,z", [("xy", 0), ("xyz", 270), ("xyz", 285), ("xyz", float("nan"))])
def test_chamber_clearance_blocks_heat_and_stops_existing_target(tmp_path, macros, axes, z):
    execute, printer = macros
    printer["configfile"]["settings"]["heater_generic chamber"] = {"control": "pid"}
    printer["toolhead"] = {"homed_axes": axes, "position": {"z": z}}
    with pytest.raises(ValueError, match="270"):
        execute("M141", S="40")
    assert execute("M141", S="0") == ["SET_HEATER_TEMPERATURE HEATER=chamber TARGET=0.0"]
    cfg = config(tmp_path / "heated", **BEACON, chamber=True)
    guard = cfg["delayed_gcode _PLUS4_CHAMBER_GUARD"]
    assert guard.getint("initial_duration") == 2
    template = jinja2.Environment("{%", "%}", "{", "}").from_string(guard["gcode"])
    printer["heater_generic chamber"] = {"target": 40}
    commands = template.render(printer=printer).strip().splitlines()
    assert commands[0] == "SET_HEATER_TEMPERATURE HEATER=chamber TARGET=0"
    reschedule = "UPDATE_DELAYED_GCODE ID=_PLUS4_CHAMBER_GUARD DURATION=2"
    assert commands[-1].strip() == reschedule
    printer["heater_generic chamber"]["target"] = 0
    assert template.render(printer=printer).strip() == reschedule
    printer["heater_generic chamber"]["target"] = 40
    printer["toolhead"] = {"homed_axes": "xyz", "position": {"z": 269.9}}
    assert template.render(printer=printer).strip() == reschedule


def test_status_aliases_missing_channels_and_privacy():
    assert not assess({})["ready"]
    data = {
        "webhooks": {"state": "ready", "state_message": "private message"},
        "print_stats": {"state": "standby", "filename": "private file"},
        "mcu": {"mcu_version": "private"},
        "mcu U_1": {},
        "toolhead": {"homed_axes": "xy"},
        "extruder": {"temperature": 24, "target": 0},
        "heater_bed": {"temperature": 23, "target": 0},
        "heater_generic chamber": {"temperature": 20, "target": 0},
        "temperature_sensor Chamber_Thermal_Protection_Sensor": {"temperature": 21},
        "fan_generic cooling_fan": {"speed": 0.5},
        "beacon": {},
        "filament_switch_sensor fila": {"filament_detected": True},
        "bed_mesh": {"mesh_matrix": [[]]},
    }
    assert data.keys() <= set(OBJECTS)
    report = assess(data)
    assert report["ready"] and report["probe"] == "beacon" and not report["mesh_loaded"]
    assert report["fans"]["fan_generic cooling_fan"]["speed"] == 0.5
    assert report["filament"]["filament_switch_sensor fila"]["filament_detected"]
    assert "private" not in json.dumps(report)
    data["heater_generic chamber"]["target"] = 40
    assert "Chamber heat requested without confirmed Z clearance" in assess(data)["warnings"]
    data["toolhead"] = {"homed_axes": "xyz", "position": [150, 150, 100, 0]}
    assert assess(data)["ready"]
    data["extruder"]["temperature"] = float("nan")
    report = assess(data)
    assert not report["ready"] and "hotend" in report["missing"]
    json.dumps(report, allow_nan=False)


def test_live_topology_checks_report_unknown_or_mismatch_without_raw_identity():
    assert set(assess({})["controllers"]["mcu"].values()) == {None}
    constants = {
        "MCU": "stm32f103xE",
        "CLOCK_FREQ": "72000000",
        "SERIAL_BAUD": 500000,
        "RESERVE_PINS_serial": "PB7,PB6",
        "PRIVATE": "private",
    }
    data = {
        "mcu": {"mcu_constants": constants},
        "mcu U_1": {
            "mcu_constants": {
                "MCU": "stm32f401xc",
                "CLOCK_FREQ": 84000000,
                "SERIAL_BAUD": "500000",
                "RESERVE_PINS_serial": "PA10,PA9",
            }
        },
        "beacon": {"model": "private model"},
        "temperature_sensor beacon_coil": {"temperature": 28.2},
    }
    result = assess(data)
    assert result["beacon_model_loaded"] is True
    assert result["sensors"]["temperature_sensor beacon_coil"] == 28.2
    assert "private" not in json.dumps(result)
    assert all(all(fields.values()) for fields in result["controllers"].values())
    data["beacon"]["model"] = None
    constants["MCU"] = "private-device-id"
    constants["SERIAL_BAUD"] = 115200
    result = assess(data)
    assert result["beacon_model_loaded"] is False
    assert result["controllers"]["mcu"]["MCU"] is False
    assert result["controllers"]["mcu"]["SERIAL_BAUD"] is False
    assert any("MCU differs" in item for item in result["warnings"])
    assert "private" not in json.dumps(result)


def test_clear_pause_cannot_strand_a_paused_virtual_sd_job(macros):
    execute, printer = macros
    printer["print_stats"]["state"] = "paused"
    printer["pause_resume"]["is_paused"] = True
    printer["virtual_sdcard"]["is_active"] = False
    with pytest.raises(ValueError, match="cancel"):
        execute("CLEAR_PAUSE")
    printer["print_stats"]["state"] = "standby"
    assert execute("CLEAR_PAUSE") == ["CLEAR_PAUSE_BASE"]
