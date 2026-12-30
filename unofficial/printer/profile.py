"""Render self-contained Plus4 host configurations offline. Never contact a printer."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BOARD = "X-7 V1.0"
SERIAL = re.compile(r"/dev/serial/by-id/usb-Beacon_[a-zA-Z0-9_.-]+")
SCREWS = ((25, 21), (285, 21), (285, 281), (25, 281))


def fragment(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8").strip()


def measurement(value: float | None, label: str) -> float:
    if type(value) not in (int, float) or not -305 <= value <= 305 or not math.isfinite(value):
        raise ValueError(f"Supply a finite measured {label}")
    return round(value, 5)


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
) -> dict[str, bytes]:
    if stage not in ("diagnostics", "commission") or probe not in ("stock", "beacon"):
        raise ValueError("Unknown stage or probe")
    if type(chamber) is not bool or type(adxl345) is not bool:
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
        sections += [
            fragment("hardware.cfg"),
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
    files["printer.cfg"] = ("\n\n".join(sections) + "\n").encode()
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
    )
    out.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        with (out / name).open("xb") as target:
            target.write(data)
    verify(out)


def verify(out: Path) -> None:
    """Require exactly the files the current renderer would produce."""
    if out.is_symlink() or not out.is_dir():
        raise ValueError("Expected a rendered directory")
    actual = {}
    for path in out.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected regular configuration files")
        actual[path.name] = path.read_bytes()
    try:
        settings = json.loads(actual["profile.json"])["settings"]
        expected = _files(**settings)
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid configuration metadata") from exc
    if actual != expected:
        raise ValueError("Files differ from the rendered profile")
