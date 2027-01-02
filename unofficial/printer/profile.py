"""Render self-contained Plus4 host configurations offline. Never contact a printer."""

from __future__ import annotations

import itertools
import json
import math
import re
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BOARD = "X-7 V1.0"
SERIAL = re.compile(r"/dev/serial/by-id/usb-Beacon_[a-zA-Z0-9_.-]+")
SCREWS = ((25, 21), (285, 21), (285, 281), (25, 281))
PID_KEYS = ("pid_kp", "pid_ki", "pid_kd")
# Maximum damping ratios from the pinned Klipper extras/shaper_defs.py.
MAX_DAMPING = {"zv": 0.99, "mzv": 0.99, "zvd": 0.99, "ei": 0.4, "2hump_ei": 0.3, "3hump_ei": 0.2}


def fragment(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8").strip()


def measurement(value: float | None, label: str) -> float:
    if type(value) not in (int, float) or not -305 <= value <= 305 or not math.isfinite(value):
        raise ValueError(f"Supply a finite measured {label}")
    return round(value, 5)


def _bounded(value, key: str, low: float, high: float) -> None:
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"Expected a numeric {key} between {low} and {high}")


def _shaper_settings(values: dict) -> list[str]:
    lines = []
    for axis in "xy":
        kind, frequency, damping = (
            f"{name}_{axis}" for name in ("shaper_type", "shaper_freq", "damping_ratio")
        )
        if not values.keys() & {kind, frequency, damping}:
            continue
        name = values.get(kind)
        if type(name) is not str or name not in MAX_DAMPING:
            raise ValueError(f"Supply a supported {kind}")
        _bounded(values.get(frequency), frequency, 5, 200)
        lines.extend((f"{kind}: {name}", f"{frequency}: {values[frequency]}"))
        if damping in values:
            _bounded(values[damping], damping, 0, MAX_DAMPING[name])
            lines.append(f"{damping}: {values[damping]}")
    if len(lines) != len(values):
        raise ValueError("Unexpected input_shaper setting")
    return lines


def _model_section(values: dict, device: str | None) -> str:
    """Only the default proximity model, bound to the measured USB probe."""
    keys = {"serial", "model_coef", "model_domain", "model_range", "model_temp", "model_offset"}
    if not device or values.keys() != keys or values["serial"] != device:
        raise ValueError("Expected the complete default model for this Beacon")
    for key, count in (("model_coef", 10), ("model_domain", 2), ("model_range", 2)):
        data = values[key]
        if type(data) is not list or len(data) != count:
            raise ValueError(f"Expected {count} numbers in {key}")
        for item in data:
            _bounded(item, key, -1e6, 1e6)
    _bounded(values["model_temp"], "model_temp", -40, 180)
    _bounded(values["model_offset"], "model_offset", -5, 5)
    low, high = values["model_domain"]
    start, stop = values["model_range"]
    if not (0 < low < high and 0 <= start < 2 < stop):
        raise ValueError("Invalid Beacon domain or missing 2 mm trigger distance")

    # Beacon inverts this polynomial by bisection on normalized [-1, 1].
    # Reject obvious reversals and a fitted curve that misses the trigger.
    def distance(x):
        result = 0.0
        for coefficient in reversed(values["model_coef"]):
            result = result * x + coefficient
        return result - values["model_offset"]

    samples = [distance(i / 128) for i in range(-128, 129)]
    if not samples[0] < 2 < samples[-1] or any(b <= a for a, b in itertools.pairwise(samples)):
        raise ValueError("Beacon curve does not increase through the trigger distance")
    lines = ["[beacon model default]"]
    for key in sorted(keys - {"serial"}):
        item = values[key]
        text = ", ".join(map(str, item)) if type(item) is list else str(item)
        lines.append(f"{key}: {text}")
    return "\n".join(lines)


def _apply_calibration(text: str, calibration: dict, beacon_serial=None) -> str:
    """Allow measured settings only at the existing heater and input shaper declarations."""
    if type(calibration) is not dict or not calibration:
        raise ValueError("Expected a nonempty calibration object")
    for section, values in calibration.items():
        if type(values) is not dict or not values:
            raise ValueError("Each calibration section requires measurements")
        if section == "beacon model default":
            text += "\n" + _model_section(values, beacon_serial) + "\n"
            continue
        if section == "input_shaper":
            marker = "[input_shaper]"
            lines = _shaper_settings(values)
        elif section in ("extruder", "heater_bed", "heater_generic chamber"):
            if values.keys() != set(PID_KEYS):
                raise ValueError(f"Expected pid_kp, pid_ki and pid_kd for {section}")
            marker = f"[{section}]\ncontrol: watermark"
            lines = ["control: pid"]
            for key in PID_KEYS:
                # Some Plus4 chamber controllers use PI without derivative gain.
                if not (
                    section == "heater_generic chamber"
                    and key == "pid_kd"
                    and type(values[key]) in (int, float)
                    and values[key] == 0
                ):
                    _bounded(values[key], key, 0.001, 1_000_000)
                lines.append(f"{key}: {values[key]}")
        else:
            raise ValueError("Unexpected calibration section")
        if text.count(marker) != 1:
            raise ValueError(f"Expected one active [{section}] in the selected hardware profile")
        text = text.replace(marker, "\n".join([f"[{section}]", *lines]))
    return text


def _sensorless_hooks(axis: str, fraction: float) -> str:
    # Beacon owns G28 and calls these only for the requested axes. Use
    # the commissioned current, not the driver's rounded live readback.
    current = f"printer.configfile.settings['tmc2240 stepper_{axis}'].run_current|float"
    return f"""home_gcode_pre_{axis}:
    SET_TMC_CURRENT STEPPER=stepper_{axis} CURRENT={{({current} * {fraction})|round(5)}}
    G4 P2000
home_gcode_post_{axis}:
    SAVE_GCODE_STATE NAME=plus4_backoff
    G90
    G1 {axis.upper()}20 F3000
    M400
    SET_TMC_CURRENT STEPPER=stepper_{axis} CURRENT={{{current}}}
    RESTORE_GCODE_STATE NAME=plus4_backoff MOVE=0"""


def probe_config(
    probe: str,
    beacon_serial: str | None,
    x_offset: float | None,
    y_offset: float | None,
    z_offset: float | None,
    beacon_axes: str | None,
) -> str:
    dx = measurement(x_offset, "X offset")
    dy = measurement(y_offset, "Y offset")

    def nozzle(x: float, y: float) -> str:
        # Tilt and screw points use nozzle coordinates, mesh bounds use probe coordinates.
        if not (0 <= x - dx <= 305 and 0 <= y - dy <= 305):
            raise ValueError("Measured probe offset puts nozzle outside 305 mm envelope")
        return f"{x - dx:.5f},{y - dy:.5f}"

    screws = "\n".join(f"screw{i}: {nozzle(*xy)}" for i, xy in enumerate(SCREWS, 1))
    if probe == "stock":
        z = measurement(z_offset, "stock Z offset")
        if not 0 < z < 5:
            raise ValueError("Stock Z offset must be positive and below the 5 mm travel clearance")
        head = f"""[probe]
pin: !PA10
x_offset: {dx}
y_offset: {dy}
z_offset: {z}
speed: 5
lift_speed: 5
samples: 2
sample_retract_dist: 5
samples_tolerance: 0.05
samples_tolerance_retries: 5

[safe_z_home]
home_xy_position: {nozzle(152.5, 152.5)}
z_hop: 5
z_hop_speed: 5
speed: 50

[gcode_button contact_input]
pin: U_1:PC1
press_gcode:"""
    else:
        if not isinstance(beacon_serial, str) or not SERIAL.fullmatch(beacon_serial):
            raise ValueError("Supply the Beacon /dev/serial/by-id/usb-Beacon_... device")
        if "CHANGE_ME" in beacon_serial or z_offset is not None:
            raise ValueError("Beacon needs a real device and its own calibrated model")
        # Beacon subtracts XY offsets on proximity homing. Give it a bed point,
        # unlike Klipper's safe_z_home, which takes a nozzle coordinate.
        head = f"""[beacon]
serial: {beacon_serial}
x_offset: {dx}
y_offset: {dy}
mesh_main_direction: x
mesh_runs: 2
contact_max_hotend_temperature: 180
home_xy_position: 152.5,152.5
home_z_hop: 5
home_z_hop_speed: 10
home_xy_move_speed: 100
home_y_before_x: true
home_method: proximity
home_method_when_homed: proximity
home_autocalibrate: never
{_sensorless_hooks("y", 0.8)}
{_sensorless_hooks("x", 0.6)}
home_gcode_pre_z:
    {{% if not printer.beacon.model %}}
        {{ action_raise_error("Calibrate the Beacon model before Z homing") }}
    {{% endif %}}"""
        if beacon_axes is not None:
            if (
                not isinstance(beacon_axes, str)
                or not re.fullmatch(r"-?[xyz],-?[xyz],-?[xyz]", beacon_axes)
                or set(beacon_axes.replace("-", "").split(",")) != {"x", "y", "z"}
            ):
                raise ValueError("Use each measured Beacon axis once, with optional minus signs")
            head += f"""
accel_axes_map: {beacon_axes}

[resonance_tester]
accel_chip: beacon
probe_points:
    152.5,152.5,15"""

    return f"""{head}

[screws_tilt_adjust]
{screws}
screw_thread: CW-M4

[z_tilt]
z_positions:
    -17.5,152.5
    335.7,152.5
points:
    {nozzle(50, 152.5)}
    {nozzle(255, 152.5)}
speed: 100
horizontal_move_z: 5
retries: 5
retry_tolerance: 0.006

[bed_mesh]
speed: 100
horizontal_move_z: 5
zero_reference_position: 152.5,152.5
mesh_min: {max(22, dx):.5f},{max(22, dy):.5f}
mesh_max: {min(283, 305 + dx):.5f},{min(283, 305 + dy):.5f}
probe_count: 9,9
algorithm: bicubic"""


def _files(
    *,
    stage: str,
    probe: str,
    beacon_serial: str | None,
    x_offset: float | None,
    y_offset: float | None,
    z_offset: float | None,
    part_fan: str | None,
    chamber: bool,
    adxl345: bool,
    beacon_axes: str | None,
    hall_raw: list[int] | None,
    caselight_on: bool = False,
    tmc2209_sense_resistor: float | None = None,
    calibration: dict | None = None,
) -> dict[str, bytes]:
    if stage not in ("diagnostics", "commission") or probe not in ("stock", "beacon"):
        raise ValueError("Unknown stage or probe")
    if type(chamber) is not bool or type(adxl345) is not bool or type(caselight_on) is not bool:
        raise ValueError("Hardware options must be booleans")
    if probe == "stock" and beacon_serial is not None:
        raise ValueError("A stock probe does not use a Beacon device")
    if beacon_axes is not None and (probe != "beacon" or adxl345 or stage != "commission"):
        raise ValueError("Beacon accelerometry requires Beacon commissioning without ADXL345")
    settings = {
        "stage": stage,
        "probe": probe,
        "beacon_serial": beacon_serial,
        "x_offset": x_offset,
        "y_offset": y_offset,
        "z_offset": z_offset,
        "part_fan": part_fan,
        "chamber": chamber,
        "adxl345": adxl345,
        "beacon_axes": beacon_axes,
        "hall_raw": hall_raw,
    }
    files = {}
    sections = [f"# Plus4 {BOARD} / {stage} / {probe}", fragment("sensors.cfg")]
    if not chamber:
        sections.append("""[temperature_sensor chamber_probe]
sensor_type: NTC 100K MGB18-104F39050L32
sensor_pin: U_1:PA1
min_temp: 0
max_temp: 70""")
    if stage == "diagnostics":
        if (
            chamber
            or adxl345
            or hall_raw is not None
            or caselight_on
            or tmc2209_sense_resistor is not None
            or calibration is not None
            or any(
                item is not None for item in (part_fan, x_offset, y_offset, z_offset, beacon_serial)
            )
        ):
            raise ValueError("Diagnostics takes only the installed probe type")
        sections.append(fragment("diagnostics.cfg"))
        if probe == "stock":
            sections.append("""[gcode_button primary_input]
pin: !PA10
press_gcode:

[gcode_button contact_input]
pin: U_1:PC1
press_gcode:""")
    else:
        if part_fan not in ("stock", "pb4"):
            raise ValueError("Choose the installed part fan wiring (stock or pb4)")
        hardware = fragment("hardware.cfg")
        if caselight_on:
            settings["caselight_on"] = True
            marker = "[output_pin caselight]\npin: U_1:PC7\npwm: false\nshutdown_value: 1\nvalue: "
            if hardware.count(marker + "0") != 1:
                raise ValueError("Unexpected case light configuration")
            hardware = hardware.replace(marker + "0", marker + "1")
        if tmc2209_sense_resistor is not None:
            if (
                tmc2209_sense_resistor not in (0.075, 0.110)
                or hardware.count("sense_resistor: 0.075") != 3
            ):
                raise ValueError("Unsupported TMC2209 sense resistor")
            settings["tmc2209_sense_resistor"] = tmc2209_sense_resistor
            hardware = hardware.replace(
                "sense_resistor: 0.075", f"sense_resistor: {tmc2209_sense_resistor:.3f}"
            )
        sections += [
            hardware,
            fragment(f"fan-{part_fan}.cfg"),
            probe_config(probe, beacon_serial, x_offset, y_offset, z_offset, beacon_axes),
        ]
        if chamber:
            sections.append(fragment("chamber.cfg"))
        if adxl345:
            sections.append(fragment("accelerometer.cfg"))
        if hall_raw is not None:
            if (
                not isinstance(hall_raw, (list, tuple))
                or len(hall_raw) != 2
                or not all(type(r) is int and 0 < r < 20000 for r in hall_raw)
                or hall_raw[0] == hall_raw[1]
            ):
                raise ValueError("Supply two distinct Hall readings for 1.50 and 2.00 mm")
            sections.append(f"""[hall_filament_width_sensor]
adc1: PA2
adc2: PA3
cal_dia1: 1.50
cal_dia2: 2.00
raw_dia1: {hall_raw[0]}
raw_dia2: {hall_raw[1]}
measurement_delay: 50
default_nominal_filament_diameter: 1.75
enable: false
enable_flow_compensation: false
pause_on_runout: true""")
        sections += [fragment("controls.cfg"), "# [include operations.cfg]"]
        files["operations.cfg"] = (fragment("operations.cfg") + "\n").encode()
    config = "\n\n".join(sections) + "\n"
    if calibration is not None:
        config = _apply_calibration(config, calibration, beacon_serial)
        settings["calibration"] = calibration
    files["printer.cfg"] = config.encode()
    report = {"board": BOARD, "settings": settings}
    files["profile.json"] = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
    return files


def render(
    out: Path,
    *,
    stage: str = "diagnostics",
    probe: str = "stock",
    beacon_serial: str | None = None,
    x_offset: float | None = None,
    y_offset: float | None = None,
    z_offset: float | None = None,
    part_fan: str | None = None,
    chamber: bool = False,
    adxl345: bool = False,
    beacon_axes: str | None = None,
    hall_raw: list[int] | None = None,
    caselight_on: bool = False,
    tmc2209_sense_resistor: float | None = None,
    calibration: dict | None = None,
) -> None:
    """Create a fresh offline directory without modifying an existing profile."""
    files = _files(
        stage=stage,
        probe=probe,
        beacon_serial=beacon_serial,
        x_offset=x_offset,
        y_offset=y_offset,
        z_offset=z_offset,
        part_fan=part_fan,
        chamber=chamber,
        adxl345=adxl345,
        beacon_axes=beacon_axes,
        hall_raw=hall_raw,
        calibration=calibration,
        tmc2209_sense_resistor=tmc2209_sense_resistor,
        caselight_on=caselight_on,
    )
    out.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        with (out / name).open("xb") as target:
            target.write(data)
    verify(out)


def linked(path: Path) -> bool:
    """Reject symlinks and Windows directory junctions, including on Python 3.10."""
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def verify(out: Path) -> None:
    """Require exactly the files the current renderer would produce."""
    if not out.is_dir() or linked(out):
        raise ValueError("Expected a rendered directory")
    actual = {}
    for path in out.iterdir():
        if linked(path) or not path.is_file():
            raise ValueError("Expected regular configuration files")
        actual[path.name] = path.read_bytes()
    try:
        settings = json.loads(actual["profile.json"])["settings"]
        expected = _files(**settings)
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid configuration metadata") from exc
    if actual != expected:
        raise ValueError("Files differ from the rendered profile")
