"""Build an offline commissioning directory or inspect one Moonraker snapshot."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from . import box, moonraker, printer, screen
from .box.config import render_config

OBJECTS = tuple(dict.fromkeys((*printer.OBJECTS, *box.OBJECTS, *screen.OBJECTS)))


def summary(status: dict) -> dict:
    if not isinstance(status, dict):
        raise TypeError("Expected a Moonraker object status dictionary")
    boxes = box.status_report(status)
    # Page coverage is a dry run, never an assertion that a panel is connected.
    previews = {}
    for page, label in screen.PAGES.items():
        selection = 1 if page == 135 else None
        frames = screen.render(status, page, box=selection)
        previews[str(page)] = {"page": label, "fields": len(frames)}
    return {"printer": printer.assess(status), "box": boxes, "screen_preview": previews}


def prepare(out: Path, *, probe="stock", devices=(), environment=False, reader_probe=False):
    """Make an observation-only stack. No service installation or host configuration edits."""
    if out.exists() or out.is_symlink():
        raise FileExistsError(f"Refusing to overwrite {out}")
    if (environment or reader_probe) and not devices:
        raise ValueError("Box options require a device")
    if any("QIDI_BOX" in device for device in devices):
        raise ValueError("The combined profile requires independent Box firmware")
    box_config = (
        render_config(devices, environment=environment, reader_probe=reader_probe)
        if devices
        else None
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as parent:
        root = Path(parent) / "config"
        printer.render(root / "printer", probe=probe)
        includes = ["[include printer/printer.cfg]"]
        if box_config:
            (root / "box.cfg").write_text(box_config, encoding="utf-8", newline="\n")
            if reader_probe:
                # The reader's idle guard needs print_stats even without virtual_sdcard.
                includes.append("[print_stats]")
            includes.append("[include box.cfg]")
        (root / "printer.cfg").write_text(
            "\n".join(includes) + "\n", encoding="utf-8", newline="\n"
        )
        (root / "moonraker.conf").write_text(
            "[server]\nhost: 127.0.0.1\nport: 7125\n"
            "klippy_uds_address: ~/printer_data/comms/klippy.sock\n",
            encoding="utf-8",
            newline="\n",
        )
        root.rename(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    inspect = actions.add_parser("status", help="Read a filtered overview without opening a UART")
    source = inspect.add_mutually_exclusive_group()
    source.add_argument("--url", default=moonraker.DEFAULT)
    source.add_argument(
        "--snapshot", type=Path, help="Local Moonraker query response or status object"
    )
    render = actions.add_parser("prepare", help="Stage diagnostics in a new local folder")
    render.add_argument("--out", required=True, type=Path)
    render.add_argument("--probe", choices=("stock", "beacon"), default="stock")
    render.add_argument("--device", action="append", default=[], help="Independent Box by-id path")
    render.add_argument("--environment", action="store_true")
    render.add_argument("--reader-probe", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            prepare(
                args.out,
                probe=args.probe,
                devices=args.device,
                environment=args.environment,
                reader_probe=args.reader_probe,
            )
            print(f"Staged diagnostics in {args.out}. No services or devices changed.")
        else:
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
            print(json.dumps(summary(status), indent=2, allow_nan=False))
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
