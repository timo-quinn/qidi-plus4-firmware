"""Render a Moonraker object snapshot as page-local stock screen properties."""

from __future__ import annotations

import re
from collections.abc import Mapping
from math import inf

from unofficial.box import status_report

from .protocol import END

HEATERS = ("extruder", "heater_bed", "heater_generic chamber")
PROBES = (
    "temperature_sensor hotend_probe",
    "temperature_sensor bed_probe",
    "temperature_sensor chamber_probe",
)
FANS = (
    ("fan_generic cooling_fan", "fan", "output_pin fan0"),
    ("fan_generic auxiliary_cooling_fan", "output_pin fan2"),
    ("fan_generic chamber_circulation_fan", "output_pin fan3"),
)
PANEL_OBJECTS = (
    "webhooks",
    *HEATERS,
    *PROBES,
    *(name for group in FANS for name in group),
    "print_stats",
    "display_status",
    "virtual_sdcard",
    "gcode_move",
)
_SWITCH = "filament_switch_sensor filament"
PANEL_213_OBJECTS = (
    *PANEL_OBJECTS,
    "pause_resume",
    "gcode_macro M600",
    _SWITCH,
    "plus4_box_guard",
    "plus4_tools",
    "plus4_job",
    *(f"plus4_box box{i}" for i in range(1, 5)),
)
OBJECTS = (
    *PANEL_213_OBJECTS,
    "box_extras",
    "multi_color_controller",
    *(f"aht10 box{i}" for i in range(1, 5)),
    *(f"aht20_f heater_box{i}" for i in range(1, 5)),
)
PAGES = {
    3: "main",
    17: "printing",
    35: "control",
    99: "bed/chamber",
    100: "bed/chamber",
    135: "drying",
}


def _object(data: Mapping, key: str) -> Mapping:
    obj = data.get(key)
    return obj if isinstance(obj, Mapping) else {}


def _number(value, upper: int = 999):
    # Reject booleans, strings, NaN, infinities, sentinel values and outliers.
    if type(value) in (float, int) and 0 <= value <= upper:
        return value
    return None


def passive_chamber(status: Mapping) -> bool:
    return (
        HEATERS[2] not in status
        and _number(_object(status, PROBES[2]).get("temperature")) is not None
    )


def _drying(status: Mapping, box: int | None) -> dict:
    # The page's selected Box is local UI state. Never infer it from the
    # array length or assume the first Box is selected.
    if box is None:
        return {}
    if type(box) is not int or not 1 <= box <= 4:
        raise ValueError("Box must be an integer from 1 to 4")
    report = status_report(dict(status))
    if report["backend"] == "none":
        sensor = _object(status, f"aht20_f heater_box{box}")
    else:
        sensor = next((b for b in report["boxes"] if b["box"] == box), {})
    humidity, temperature = sensor.get("humidity"), sensor.get("temperature")
    if _number(humidity, 100) is None or _number(temperature, 150) is None:
        return {}
    return {"t0": int(humidity), "t1": int(temperature)}


_TOOLS = tuple(f"T{i}" for i in range(16))
_SLOTS = tuple(f"slot{i}" for i in range(16))
_TITLE_LIMIT = 48


def _tool_mapping(tools: Mapping) -> Mapping:
    mapping = _object(tools, "mapping")
    if (
        not 1 <= len(mapping) <= 16
        or any(k not in _TOOLS or v not in _SLOTS for k, v in mapping.items())
        or len(set(mapping.values())) != len(mapping)
    ):
        return {}
    return mapping


def _lane_label(slot: str) -> str:
    box, lane = divmod(_SLOTS.index(slot), 4)
    return f"Box {box + 1}{'ABCD'[lane]}"


def _filament(status: Mapping) -> bool | None:
    switch = _object(status, _SWITCH)
    detected = switch.get("filament_detected")
    if switch.get("enabled") is True and type(detected) is bool:
        return detected
    return None


def _box_warning(status: Mapping, guard: Mapping) -> str:
    # Only the guard can diagnose a stall. Do not infer it from a stationary
    # encoder, extrusion distance or an untrusted status message.
    if guard.get("reason") != "motion_stall" or guard.get("motion_active", False) is not False:
        return "Check Box runout"
    if "motion_distance" in guard or "motion_advance" in guard:
        limit, advance = guard.get("motion_distance"), guard.get("motion_advance")
        if (
            type(limit) not in (int, float)
            or type(advance) not in (int, float)
            or not 0 < limit <= advance < inf
        ):
            return "Check Box runout"
    lost = guard.get("lost_slot")
    tools = _object(status, "plus4_tools")
    if lost not in _SLOTS or (
        "plus4_tools" in status
        and (tools.get("active_tool") is not None or lost not in _tool_mapping(tools).values())
    ):
        return "Check Box motion"
    return f"Check {_lane_label(lost)} motion"


def _uninterrupted(status: Mapping) -> bool:
    return (
        _object(status, "webhooks").get("state") == "ready"
        and _object(status, "print_stats").get("state") == "printing"
        and _object(status, "virtual_sdcard").get("is_active") is True
        and _object(status, "pause_resume").get("is_paused") is False
        and _object(status, "gcode_macro M600").get("pending") is False
        and (_SWITCH not in status or _filament(status) is True)
    )


def active_tool_label(status: Mapping) -> str | None:
    """Identify the armed tool only during a confirmed, uninterrupted SD print."""
    guard = _object(status, "plus4_box_guard")
    tools = _object(status, "plus4_tools")
    tool, slot = tools.get("active_tool"), guard.get("slot")
    if (
        not _uninterrupted(status)
        or guard.get("state") != "armed"
        or guard.get("latched") is not False
        or guard.get("lost_slot") is not None
        or guard.get("pause_requested", False) is not False
        or guard.get("reason") is not None
        or tools.get("pending_tool", False) is not None
        or tools.get("pending_slot", False) is not None
        or tool not in _TOOLS
        or slot not in _SLOTS
        or _tool_mapping(tools).get(tool) != slot
    ):
        return None
    return f"T{_TOOLS.index(tool)} {_lane_label(slot)}"


def _valid_forecast(job: Mapping, mapping: Mapping) -> bool:
    for key in ("required_tools", "remaining_tools", "refill_tools"):
        items = job.get(key)
        if (
            not isinstance(items, list)
            or len(items) > 16
            or any(type(t) is not str or t not in mapping for t in items)
            or len(set(items)) != len(items)
        ):
            return False
    return set(job["refill_tools"]) <= set(job["remaining_tools"]) <= set(job["required_tools"])


def next_change_label(status: Mapping) -> str | None:
    """Only project known SD commands, never source text or arbitrary labels."""
    job = _object(status, "plus4_job")
    change = _object(job, "next_change")
    line = change.get("line")
    if (
        job.get("checked") is not True
        or job.get("ok") is not True
        or type(line) is not int
        or line < 1
        or not _uninterrupted(status)
    ):
        return None
    command, slot = change.get("command"), change.get("slot")
    if "plus4_tools" in status and not active_tool_label(status):
        return None
    if command == "M600" and slot is None:
        return "Next M600"
    tools = _object(status, "plus4_tools")
    mapping = _tool_mapping(tools)
    if command not in _TOOLS or slot not in _SLOTS or mapping.get(command) != slot:
        return None
    if not _valid_forecast(job, mapping):
        return None
    active = tools.get("active_tool")
    if next((t for t in job["remaining_tools"] if t != active), None) != command:
        return None
    return f"Next {command} {_lane_label(slot)}"


def refill_warning(status: Mapping) -> str | None:
    """Only annotate an uninterrupted job with a confirmed empty future lane."""
    job = _object(status, "plus4_job")
    if job.get("checked") is not True or job.get("ok") is not True or not active_tool_label(status):
        return None
    tools = _object(status, "plus4_tools")
    mapping = _tool_mapping(tools)
    if not _valid_forecast(job, mapping):
        return None
    for tool in job["remaining_tools"]:
        if tool == tools["active_tool"] or tool not in job["refill_tools"]:
            continue
        slot = mapping[tool]
        number, lane = divmod(_SLOTS.index(slot), 4)
        box = _object(status, f"plus4_box box{number + 1}")
        bits = box.get("present")
        if (
            box.get("online") is True
            and isinstance(bits, list)
            and len(bits) == 4
            and all(type(bit) is bool for bit in bits)
            and not bits[lane]
        ):
            return f"{_lane_label(slot)} empty ({tool} needed later)"
    return None


def _transfer_prompt(status, tools, mapping, tool, slot):
    """Cross-check the host's stage against the same page refresh."""
    target = f"{tool} {_lane_label(slot)}"
    check = f"Check {tool} - {_lane_label(slot)}"
    stage, source = tools["change_stage"], tools.get("source_slot")
    if source not in mapping.values() or source == slot:
        return check
    if stage == "settling":
        return f"Wait for pause - {target}"
    number, lane = divmod(_SLOTS.index(slot), 4)
    box = _object(status, f"plus4_box box{number + 1}")
    bits, path = box.get("present"), box.get("path_occupied")
    guard = _object(status, "plus4_box_guard")
    armed = guard.get("slot")
    filament = _filament(status)
    if (
        box.get("online") is not True
        or not isinstance(bits, list)
        or len(bits) != 4
        or any(type(bit) is not bool for bit in bits)
        or type(path) is not bool
        or filament is None
    ):
        return check
    required = {_SLOTS.index(s) // 4 for s in mapping.values()}
    occupied = []
    for index in range(4):
        name = f"plus4_box box{index + 1}"
        if index not in required and name not in status:
            continue
        other = _object(status, name)
        if other.get("online") is not True or type(other.get("path_occupied")) is not bool:
            return check
        if other["path_occupied"]:
            occupied.append(index)
    origin = _SLOTS.index(source) // 4
    if len(occupied) > 1 or any(index not in (origin, number) for index in occupied):
        return check
    if not bits[lane]:
        if stage == "refill" and armed != slot:
            return f"Refill {tool} - {_lane_label(slot)}"
        return check
    if stage == "release" and armed in (None, source) and occupied == [origin]:
        return f"Check {_lane_label(source)} path - Next {target}"
    if occupied and occupied != [number]:
        return check
    if armed == slot:
        if stage == "armed" and path and filament:
            return f"{tool} - Check resume"
        return check
    if guard.get("state") != "runout" or guard.get("reason") not in ("changed", "path", "filament"):
        return check
    if stage == "load" and not path:
        return f"Load {tool} - {_lane_label(slot)}"
    if path and not filament and stage == "filament":
        return f"Check filament - {target}"
    if path and filament:
        if stage == "stabilizing":
            return f"Wait for sensors - {target}"
        if stage == "confirm":
            return f"Verify {target} - Arm {slot}"
    return check


def pause_prompt(status: Mapping) -> str | None:
    """Describe a confirmed manual intervention without passing through messages or labels."""
    if (
        _object(status, "webhooks").get("state") != "ready"
        or _object(status, "print_stats").get("state") != "paused"
        or _object(status, "pause_resume").get("is_paused") is not True
        or _object(status, "virtual_sdcard").get("is_active") is not False
    ):
        return None

    guard = _object(status, "plus4_box_guard")
    state, latch, armed = guard.get("state"), guard.get("latched"), guard.get("slot")
    runout = state == "runout" and latch is True and guard.get("slot", False) is None
    if "plus4_box_guard" in status and not (
        runout
        or (state == "armed" and latch is False and armed in _SLOTS)
        or (state == "disarmed" and latch is False and armed is None)
    ):
        return None
    if not runout and (guard.get("lost_slot") is not None or guard.get("reason") == "motion_stall"):
        return None
    warning = _box_warning(status, guard) if runout else None
    filament = _filament(status)
    if filament is False:
        warning = "Check printer filament"
    if _object(status, "gcode_macro M600").get("pending") is not True:
        return warning
    if "plus4_tools" not in status:
        return warning or "M600 - Change filament"

    tools = _object(status, "plus4_tools")
    mapping = _tool_mapping(tools)
    if state not in ("armed", "runout") or not mapping:
        return warning
    active = next((name for name, lane in mapping.items() if lane == armed), None)
    if (armed is not None and active is None) or tools.get("active_tool", active) != active:
        return warning
    tool, slot = tools.get("pending_tool", False), tools.get("pending_slot", False)
    if tool is None and slot is None:
        return warning or "M600 - Change filament"
    if tool not in _TOOLS or slot not in _SLOTS or mapping.get(tool) != slot:
        return warning
    if "change_stage" in tools:
        return _transfer_prompt(status, tools, mapping, tool, slot)
    # Older hosts lack a stage. Preserve their original change prompts.
    # A supervised manual change can trip the guard as the old spool is removed.
    label = f"T{_TOOLS.index(tool)}"
    verify = runout or (_SWITCH in status and filament is not True)
    number, lane = divmod(_SLOTS.index(slot), 4)
    name = f"plus4_box box{number + 1}"
    if name in status:
        box = _object(status, name)
        bits = box.get("present")
        if (
            box.get("online") is not True
            or not isinstance(bits, list)
            or len(bits) != 4
            or any(type(bit) is not bool for bit in bits)
        ):
            verify = True
        elif not bits[lane]:
            if not verify and armed != slot:
                return f"Refill {label} - {_lane_label(slot)}"
            verify = True
    if armed == slot and not verify:
        return f"{label} - Check resume"
    verb = "Check" if verify else "Load"
    return f"{verb} {label} - {_lane_label(slot)}"


def _printing(status: Mapping, panel: str | None) -> dict:
    widgets = {}
    stats = _object(status, "print_stats")
    info = _object(stats, "info")
    move = _object(status, "gcode_move")
    elapsed = _number(stats.get("print_duration"), 9999 * 3600)
    if elapsed is not None:
        minutes = int(elapsed) // 60
        widgets["t0"] = f"{minutes // 60}h{minutes % 60}m"
    progress = _number(_object(status, "display_status").get("progress"), 1)
    if panel == "2.1.3" and stats.get("state") in ("printing", "paused"):
        # Mark the linear estimate explicitly. Avoid extrapolating from
        # early startup or using byte position when progress is unavailable.
        widgets["t1"] = widgets["t4"] = ""
        job = _object(status, "plus4_job")
        minutes = job.get("slicer_remaining_minutes")
        if (
            job.get("checked") is True
            and job.get("ok") is True
            and type(minutes) is int
            and 0 <= minutes < 600000
        ):
            widgets["t1"] = f"{minutes // 60}h{minutes % 60}m"
        elif elapsed and progress is not None and progress >= 0.01:
            remaining = int(elapsed * (1 - progress) / progress) // 60
            if remaining < 10000 * 60:
                widgets["t1"] = f"~{remaining // 60}h{remaining % 60}m"
        origin = move.get("homing_origin")
        if isinstance(origin, (list, tuple)) and len(origin) == 4:
            z = origin[2]
            if type(z) in (int, float) and -999 <= z <= 999:
                widgets["t4"] = f"{z:.3f}"
    if progress is None:
        progress = _number(_object(status, "virtual_sdcard").get("progress"), 1)
    if progress is not None:
        widgets["t7"] = f"{int(progress * 100)}%"
    speed = _number(move.get("speed"), 120000)
    factor = _number(move.get("speed_factor"), 10)
    flow = _number(move.get("extrude_factor"), 10)
    if flow is not None:
        widgets["t2"] = int(flow * 100 + 0.5)
    if factor is not None:
        widgets["t3"] = int(factor * 100 + 0.5)
        if speed is not None:
            widgets["n3"] = int(speed) * widgets["t3"] // 6000
    prompt = pause_prompt(status) if panel == "2.1.3" else None
    filename = stats.get("filename")
    warning = refill_warning(status) if panel == "2.1.3" else None
    if prompt:
        widgets["t5"] = prompt
    elif warning:
        widgets["t5"] = f"{active_tool_label(status)} - {warning}"
    elif panel == "2.1.3" and (
        stats.get("state") not in ("printing", "paused") or not isinstance(filename, str)
    ):
        widgets["t5"] = ""
    elif isinstance(filename, str):
        base = filename.replace("\\", "/").rsplit("/", 1)[-1]
        label = active_tool_label(status) if panel == "2.1.3" and base else None
        upcoming = next_change_label(status) if panel == "2.1.3" and base else None
        prefix = "".join(f"{part} - " for part in (label, upcoming) if part)
        name = re.sub(r"[^A-Za-z0-9_. +()-]", "_", base[: _TITLE_LIMIT - len(prefix)])
        widgets["t5"] = prefix + name
    current = _number(info.get("current_layer"), 100000)
    total = _number(info.get("total_layer"), 100000)
    if type(current) is int:
        widgets["n4"] = current
    if type(total) is int:
        widgets["t6"] = f"/{total}"
    if (
        panel == "2.1.3"
        and stats.get("state") in ("printing", "paused")
        and info.get("current_layer", False) is None
        and info.get("total_layer", False) is None
    ):
        # Pinned Klipper resets both fields to null for a new, unnumbered
        # job. Reset the numeric counter and remove the previous total.
        widgets["n4"], widgets["t6"] = 0, ""
    return widgets


def render(
    status: Mapping, page: int = 3, *, box: int | None = None, panel: str | None = None
) -> tuple[bytes, ...]:
    """Return page-local assignments. The 2.1.3 print title is explicitly reset if absent."""
    if not isinstance(status, Mapping):
        raise TypeError("Expected Moonraker's status object")
    if type(page) is not int or page not in PAGES:
        return ()
    if "webhooks" in status and _object(status, "webhooks").get("state") != "ready":
        return ()

    widgets = {}
    if page == 135:
        widgets.update(_drying(status, box))
    else:
        for index, name in enumerate(HEATERS):
            heater = _object(status, name)
            current = _number(heater.get("temperature"))
            if name not in status:
                current = _number(_object(status, PROBES[index]).get("temperature"))
            target = _number(heater.get("target"))
            if page in (99, 100):
                if current is not None and index in (1, 2):
                    widgets["t11" if index == 1 else "t13"] = int(current + 0.5)
                continue
            if current is not None:
                widgets[f"n{index}"] = int(current + 0.5)
            if target is not None and page == 35:
                widgets[f"n{index + 3}"] = int(target + 0.5)
            if target is not None and page == 17:
                widgets[f"t{index + 8}"] = f"/{int(target + 0.5)}"
            elif panel == "2.1.3" and index == 2 and passive_chamber(status):
                # Clear stale targets. The control page has a numeric field only.
                if page == 17:
                    widgets["t10"] = ""
                elif page == 35:
                    widgets["n5"] = 0
        if page == 35:
            for index, names in enumerate(FANS, 6):
                name = next((n for n in names if n in status), None)
                if name is None:
                    continue
                prop = "value" if name.startswith("output_pin ") else "speed"
                speed = _number(_object(status, name).get(prop), 1)
                if speed is not None:
                    widgets[f"n{index}"] = int(speed * 100 + 0.5)
        if page == 17:
            widgets.update(_printing(status, panel))

    frames = []
    for field, value in widgets.items():
        prop = f"val={value}" if field.startswith("n") else f'txt="{value}"'
        frames.append(f"{field}.{prop}".encode("ascii") + END)
    return tuple(frames)
