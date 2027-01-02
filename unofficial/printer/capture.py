"""Translate measured X-7 Beacon settings into an offline profile without copying macros."""

from __future__ import annotations

import configparser
import math
from pathlib import Path

from unofficial import moonraker
from unofficial.box.config import DRIVES
from unofficial.box.plus4_box import INDICATOR_PINS, LANE_PINS
from unofficial.box.plus4_box_air import FANS

from .profile import PID_KEYS, _files, render


def fetch(url):
    # configfile also contains macros and other local data. Fetch only the
    # raw and resolved options, never log them or store the response.
    result = moonraker._get(url, "query?webhooks=state&configfile=config,settings", 5)
    return result.get("status")


def _text(section, key):
    value = section.get(key) if isinstance(section, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid option {key}")
    return value.strip()


def _number(section, key, convert=float):
    try:
        result = convert(_text(section, key))
        if math.isfinite(result):
            return result
    except (OverflowError, ValueError):
        pass
    raise ValueError(f"Invalid number in {key}")


def _check(config, section, **expected):
    actual = config.get(section)
    for key, value in expected.items():
        if _text(actual, key).replace(" ", "") != value.replace(" ", ""):
            raise ValueError(f"Unsupported {section} {key}")


def _boxes(config):
    """Compare declared stock wiring. Never reuse the vendor USB identity."""
    found = {key for key in config if key.startswith("mcu mcu_box")}
    if len(found) > 4 or found != {f"mcu mcu_box{i + 1}" for i in range(len(found))}:
        raise ValueError("Expected up to four consecutive Box controllers")
    if not found and any(
        key.startswith(("box_stepper ", "box_extras", "box_rfid ")) for key in config
    ):
        raise ValueError("Missing Box controller")
    if {key for key in config if key.startswith("box_stepper ")} != {
        f"box_stepper slot{i}" for i in range(4 * len(found))
    }:
        raise ValueError("Expected four lanes per Box")
    for i in range(len(found)):
        name = f"box{i + 1}"
        base = f"mcu_{name}:"
        for lane, (step, direction, enable) in enumerate(DRIVES):
            white, red = INDICATOR_PINS[lane]
            _check(
                config,
                f"box_stepper slot{4 * i + lane}",
                step_pin=base + step,
                dir_pin=base + direction,
                enable_pin="!" + base + enable,
                runout_pin=base + LANE_PINS[lane],
                white_pin=base + white,
                red_pin=base + red,
            )
        for side, pin in (("a", "PC1"), ("b", "PC2")):
            _check(
                config, f"box_heater_fan heater_fan_{side}_{name}", pin=base + FANS[side.upper()]
            )
            _check(
                config,
                f"temperature_sensor heater_temp_{side}_{name}",
                sensor_pin=base + pin,
                sensor_type="NTC 100K MGB18-104F39050L32",
            )
        _check(config, "controller_fan board_fan_" + name, pin=base + FANS["BOARD"])
        _check(
            config,
            "heater_generic heater_" + name,
            heater_pin=base + "PA3",
            i2c_mcu=base[:-1],
            i2c_bus="i2c3",
            i2c_address="56",
        )
        for index, pin in enumerate(("PC6", "PC7")):
            _check(config, f"box_rfid card_reader_{2 * i + index + 1}", cs_pin=base + pin)
    if found:
        _check(config, "box_extras", b_button_pin="^mcu_box1:PB1")
        _check(config, "filament_motion_sensor box_motion_sensor", switch_pin="^mcu_box1:PB0")
    return len(found)


def _wiring(config, profile):
    expected = configparser.ConfigParser(interpolation=None, strict=True)
    expected.read_string(profile.decode())
    aliases = {
        "fan": "fan_generic cooling_fan",
        "filament_switch_sensor filament": "filament_switch_sensor fila",
        "heater_fan chamber_heater_fan": "chamber_fan chamber_fan",
        "temperature_fan adaptive_board_fan": "temperature_fan cpu_fan",
        "temperature_sensor chamber_guard": "temperature_sensor Chamber_Thermal_Protection_Sensor",
    }
    for section in expected.sections():
        options = expected[section]
        name = aliases.get(section, section)
        for key, value in options.items():
            if (
                key == "pin"
                or key.endswith("_pin")
                or key in ("axes_map", "baud", "adc1", "adc2", "gear_ratio")
                or (section.startswith("mcu") and key == "serial")
                or (
                    section in ("extruder", "heater_bed", "heater_generic chamber")
                    and key == "sensor_type"
                )
            ):
                _check(config, name, **{key: value})
            elif key in (
                "microsteps",
                "rotation_distance",
                "full_steps_per_rotation",
                "nozzle_diameter",
                "filament_diameter",
            ) and _number(config.get(name), key) != float(value):
                raise ValueError(f"Unsupported {name} {key}")


def capture(status, *, chamber=False, include_model=False, out: Path | None = None):
    """Match a known stock configuration. Return only public capability names and counts."""
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("webhooks"), dict)
        or status["webhooks"].get("state") != "ready"
    ):
        raise ValueError("Expected a ready Klipper snapshot")
    raw = status.get("configfile")
    config = raw.get("config") if isinstance(raw, dict) else None
    if not isinstance(config, dict) or not all(isinstance(k, str) for k in config):
        raise ValueError("Missing configfile.config")
    beacon = config.get("beacon")
    serial = _text(beacon, "serial")
    _check(config, "beacon", home_method="proximity", home_method_when_homed="proximity")
    fan = _text(config.get("fan_generic cooling_fan"), "pin")
    if fan not in ("PB4", "PA8"):
        raise ValueError("Unsupported part fan")
    settings = {
        "stage": "commission",
        "probe": "beacon",
        "beacon_serial": serial,
        "beacon_axes": None,
        "x_offset": _number(beacon, "x_offset"),
        "y_offset": _number(beacon, "y_offset"),
        "z_offset": None,
        "part_fan": "pb4" if fan == "PB4" else "stock",
        "chamber": chamber,
        "adxl345": "adxl345" in config,
        "hall_raw": None,
    }
    if "hall_filament_width_sensor" in config:
        hall = config["hall_filament_width_sensor"]
        if [_number(hall, k) for k in ("cal_dia1", "cal_dia2")] != [1.5, 2.0]:
            raise ValueError("Unsupported Hall measurement points")
        settings["hall_raw"] = [_number(hall, k, int) for k in ("raw_dia1", "raw_dia2")]
    # Stock often omits sense_resistor in printer.cfg. Moonraker reports
    # Klipper's resolved defaults separately from the raw config.
    effective = raw.get("settings", {})
    resistors = set()
    for name in ("tmc2209 stepper_z", "tmc2209 stepper_z1", "tmc2209 extruder"):
        explicit = config.get(name, {}).get("sense_resistor")
        resolved = effective.get(name, {}).get("sense_resistor")
        if explicit is None and resolved is None:
            raise ValueError("Missing TMC2209 sense resistor")
        if explicit is not None:
            resistors.add(_number(config[name], "sense_resistor"))
        if resolved is not None:
            if type(resolved) is not float:
                raise ValueError("Invalid TMC2209 sense resistor")
            resistors.add(resolved)
    if len(resistors) != 1 or not resistors <= {0.075, 0.110}:
        raise ValueError("Unsupported or inconsistent TMC2209 sense resistor")
    settings["tmc2209_sense_resistor"] = resistors.pop()
    light = config.get("output_pin caselight", {})
    if "value" in light:
        value = _number(light, "value")
        if value not in (0, 1):
            raise ValueError("Expected binary case light")
        settings["caselight_on"] = bool(value)
    calibration = {}
    for name in ("extruder", "heater_bed", "heater_generic chamber"):
        if name == "heater_generic chamber" and not chamber:
            continue
        _check(config, name, control="pid")
        calibration[name] = {key: _number(config[name], key) for key in PID_KEYS}
    if "input_shaper" in config:
        shaper = config["input_shaper"]
        if not isinstance(shaper, dict):
            raise ValueError("Invalid input shaper")
        values = {}
        for axis in "xy":
            for key in ("shaper_type_", "shaper_freq_", "damping_ratio_"):
                field = key + axis
                if field in shaper:
                    values[field] = (_text if key == "shaper_type_" else _number)(shaper, field)
        if values:
            calibration["input_shaper"] = values
    if include_model:
        if beacon.get("default_model_name", "default") != "default":
            raise ValueError("Expected the default Beacon model")
        model = config.get("beacon model default")
        values = {
            "serial": serial,
            "model_temp": _number(model, "model_temp"),
            "model_offset": _number(model, "model_offset"),
        }
        for key in ("model_coef", "model_domain", "model_range"):
            items = _text(model, key).split(",")
            if len(items) > 10:
                raise ValueError("Unexpected Beacon model length")
            values[key] = [_number({key: v}, key) for v in items]
        calibration["beacon model default"] = values
    settings["calibration"] = calibration
    files = _files(**settings)
    _wiring(config, files["printer.cfg"])
    boxes = _boxes(config)
    # Validate the wiring above, but omit the stock clocked ADXL345 protocol.
    # Saved input shaping remains usable without the live accelerometer.
    settings["adxl345"] = False
    if out is not None:
        render(out, **settings)
    return {
        "probe": "beacon",
        "part_fan": settings["part_fan"],
        "chamber": chamber,
        "adxl345": settings["adxl345"],
        "hall": settings["hall_raw"] is not None,
        "calibration": sorted(calibration),
        "stock_boxes": boxes,
        "profile_written": out is not None,
    }
