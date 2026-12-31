"""Prepare a commissioning profile, check a slicer job or inspect a Moonraker snapshot."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import box, moonraker, printer, screen
from .box.inventory import read_tools, unique_keys
from .screen.status import active_tool_label, next_change_label, pause_prompt, refill_warning
from .stack import BOX_CONTROLLERS, compare, motion_matches, prepare, verify

OBJECTS = tuple(dict.fromkeys((*printer.OBJECTS, *box.OBJECTS, *screen.OBJECTS, *BOX_CONTROLLERS)))
SUPPLY_OBJECTS = (
    "webhooks",
    "print_stats",
    "virtual_sdcard",
    "pause_resume",
    "gcode_macro M600",
    "filament_switch_sensor filament",
    "plus4_tools",
    "plus4_box_guard",
    *(f"plus4_box box{i}" for i in range(1, 5)),
)


def read_snapshot(path: Path) -> dict:
    raw = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
    if not isinstance(raw, dict) or "error" in raw:
        raise ValueError("Invalid snapshot")
    result = raw.get("result", raw)
    if not isinstance(result, dict):
        raise TypeError("Invalid query result")
    status = result.get("status", result)
    if not isinstance(status, dict):
        raise TypeError("Invalid status")
    return status


def _supply_status(report: dict, layout: dict, status: dict) -> dict:
    # A saved query cannot perform Klipper's synchronous guard refresh. Require
    # the actual path and downstream switch as well as the reported assignment.
    result = printer.check_supply(report, layout["tool_mapping"], status)
    reasons = result["reasons"]

    def obj(name):
        value = status.get(name)
        return value if isinstance(value, dict) else {}

    if (
        obj("webhooks").get("state") != "ready"
        or obj("print_stats").get("state") not in ("standby", "complete", "cancelled")
        or obj("virtual_sdcard").get("is_active") is not False
        or obj("pause_resume").get("is_paused") is not False
        or obj("gcode_macro M600").get("pending") is not False
    ):
        reasons.append("printer_not_idle")
    switch = obj("filament_switch_sensor filament")
    if switch.get("enabled") is not True or switch.get("filament_detected") is not True:
        reasons.append("filament_unconfirmed")
    known = [f"plus4_box box{i}" for i in range(1, 5)]
    configured = known[: layout["boxes"]]
    if [name for name in known if name in status] != configured:
        reasons.append("box_layout_mismatch")
    guard = obj("plus4_box_guard")
    if motion_matches(layout, guard) is False:
        reasons.append("motion_distance_mismatch")
    monitored = layout["motion_distance"] is not None or layout["observe_motion"]
    advance = guard.get("motion_advance")
    if (
        guard.get("pause_requested", False) is not False
        or guard.get("reason") is not None
        or guard.get("lost_slot") is not None
        or (
            monitored
            and (
                guard.get("motion_active") is not False
                or type(advance) not in (int, float)
                or advance != 0
            )
        )
    ):
        reasons.append("guard_conflict")
    if not {"pending_tool", "pending_slot"} <= obj("plus4_tools").keys():
        reasons.append("tool_state_unknown")
    slot = guard.get("slot")
    if slot in layout["tool_mapping"].values():
        source = int(slot[4:]) // 4
        for i, name in enumerate(configured):
            data = obj(name)
            lanes = data.get("present")
            edges = data.get("motion_edges")
            if (
                data.get("online") is not True
                or not isinstance(lanes, list)
                or len(lanes) != 4
                or any(type(bit) is not bool for bit in lanes)
                or data.get("motion_mode") != "polling"
                or (monitored and (type(edges) is not int or edges < 0))
                or data.get("auto_insert") is not False
                or data.get("path_occupied") is not (i == source)
            ):
                reasons.append("path_unconfirmed")
                break
    result["ok"] = not reasons
    return result


def check_job(
    stack: Path, gcode: Path, *, snapshot: Path | None = None, url: str | None = None
) -> dict:
    """Check slicer requests against the staged printer and lanes without executing G-code."""
    layout = verify(stack)
    if not layout["operations"]:
        raise ValueError("A slicer job requires a stack prepared with --operations")
    if not gcode.is_file():
        raise ValueError("Expected a local G-code file")

    mapping = layout["tool_mapping"]
    if snapshot is not None and url is not None:
        raise ValueError("Choose a snapshot or a Moonraker origin")
    with gcode.open("rb") as stream:
        before = os.fstat(stream.fileno())
        report = printer.inspect_job(
            printer.job_lines(stream, expected_bytes=before.st_size),
            mapping,
            chamber=layout["chamber"],
        )
        after = os.fstat(stream.fileno())
        if before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
            raise ValueError("G-code file changed during inspection")
    if snapshot is None and url is None:
        return report
    if not mapping:
        raise ValueError("Supply checks require a stack prepared with --tools")
    # Obtain the sample after scanning, even for long jobs. Never upload job data.
    status = (
        read_snapshot(snapshot)
        if snapshot is not None
        else moonraker.query(SUPPLY_OBJECTS, url=url)
    )
    supply = _supply_status(report, layout, status)
    supply["source"] = "snapshot" if snapshot is not None else "moonraker"
    report["supply"] = supply
    report["ok"] = report["ok"] and supply["ok"]
    return report


def summary(status: dict, *, layout=None) -> dict:
    if not isinstance(status, dict):
        raise TypeError("Expected a Moonraker object status dictionary")
    boxes = box.status_report(status)
    # Page coverage is a dry run, never an assertion that a panel is connected.
    previews = {}
    for page, label in screen.PAGES.items():
        selection = 1 if page == 135 else None
        frames = screen.render(status, page, box=selection)
        previews[str(page)] = {"page": label, "fields": len(frames)}
    previews["135"]["fields_by_box"] = {
        str(item["box"]): len(screen.render(status, 135, box=item["box"]))
        for item in boxes["boxes"]
    }
    result = {"printer": printer.assess(status), "box": boxes, "screen_preview": previews}
    prompt = pause_prompt(status)
    active = active_tool_label(status)
    upcoming = next_change_label(status)
    if layout is not None:
        result["stack"] = compare(layout, status)
        # Avoid suggesting a lane based on a map that differs from the staged one.
        if (
            result["stack"]["tool_mapping_matches"] is False
            or "plus4_tools" in result["stack"]["unexpected"]
        ):
            prompt = None
            active = upcoming = None
    previews["17"]["pause_prompt_2_1_3"] = prompt
    previews["17"]["active_tool_2_1_3"] = active
    previews["17"]["next_change_2_1_3"] = upcoming
    previews["17"]["refill_2_1_3"] = refill_warning(status) if active else None
    previews["17"]["fields_2_1_3"] = len(screen.render(status, 17, panel="2.1.3"))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    inspect = actions.add_parser("status", help="Read a filtered overview without opening a UART")
    inspect.add_argument("--stack", type=Path, help="Compare with a verified local stack directory")
    source = inspect.add_mutually_exclusive_group()
    source.add_argument("--url", default=moonraker.DEFAULT)
    source.add_argument(
        "--snapshot", type=Path, help="Local Moonraker query response or status object"
    )
    render = actions.add_parser("prepare", help="Stage a new offline stack")
    render.add_argument("--out", required=True, type=Path)
    selection = render.add_mutually_exclusive_group()
    selection.add_argument("--probe", choices=("stock", "beacon"), help="Diagnostics probe type")
    selection.add_argument(
        "--commission-from", type=Path, help="Verified printer commissioning folder"
    )
    render.add_argument("--device", action="append", default=[], help="Independent Box by-id path")
    render.add_argument(
        "--retained-box",
        action="store_true",
        help="Use installed QIDI Box 1.1.1 for diagnostics only",
    )
    render.add_argument("--environment", action="store_true")
    render.add_argument("--reader-probe", action="store_true")
    render.add_argument(
        "--stationary-tags",
        action="store_true",
        help="Opt into stationary spool reads with --reader-probe",
    )
    render.add_argument(
        "--panel-controls", action="store_true", help="Enable the dedicated Klipper panel endpoint"
    )
    render.add_argument(
        "--air-test", action="store_true", help="Enable cold fan pulses only on an isolated Box"
    )
    render.add_argument(
        "--operations",
        action="store_true",
        help="Include print macros for offline review with a calibrated profile",
    )
    render.add_argument(
        "--runout-guard",
        action="store_true",
        help="Include the manually armed Box guard with operations",
    )
    render.add_argument(
        "--tools", type=Path, help="Private JSON map for supervised slicer tool changes"
    )
    render.add_argument(
        "--indicators", action="store_true", help="Enable supervised Box lane lights"
    )
    render.add_argument(
        "--observe-motion",
        action="store_true",
        help="Measure armed Box encoder gaps without a stall threshold",
    )
    render.add_argument(
        "--motion-distance",
        type=float,
        metavar="MM",
        help="Pause for this much forward extrusion without an edge on the armed Box",
    )
    check = actions.add_parser("verify", help="Check a previously staged stack offline")
    check.add_argument("--out", type=Path, required=True)
    job = actions.add_parser(
        "check-job", help="Check a local slicer job and optionally compare Box supplies"
    )
    job.add_argument("--stack", type=Path, required=True)
    job.add_argument("--gcode", type=Path, required=True)
    supplies = job.add_mutually_exclusive_group()
    supplies.add_argument(
        "--snapshot", type=Path, help="Also check spool availability in a saved query"
    )
    supplies.add_argument(
        "--url", help="Also check spool availability with read-only Moonraker queries"
    )
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            prepare(
                args.out,
                probe=args.probe,
                commission_from=args.commission_from,
                devices=args.device,
                retained_box=args.retained_box,
                environment=args.environment,
                reader_probe=args.reader_probe,
                stationary_tags=args.stationary_tags,
                air_test=args.air_test,
                panel_controls=args.panel_controls,
                operations=args.operations,
                runout_guard=args.runout_guard,
                tools=read_tools(args.tools) if args.tools is not None else None,
                indicators=args.indicators,
                motion_distance=args.motion_distance,
                observe_motion=args.observe_motion,
            )
            print(f"Staged configuration in {args.out}. No services or devices changed.")
        elif args.action == "verify":
            print(json.dumps(verify(args.out), indent=2))
        elif args.action == "check-job":
            report = check_job(args.stack, args.gcode, snapshot=args.snapshot, url=args.url)
            print(json.dumps(report, indent=2, allow_nan=False))
            if not report["ok"]:
                raise SystemExit(1)
        else:
            layout = verify(args.stack) if args.stack else None
            if args.snapshot:
                status = read_snapshot(args.snapshot)
            else:
                status = moonraker.query(OBJECTS, url=args.url)
            print(json.dumps(summary(status, layout=layout), indent=2, allow_nan=False))
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
