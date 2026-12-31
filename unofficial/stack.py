"""Assemble and verify a static printer, Moonraker and optional Box profile."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from . import box, printer
from .box.config import DEVICE, mapping, render_config, validate_motion_distance
from .box.inventory import unique_keys
from .printer.profile import linked
from .printer.status import DRIVERS, controller_checks

BOX_CONTROLLERS = tuple(f"mcu mcu_box{i}" for i in range(1, 5))


def motion_matches(layout: dict, guard: dict) -> bool | None:
    """Compare the monitoring mode and limit. Neither establishes calibration."""
    expected = layout["motion_distance"]
    observed = guard.get("motion_distance")
    if layout["observe_motion"]:
        return box.motion_observation(guard) is not None
    if "motion_observation" in guard:
        return False
    if expected is None and observed is None:
        return None
    return type(observed) in (int, float) and observed == expected


def compare(layout: dict, status: dict) -> dict:
    """Compare the exposed object names and MCU constants, never USB serial numbers."""
    expected = {
        "webhooks",
        "toolhead",
        "mcu",
        "mcu U_1",
        "temperature_sensor host",
        "temperature_sensor mainboard_mcu",
        "temperature_sensor toolhead_mcu",
        "temperature_sensor chamber_guard",
    }
    observe = {
        "temperature_sensor hotend_probe",
        "temperature_sensor bed_probe",
        "gcode_button filament",
    }
    active = {
        "extruder",
        "heater_fan hotend_fan",
        "heater_fan hotend_fan3",
        "temperature_fan adaptive_board_fan",
        "heater_bed",
        "filament_switch_sensor filament",
        "fan",
        "pause_resume",
        "fan_generic auxiliary_cooling_fan",
        "fan_generic chamber_circulation_fan",
        "output_pin caselight",
        "output_pin beeper",
        "bed_mesh",
        "z_tilt",
    }
    known = set(printer.OBJECTS) | set(box.OBJECTS) | set(BOX_CONTROLLERS) | {"virtual_sdcard"}
    if layout["chamber"]:
        expected.update(("heater_generic chamber", "heater_fan chamber_heater_fan"))
    else:
        expected.add("temperature_sensor chamber_probe")
    if layout["hall"]:
        expected.add("hall_filament_width_sensor")
    if layout["stage"] == "diagnostics":
        expected.update(observe)
        if layout["probe"] == "stock":
            expected.update(("gcode_button primary_input", "gcode_button contact_input"))
    else:
        expected.update(active, DRIVERS)
        if layout["probe"] == "stock":
            expected.update(("probe", "gcode_button contact_input"))
        else:
            expected.add("beacon")
            # A Beacon host may also expose a generic probe adapter.
            known.difference_update(("probe", "temperature_sensor beacon_coil"))
        if layout["part_fan"] == "stock":
            expected.add("heater_fan hotend_fan2")
    if layout["operations"]:
        expected.update(("virtual_sdcard", "print_stats", "gcode_macro M600", "plus4_job"))
    elif layout["reader_probe"] or layout["air_test"]:
        expected.add("print_stats")
    if layout["runout_guard"]:
        expected.add("plus4_box_guard")
    if layout["panel_controls"]:
        expected.add("plus4_panel")
    if layout["tool_mapping"]:
        expected.add("plus4_tools")
    if layout["indicators"]:
        expected.add("plus4_box_indicators")
    objects = {key: value for key, value in status.items() if isinstance(value, dict)}
    mismatches = {
        name
        for name, checks in controller_checks(objects).items()
        if name in objects and not all(checks.values())
    }
    for n, controller in enumerate(BOX_CONTROLLERS, 1):
        base = {controller, f"plus4_box box{n}"}
        climate = {
            f"aht10 box{n}",
            f"temperature_sensor heater_temp_a_box{n}",
            f"temperature_sensor heater_temp_b_box{n}",
        }
        readers = {f"plus4_box_rfid reader{2 * n - 1}", f"plus4_box_rfid reader{2 * n}"}
        if n > layout["boxes"]:
            continue
        expected.update(base)
        if layout["environment"]:
            expected.update(climate)
        if layout["reader_probe"]:
            expected.update(readers)
        if layout["air_test"]:
            expected.add(f"plus4_box_air box{n}")
        if controller in objects:
            cfg = objects[controller].get("mcu_constants")
            if (
                not isinstance(cfg, dict)
                or cfg.get("MCU") != "stm32f401xc"
                or str(cfg.get("CLOCK_FREQ")) != "84000000"
                or cfg.get("RESERVE_PINS_USB") != "PA11,PA12"
                or "SERIAL_BAUD" in cfg
            ):
                mismatches.add(controller)
    return {
        **layout,
        "motion_distance_matches": motion_matches(layout, objects.get("plus4_box_guard", {})),
        "tool_mapping_matches": (
            objects.get("plus4_tools", {}).get("mapping") == layout["tool_mapping"]
            if layout["tool_mapping"]
            else None
        ),
        "missing": sorted(expected - objects.keys()),
        "unexpected": sorted((known - expected) & objects.keys()),
        "controller_mismatch": sorted(mismatches),
    }


def _files(
    profile: bytes,
    devices: list[str],
    *,
    retained_box: bool,
    environment: bool,
    reader_probe: bool,
    stationary_tags: bool,
    air_test: bool,
    panel_controls: bool,
    operations: bool,
    runout_guard: bool,
    tools: dict | None,
    indicators: bool,
    observe_motion: bool,
    motion_distance: float | None,
):
    if any(
        type(flag) is not bool
        for flag in (
            retained_box,
            environment,
            reader_probe,
            stationary_tags,
            air_test,
            panel_controls,
            operations,
            runout_guard,
            indicators,
            observe_motion,
        )
    ):
        raise ValueError("Stack options must be booleans")
    if retained_box and (
        not devices
        or reader_probe
        or air_test
        or json.loads(profile)["settings"]["stage"] != "diagnostics"
    ):
        raise ValueError("Retained Box requires sensor diagnostics only")
    if stationary_tags and (
        not reader_probe or json.loads(profile)["settings"]["stage"] != "diagnostics"
    ):
        raise ValueError("Stationary tags require --reader-probe and isolated diagnostics")
    if air_test and (not environment or json.loads(profile)["settings"]["stage"] != "diagnostics"):
        raise ValueError("Cold fan tests require --environment and diagnostics")
    if operations:
        settings = json.loads(profile)["settings"]
        heaters = {"extruder", "heater_bed"}
        if settings["chamber"]:
            heaters.add("heater_generic chamber")
        if (
            settings["stage"] != "commission"
            or not heaters <= settings.get("calibration", {}).keys()
        ):
            raise ValueError(
                "Operations require a commission profile with PID values for each enabled heater"
            )
    if runout_guard and not operations:
        raise ValueError("The Box runout guard requires operations")
    if panel_controls and not operations:
        raise ValueError("Panel controls require operations")
    if tools is not None and not runout_guard:
        raise ValueError("A tool map requires the Box runout guard")
    if indicators and not runout_guard:
        raise ValueError("Automatic Box indicators require the Box runout guard")
    motion_distance = validate_motion_distance(motion_distance)
    if observe_motion and (motion_distance is not None or not runout_guard):
        raise ValueError("Motion observation requires a Box guard without a motion limit")
    if motion_distance is not None and not runout_guard:
        raise ValueError("A motion distance requires the Box runout guard")
    if not isinstance(devices, list) or any(
        not isinstance(path, str)
        or not (match := DEVICE.fullmatch(path))
        or match[1] != ("QIDI_BOX_V1_1.1.1" if retained_box else "stm32f401xc")
        for path in devices
    ):
        if retained_box:
            raise ValueError("Expected retained QIDI Box devices only")
        raise ValueError("The combined profile requires independent Box firmware")
    if (environment or reader_probe or runout_guard) and not devices:
        raise ValueError("Box options require a device")
    manifest = {
        "profile_sha256": hashlib.sha256(profile).hexdigest(),
        "devices": devices,
        "environment": environment,
        "reader_probe": reader_probe,
    }
    # Preserve the format of existing observation-only stacks.
    if retained_box:
        manifest["retained_box"] = True
    if air_test:
        manifest["air_test"] = True
    if stationary_tags:
        manifest["stationary_tags"] = True
    if panel_controls:
        manifest["panel_controls"] = True
    if operations:
        manifest.update(operations=True, runout_guard=runout_guard)
    if tools is not None:
        manifest["tools"] = tools
    if indicators:
        manifest["indicators"] = True
    if motion_distance is not None:
        manifest["motion_distance"] = motion_distance
    if observe_motion:
        manifest["observe_motion"] = True
    files = {
        "stack.json": (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(),
        "moonraker.conf": (
            b"[server]\nhost: 127.0.0.1\nport: 7125\n"
            b"klippy_uds_address: ~/printer_data/comms/klippy.sock\n"
        ),
    }
    includes = ["[include printer/printer.cfg]"]
    if operations:
        includes.append("[include printer/operations.cfg]")
    if panel_controls:
        includes.append("[plus4_panel]")
    if devices:
        files["box.cfg"] = render_config(
            devices,
            environment=environment,
            reader_probe=reader_probe,
            stationary_tags=stationary_tags,
            air_test=air_test,
            runout_guard=runout_guard,
            tools=tools,
            indicators=indicators,
            motion_distance=motion_distance,
            observe_motion=observe_motion,
        ).encode()
        if (reader_probe or air_test) and not operations:
            # Reader idle checks need print_stats even without virtual_sdcard.
            includes.append("[print_stats]")
        includes.append("[include box.cfg]")
    files["printer.cfg"] = ("\n".join(includes) + "\n").encode()
    return files


def verify(out: Path) -> dict:
    """Check the entire generated tree and return a device-identity-free description."""
    if not out.is_dir() or linked(out):
        raise ValueError("Expected a rendered stack directory")
    printer.verify(out / "printer")
    profile = (out / "printer/profile.json").read_bytes()
    settings = json.loads(profile)["settings"]
    actual = {}
    for path in out.iterdir():
        if path.name == "printer":
            continue
        if (
            linked(path)
            or not path.is_file()
            or path.name not in {"stack.json", "printer.cfg", "moonraker.conf", "box.cfg"}
        ):
            raise ValueError("Unexpected stack entry")
        actual[path.name] = path.read_bytes()
    try:
        metadata = json.loads(actual["stack.json"], object_pairs_hook=unique_keys)
        devices = metadata["devices"]
        operations = metadata.get("operations", False)
        runout_guard = metadata.get("runout_guard", False)
        tools = metadata.get("tools")
        indicators = metadata.get("indicators", False)
        motion_distance = metadata.get("motion_distance")
        observe_motion = metadata.get("observe_motion", False)
        expected = _files(
            profile,
            devices,
            retained_box=metadata.get("retained_box", False),
            environment=metadata["environment"],
            reader_probe=metadata["reader_probe"],
            stationary_tags=metadata.get("stationary_tags", False),
            air_test=metadata.get("air_test", False),
            panel_controls=metadata.get("panel_controls", False),
            operations=operations,
            runout_guard=runout_guard,
            tools=tools,
            indicators=indicators,
            motion_distance=motion_distance,
            observe_motion=observe_motion,
        )
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid stack metadata") from exc
    if actual != expected:
        raise ValueError("Files differ from the rendered stack")
    return {
        "stage": settings["stage"],
        "probe": settings["probe"],
        "part_fan": settings["part_fan"],
        "chamber": settings["chamber"],
        "hall": settings["hall_raw"] is not None,
        "boxes": len(devices),
        **({"retained_box": True} if metadata.get("retained_box") else {}),
        "environment": metadata["environment"],
        "reader_probe": metadata["reader_probe"],
        "stationary_tags": metadata.get("stationary_tags", False),
        "air_test": metadata.get("air_test", False),
        "panel_controls": metadata.get("panel_controls", False),
        "operations": operations,
        "runout_guard": runout_guard,
        "tool_mapping": mapping(tools, devices) if tools is not None else {},
        "indicators": indicators,
        "motion_distance": motion_distance,
        "observe_motion": observe_motion,
    }


def prepare(
    out: Path,
    *,
    probe=None,
    devices=(),
    retained_box=False,
    environment=False,
    reader_probe=False,
    stationary_tags=False,
    air_test=False,
    panel_controls=False,
    operations=False,
    runout_guard=False,
    tools: dict | None = None,
    indicators=False,
    motion_distance: float | None = None,
    observe_motion=False,
    commission_from: Path | None = None,
) -> None:
    """Stage a fresh offline directory. Operations require explicit opt-in."""
    if out.exists() or out.is_symlink():
        raise FileExistsError(f"Refusing to overwrite {out}")
    if commission_from is None:
        settings = {"probe": "stock" if probe is None else probe}
    else:
        if probe is not None:
            raise ValueError("The commission profile already specifies its probe")
        if out.resolve().is_relative_to(commission_from.resolve()):
            raise ValueError("Choose a destination outside the source profile")
        printer.verify(commission_from)
        settings = json.loads((commission_from / "profile.json").read_bytes())["settings"]
        if settings["stage"] != "commission":
            raise ValueError("Expected a printer profile rendered for commissioning")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as parent:
        root = Path(parent) / "config"
        # Regenerate from validated options. Never copy user-supplied G-code.
        printer.render(root / "printer", **settings)
        profile = (root / "printer/profile.json").read_bytes()
        for name, body in _files(
            profile,
            list(devices),
            retained_box=retained_box,
            environment=environment,
            reader_probe=reader_probe,
            stationary_tags=stationary_tags,
            air_test=air_test,
            panel_controls=panel_controls,
            operations=operations,
            runout_guard=runout_guard,
            tools=tools,
            indicators=indicators,
            motion_distance=motion_distance,
            observe_motion=observe_motion,
        ).items():
            (root / name).write_bytes(body)
        verify(root)
        root.rename(out)
