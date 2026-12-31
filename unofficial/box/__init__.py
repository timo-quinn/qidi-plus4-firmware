"""Moonraker status for independent and existing Plus4 Box hosts."""

from __future__ import annotations

import math
import re

from .plus4_box_motion import validate_motion_distance
from .plus4_tools import CHANGE_STAGES

OBJECTS = (
    "box_extras",
    "multi_color_controller",
    "plus4_box_guard",
    "plus4_box_indicators",
    "plus4_tools",
    *(f"box_stepper slot{i}" for i in range(16)),
    *(f"plus4_box box{i}" for i in range(1, 5)),
    *(f"plus4_box_air box{i}" for i in range(1, 5)),
    *(f"plus4_box_rfid reader{i}" for i in range(1, 9)),
    *(f"aht10 box{i}" for i in range(1, 5)),
    *(f"temperature_sensor heater_temp_{side}_box{i}" for i in range(1, 5) for side in "ab"),
)


def _obj(value):
    return value if isinstance(value, dict) else {}


def _at(values, index):
    return values[index] if isinstance(values, list) and index < len(values) else None


def _bit(value):
    return bool(value) if type(value) in (bool, int) and value in (0, 1) else None


def _active_low(value):
    bit = _bit(value)
    return None if bit is None else not bit


def _reading(value):
    if type(value) in (float, int) and -273.15 <= value <= 1000 and math.isfinite(value):
        return value
    return None


def _uint(value):
    return value if type(value) is int and value >= 0 else None


def _slot(value):
    return (
        value if isinstance(value, str) and re.fullmatch(r"slot(?:[0-9]|1[0-6])", value) else None
    )


def _reader(status, number):
    data = _obj(status.get(f"plus4_box_rfid reader{number}"))
    state = data.get("state")
    return {
        "reader": number,
        "state": state
        if state in ("idle", "reading", "verified", "identified", "failed")
        else None,
        "version": _uint(data.get("version")) if state in ("identified", "verified") else None,
        **(
            {"manufacturer": _uint(data.get("manufacturer")) if state == "verified" else None}
            if data.get("stationary_tags") is True
            else {}
        ),
        "material": _uint(data.get("material")) if state == "verified" else None,
        "color": _uint(data.get("color")) if state == "verified" else None,
    }


def motion_observation(guard):
    """Return only coherent observation counters from an unthresholded guard."""
    sample = guard.get("motion_observation")
    if not isinstance(sample, dict) or guard.get("motion_distance", False) is not None:
        return None
    counts = {key: _uint(sample.get(key)) for key in ("samples", "edges", "multiple_edge_samples")}
    peak = sample.get("max_advance")
    if None in counts.values() or type(peak) not in (int, float) or not 0 <= peak < math.inf:
        return None
    intervals = max(0, counts["samples"] - 1)
    multiple = counts["multiple_edge_samples"]
    if (
        multiple > intervals
        or 2 * multiple > counts["edges"]
        or (not multiple and counts["edges"] > intervals)
        or (not intervals and peak != 0)
    ):
        return None
    return {**counts, "max_advance": peak}


def _guard(data):
    if not isinstance(data, dict):
        return None
    state = data.get("state")
    reason = data.get("reason")
    slot = _slot(data.get("slot"))
    result = {
        "state": state if state in ("armed", "runout", "disarmed") else None,
        "slot": slot if state == "armed" and slot != "slot16" else None,
        "reason": reason
        if reason
        in ("gap", "filament", "offline", "path", "changed", "pause_failed", "motion_stall")
        else None,
        "latched": _bit(data.get("latched")),
        "pause_requested": _bit(data.get("pause_requested")),
    }
    if "motion_distance" in data:
        lost = _slot(data.get("lost_slot"))
        advance = data.get("motion_advance")
        try:
            distance = validate_motion_distance(data["motion_distance"])
            if not (type(advance) in (int, float) and advance >= 0 and math.isfinite(advance)):
                advance = None
        except (ValueError, OverflowError):
            distance = advance = None
        result.update(
            lost_slot=lost if state == "runout" and lost != "slot16" else None,
            motion_distance=distance,
            motion_advance=advance,
            motion_active=_bit(data.get("motion_active")),
        )
        if "motion_observation" in data:
            result["motion_observation"] = motion_observation(data)
    return result


def _tools(data):
    if not isinstance(data, dict):
        return None
    mapping = _obj(data.get("mapping"))
    if not mapping or any(
        not isinstance(tool, str)
        or not re.fullmatch("T(?:[0-9]|1[0-5])", tool)
        or _slot(slot) in (None, "slot16")
        for tool, slot in mapping.items()
    ):
        return None
    if len(set(mapping.values())) != len(mapping):
        return None
    active, pending = data.get("active_tool"), data.get("pending_tool")
    for name in (active, pending):
        if name is not None and (not isinstance(name, str) or name not in mapping):
            return None
    if data.get("pending_slot") != mapping.get(pending):
        return None
    result = {
        "mapping": mapping.copy(),
        "active_tool": active,
        "pending_tool": pending,
        "pending_slot": mapping.get(pending),
    }
    if "source_slot" in data:
        source = data["source_slot"]
        if (pending and (source not in mapping.values() or source == mapping[pending])) or (
            not pending and source is not None
        ):
            return None
        result["source_slot"] = source
    if "change_stage" in data:
        stage = data["change_stage"]
        result["change_stage"] = stage if pending and stage in CHANGE_STAGES else None
    return result


def _indicators(data):
    data = _obj(data)
    state = data.get("state")
    white, red = data.get("white_slot"), data.get("red_slot")
    if (
        state not in ("off", "armed", "runout", "change", "verify", "ready", "refill")
        or ("white_slot" not in data or "red_slot" not in data)
        or (white is not None) != (state in ("armed", "change", "ready", "refill"))
        or (red is not None) != (state in ("runout", "change", "verify", "refill"))
        or (white is not None and white == red)
        or any(_slot(slot) in (None, "slot16") for slot in (white, red) if slot is not None)
    ):
        return None
    return {"state": state, "white_slot": white, "red_slot": red}


def status_report(status: dict) -> dict:
    """Summarize one complete printer.objects.query status, without guessing missing sensors."""
    status = _obj(status)
    controller = _obj(status.get("multi_color_controller"))
    extras = _obj(status.get("box_extras"))
    flat = _obj(controller.get("box"))
    operation = _obj(controller.get("operation"))
    loaded = _slot(extras.get("loaded_slot", flat.get("loaded_slot")))
    provisional = not flat and not extras.get("boxes")
    active = None if provisional else _slot(operation.get("active_slot"))
    native = any(f"plus4_box box{i}" in status for i in range(1, 5))
    stock = "box_extras" in status or "multi_color_controller" in status
    backend = "independent" if native else "stock" if stock else "none"
    issues = []
    if native and stock:
        issues.append("Multiple Box backends detected")
    if controller.get("box_warning_info"):
        issues.append("Controller reports Box warnings")
    # Active slot is the operation's selection. slot16 is the external path.
    # The last loaded lane is independent, even on an idle printer.
    adapter = {
        "loaded_slot": None if native else loaded,
        "active_slot": None if native else active,
        "busy": None
        if native or provisional
        else _bit(operation.get("box_button_state", extras.get("box_button_state"))),
        "extruder_present": None
        if native or provisional
        else _bit(controller.get("extruder_limit_state")),
    }
    boxes, slots = [], []
    for i in range(4):
        label = f"box{i + 1}"
        own = _obj(status.get("plus4_box " + label))
        data = _obj(_at(extras.get("boxes"), i))
        nested = _bit(data.get("is_online"))
        advertised = _bit(flat.get(f"box{i}_is_online"))
        if not native and None not in (nested, advertised) and nested != advertised:
            issues.append(f"{label} online indications disagree")
            continue
        if native:
            if "plus4_box " + label not in status:
                continue
            if _bit(own.get("online")) is not True:
                issues.append(f"{label} offline")
                continue
        elif (nested if nested is not None else advertised) is not True:
            continue

        values = {
            key: data.get(key, flat.get(f"box{i}_{key}"))
            for key in ("aht20_temp", "aht20_humidity", "hall_pulses", "dry_state")
        }

        aht = _obj(status.get(f"aht10 {label}"))
        path = _active_low(extras.get("b_endstop_state", flat.get("b_endstop_state")))
        humidity = _reading(aht.get("humidity") if native else values["aht20_humidity"])
        boxes.append(
            {
                "box": i + 1,
                "path_occupied": _bit(own.get("path_occupied")) if native else path,
                "motion_mode": "polling" if own.get("motion_mode") == "polling" else None,
                "auto_insert": _bit(own.get("auto_insert")),
                "motion_edges": _uint(own.get("motion_edges"))
                if native
                else _uint(values["hall_pulses"]),
                "temperature": _reading(aht.get("temperature") if native else values["aht20_temp"]),
                "humidity": humidity if humidity is not None and 0 <= humidity <= 100 else None,
                "heater_probes": [
                    _reading(
                        _obj(status.get(f"temperature_sensor heater_temp_{side}_{label}")).get(
                            "temperature"
                        )
                    )
                    for side in "ab"
                ],
                "drying": None if native else _bit(values["dry_state"]),
                "readers": [_reader(status, 2 * i + offset) for offset in (1, 2)] if native else [],
            }
        )
        for lane in range(4):
            idx = 4 * i + lane
            slot = f"slot{idx}"
            stepper = _obj(status.get("box_stepper " + slot))
            record = _obj(_at(data.get("slots"), lane))
            if native:
                present = _bit(_at(own.get("present"), lane))
            else:
                present = _active_low(stepper.get("runout_button"))
            if present is None:
                issues.append(f"{slot} presence unknown")
            slots.append(
                {
                    "slot": slot,
                    "label": f"{i + 1}{'ABCD'[lane]}",
                    "present": present,
                    "presence_changes": _uint(_at(own.get("lane_changes"), lane))
                    if native
                    else None,
                    "loaded": None if adapter["loaded_slot"] is None else slot == loaded,
                    "rfid": None if native else _bit(record.get("info_from_rfid")),
                    "material": None if native else _uint(record.get("type")),
                    "color_rgb": None if native else _uint(record.get("color_rgb")),
                }
            )
    if stock and not native:
        if provisional:
            issues.append("Waiting for Box adapter status")
        elif controller.get("box_count", len(boxes)) != len(boxes):
            issues.append("Controller count differs from online Boxes")
    return {
        "backend": backend,
        "box_count": len(boxes),
        "boxes": boxes,
        "slots": slots,
        "adapter": adapter,
        "guard": _guard(status.get("plus4_box_guard")),
        "indicators": _indicators(status.get("plus4_box_indicators")),
        "tools": _tools(status.get("plus4_tools")),
        "issues": issues,
    }
