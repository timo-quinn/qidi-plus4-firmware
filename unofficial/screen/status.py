"""Render a Moonraker object snapshot as page-local stock screen properties."""

from __future__ import annotations

import re
from collections.abc import Mapping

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
OBJECTS = (
    *PANEL_OBJECTS,
    "box_extras",
    "multi_color_controller",
    *(f"plus4_box box{i}" for i in range(1, 5)),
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


def _printing(status: Mapping) -> dict:
    widgets = {}
    stats = _object(status, "print_stats")
    info = _object(stats, "info")
    move = _object(status, "gcode_move")
    elapsed = _number(stats.get("print_duration"), 9999 * 3600)
    if elapsed is not None:
        minutes = int(elapsed) // 60
        widgets["t0"] = f"{minutes // 60}h{minutes % 60}m"
    progress = _number(_object(status, "display_status").get("progress"), 1)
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
    filename = stats.get("filename")
    if isinstance(filename, str):
        base = filename.replace("\\", "/").rsplit("/", 1)[-1]
        widgets["t5"] = re.sub(r"[^A-Za-z0-9_. +()-]", "_", base[:48])
    current = _number(info.get("current_layer"), 100000)
    total = _number(info.get("total_layer"), 100000)
    if type(current) is int:
        widgets["n4"] = current
    if type(total) is int:
        widgets["t6"] = f"/{total}"
    return widgets


def render(status: Mapping, page: int = 3, *, box: int | None = None) -> tuple[bytes, ...]:
    """Return framed assignments only. Unknown pages and missing values produce no writes."""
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
            widgets.update(_printing(status))

    frames = []
    for field, value in widgets.items():
        prop = f"val={value}" if field.startswith("n") else f'txt="{value}"'
        frames.append(f"{field}.{prop}".encode("ascii") + END)
    return tuple(frames)
