"""Prepare a commissioning profile, check a slicer job or inspect a Moonraker snapshot."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import box, moonraker, printer, screen
from .box.inventory import read_tools
from .screen.status import pause_prompt
from .stack import BOX_CONTROLLERS, compare, prepare, verify

OBJECTS = tuple(dict.fromkeys((*printer.OBJECTS, *box.OBJECTS, *screen.OBJECTS, *BOX_CONTROLLERS)))


def check_job(stack: Path, gcode: Path) -> dict:
    """Check slicer requests against the exact staged mappings, without executing G-code."""
    layout = verify(stack)
    if not layout["operations"]:
        raise ValueError("A slicer job requires a stack prepared with --operations")
    if not gcode.is_file():
        raise ValueError("Expected a local G-code file")

    def lines(stream):
        # Preserve LF, CRLF and an incomplete final line just as Klipper reads them.
        limit = 64 * 1024
        while raw := stream.readline(limit + 1):
            if len(raw) > limit:
                raise ValueError("G-code line exceeds the 64 KiB inspection limit")
            try:
                yield raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Expected UTF-8 text G-code") from exc

    with gcode.open("rb") as stream:
        return printer.inspect_job(lines(stream), layout["tool_mapping"])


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
    if layout is not None:
        result["stack"] = compare(layout, status)
        # Avoid suggesting a lane based on a map that differs from the staged one.
        if (
            result["stack"]["tool_mapping_matches"] is False
            or "plus4_tools" in result["stack"]["unexpected"]
        ):
            prompt = None
    previews["17"]["pause_prompt_2_1_3"] = prompt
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
    render.add_argument("--environment", action="store_true")
    render.add_argument("--reader-probe", action="store_true")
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
    check = actions.add_parser("verify", help="Check a previously staged stack offline")
    check.add_argument("--out", type=Path, required=True)
    job = actions.add_parser("check-job", help="Check slicer tool commands offline")
    job.add_argument("--stack", type=Path, required=True)
    job.add_argument("--gcode", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            prepare(
                args.out,
                probe=args.probe,
                commission_from=args.commission_from,
                devices=args.device,
                environment=args.environment,
                reader_probe=args.reader_probe,
                operations=args.operations,
                runout_guard=args.runout_guard,
                tools=read_tools(args.tools) if args.tools is not None else None,
            )
            print(f"Staged configuration in {args.out}. No services or devices changed.")
        elif args.action == "verify":
            print(json.dumps(verify(args.out), indent=2))
        elif args.action == "check-job":
            report = check_job(args.stack, args.gcode)
            print(json.dumps(report, indent=2, allow_nan=False))
            if not report["ok"]:
                raise SystemExit(1)
        else:
            layout = verify(args.stack) if args.stack else None
            if args.snapshot:
                raw = json.loads(args.snapshot.read_bytes())
                if not isinstance(raw, dict):
                    raise ValueError("Invalid snapshot")
                result = raw.get("result", raw)
                if not isinstance(result, dict):
                    raise ValueError("Invalid query result")
                status = result.get("status", result)
            else:
                status = moonraker.query(OBJECTS, url=args.url)
            print(json.dumps(summary(status, layout=layout), indent=2, allow_nan=False))
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
