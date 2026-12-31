"""Produce a file-name and device-identity free view of Moonraker object status."""

from __future__ import annotations

import math

from .job import JOB_REASONS, SLOT, TOOL

HEATERS = ("extruder", "heater_bed", "heater_generic chamber")
SENSORS = (
    "temperature_sensor hotend_probe",
    "temperature_sensor bed_probe",
    "temperature_sensor chamber_guard",
    "temperature_sensor Chamber_Thermal_Protection_Sensor",
    "temperature_sensor chamber_probe",
    "temperature_sensor host",
    "temperature_sensor mainboard_mcu",
    "temperature_sensor toolhead_mcu",
    "temperature_sensor beacon_coil",
)
CONTROLLERS = {
    "mcu": ("stm32f103xe", 72_000_000, "PB7,PB6"),
    "mcu U_1": ("stm32f401xc", 84_000_000, "PA10,PA9"),
}
FANS = (
    "fan",
    "fan_generic cooling_fan",
    "fan_generic auxiliary_cooling_fan",
    "fan_generic chamber_circulation_fan",
    "heater_fan chamber_heater_fan",
    "heater_fan hotend_fan",
    "heater_fan hotend_fan2",
    "heater_fan hotend_fan3",
    "temperature_fan cpu_fan",
    "temperature_fan adaptive_board_fan",
)
DRIVERS = (
    "tmc2240 stepper_x",
    "tmc2240 stepper_y",
    "tmc2209 stepper_z",
    "tmc2209 stepper_z1",
    "tmc2209 extruder",
)
FILAMENT = (
    "filament_switch_sensor filament",
    "filament_switch_sensor fila",
    "filament_motion_sensor box_motion_sensor",
    "hall_filament_width_sensor",
)
BUTTONS = ("gcode_button filament", "gcode_button primary_input", "gcode_button contact_input")
OUTPUTS = ("output_pin caselight", "output_pin beeper", "output_pin sound", "output_pin ctlyd")
OBJECTS = (
    "webhooks",
    "print_stats",
    "toolhead",
    "bed_mesh",
    "z_tilt",
    "probe",
    "beacon",
    "mcu",
    "mcu U_1",
    "pause_resume",
    "gcode_macro M600",
    "plus4_tools",
    "plus4_job",
    "plus4_panel",
    *HEATERS,
    *SENSORS,
    *FANS,
    *FILAMENT,
    *DRIVERS,
    *BUTTONS,
    *OUTPUTS,
)


def number(value):
    if type(value) in (float, int) and -1e9 < value < 1e9 and math.isfinite(value):
        return value
    return None


def flag(value):
    return value if type(value) is bool else None


def _preflight(data):
    if not data:
        return None
    status = {}
    for key in ("required_tools", "missing_tools", "reasons", "remaining_tools", "refill_tools"):
        if key in ("remaining_tools", "refill_tools") and key not in data:
            continue
        items = data.get(key)
        if not isinstance(items, list) or len(items) > 16:
            return None
        for item in items:
            if type(item) is not str or not (
                item in JOB_REASONS if key == "reasons" else TOOL.fullmatch(item)
            ):
                return None
        status[key] = list(items)
    change = data.get("next_change")
    if isinstance(change, dict) and data.get("checked") is True and data.get("ok") is True:
        command, slot, line = change.get("command"), change.get("slot"), change.get("line")
        if (
            type(line) is int
            and line > 0
            and (
                (command == "M600" and slot is None)
                or (
                    command in status.get("remaining_tools", ())
                    and command in status["required_tools"]
                    and type(slot) is str
                    and SLOT.fullmatch(slot)
                )
            )
        ):
            status["next_change"] = {"command": command, "slot": slot, "line": line}
    minutes = data.get("slicer_remaining_minutes")
    if type(minutes) is int and 0 <= minutes < 600000:
        status["slicer_remaining_minutes"] = minutes
    tool, slot, line = data.get("initial_tool"), data.get("initial_slot"), data.get("issue_line")
    if tool is not None and (type(tool) is not str or not TOOL.fullmatch(tool)):
        return None
    if slot is not None and (type(slot) is not str or not SLOT.fullmatch(slot)):
        return None
    if line is not None and (type(line) is not int or line < 1):
        return None
    return {
        **status,
        "initial_tool": tool,
        "initial_slot": slot,
        "issue_line": line,
        "checked": flag(data.get("checked")),
        "ok": flag(data.get("ok")),
    }


def controller_checks(data: dict) -> dict:
    """Expose only a comparison with this profile, never device-supplied identifiers."""
    checks = {}
    for name, (model, clock, uart) in CONTROLLERS.items():
        constants = data.get(name, {}).get("mcu_constants")
        if not isinstance(constants, dict):
            constants = {}
        expected = {
            "MCU": model,
            "CLOCK_FREQ": clock,
            "SERIAL_BAUD": 500000,
            "RESERVE_PINS_serial": uart,
        }
        checks[name] = {
            key: None
            if constants.get(key) is None
            else str(constants[key]).lower() == str(value).lower()
            for key, value in expected.items()
        }
    return checks


def assess(status: dict) -> dict:
    """Summarise a printer.objects.query status object. Ready describes telemetry only."""
    data = {k: v for k, v in status.items() if k in OBJECTS and isinstance(v, dict)}

    def enum(obj, key, values):
        value = data.get(obj, {}).get(key)
        return value if value in values else "unknown"

    host = enum("webhooks", "state", ("ready", "error", "shutdown", "startup"))
    state = enum(
        "print_stats", "state", ("standby", "printing", "paused", "complete", "cancelled", "error")
    )
    axes = data.get("toolhead", {}).get("homed_axes")
    sensors = {k: number(data[k].get("temperature")) for k in SENSORS if k in data}
    heaters = {
        k: {f: number(data[k].get(f)) for f in ("temperature", "target", "power")}
        for k in HEATERS
        if k in data
    }
    fans = {k: {f: number(data[k].get(f)) for f in ("speed", "rpm")} for k in FANS if k in data}
    filament = {
        k: {f: flag(data[k].get(f)) for f in ("enabled", "filament_detected")}
        for k in FILAMENT
        if k in data
    }
    drivers = {k: number(data[k].get("run_current")) for k in DRIVERS if k in data}
    hall = data.get("hall_filament_width_sensor")
    if hall is not None:
        filament["hall_filament_width_sensor"].update(
            diameter=number(hall.get("Diameter")),
            raw=number(hall.get("Raw")),
            flow_compensation=flag(hall.get("flow_compensation_enabled")),
        )
    matrix = data.get("bed_mesh", {}).get("mesh_matrix")
    controllers = controller_checks(data)
    beacon = data.get("beacon", {})
    model = beacon.get("model")
    tools = data.get("plus4_tools", {})
    tool, slot = tools.get("pending_tool"), tools.get("pending_slot")
    if not (
        type(tool) is str and TOOL.fullmatch(tool) and type(slot) is str and SLOT.fullmatch(slot)
    ):
        tool = slot = None
    missing, warnings = [], []
    for name, checks in controllers.items():
        for field, matches in checks.items():
            if matches is False:
                warnings.append(f"{name} {field} differs from the X-7 profile")
    if host != "ready":
        warnings.append("Klipper is not ready")
    if state == "error":
        warnings.append("Print error reported")
    for k in ("webhooks", "mcu", "mcu U_1", "toolhead"):
        if k not in data:
            missing.append(k)
    for name, channels in (
        ("hotend", ("extruder", "temperature_sensor hotend_probe")),
        ("bed", ("heater_bed", "temperature_sensor bed_probe")),
        ("chamber", ("heater_generic chamber", "temperature_sensor chamber_probe")),
        (
            "chamber guard",
            (
                "temperature_sensor chamber_guard",
                "temperature_sensor Chamber_Thermal_Protection_Sensor",
            ),
        ),
    ):
        if not any(number(data.get(k, {}).get("temperature")) is not None for k in channels):
            missing.append(name)
    for k, fields in heaters.items():
        if fields["target"] is None or fields["temperature"] is None:
            warnings.append(f"Incomplete heater telemetry for {k}")
    if (heaters.get("heater_generic chamber", {}).get("target") or 0) > 0:
        position = data.get("toolhead", {}).get("position")
        z = (
            number(position[2])
            if isinstance(position, (list, tuple)) and len(position) > 2
            else None
        )
        if axes != "xyz" or z is None or z >= 270:
            warnings.append("Chamber heat requested without confirmed Z clearance")
    return {
        "ready": not (missing or warnings),
        "webhooks": host,
        "state": state,
        "homed_axes": "".join(c for c in "xyz" if isinstance(axes, str) and c in axes),
        "paused": flag(data.get("pause_resume", {}).get("is_paused")),
        "filament_change_pending": flag(data.get("gcode_macro M600", {}).get("pending")),
        "pending_tool": tool,
        "pending_slot": slot,
        "job_preflight": _preflight(data.get("plus4_job")),
        "probe": "beacon" if "beacon" in data else "probe" if "probe" in data else "unknown",
        "beacon_model_loaded": (
            bool(isinstance(model, str) and model.strip()) if "model" in beacon else None
        ),
        "controllers": controllers,
        "tilt_applied": flag(data.get("z_tilt", {}).get("applied")),
        "mesh_loaded": bool(isinstance(matrix, list) and matrix and matrix[0]),
        "heaters": heaters,
        "sensors": sensors,
        "filament": filament,
        "fans": fans,
        "drivers": drivers,
        "inputs": {k: enum(k, "state", ("PRESSED", "RELEASED")) for k in BUTTONS if k in data},
        "outputs": {k: number(data[k].get("value")) for k in OUTPUTS if k in data},
        "missing": missing,
        "warnings": warnings,
    }
