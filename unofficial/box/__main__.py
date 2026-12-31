"""Render a Plus4 Box Klipper include to stdout."""

import argparse
import sys
from pathlib import Path

from .config import render_config
from .inventory import read_tools


def main():
    if sys.argv[1:2] == ["replay"]:
        from .transport import main as replay

        return replay(sys.argv[2:])
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Use 'python -m unofficial.box replay --help' for material traces.",
    )
    parser.add_argument(
        "--device",
        dest="devices",
        required=True,
        action="append",
        help="USB by-id path. Repeat once per Box in physical order",
    )
    parser.add_argument("--environment", action="store_true", help="AHT20 and both NTC sensors")
    lights = parser.add_mutually_exclusive_group()
    lights.add_argument("--lights", action="store_true", help="Manual lane lights, initially off")
    lights.add_argument(
        "--indicators", action="store_true", help="Automatic lane lights. Requires --runout-guard"
    )
    parser.add_argument("--bench-drives", action="store_true", help="Empty bench drive checks only")
    parser.add_argument(
        "--air-test", action="store_true", help="Cold fan test on isolated diagnostics"
    )
    parser.add_argument("--reader-probe", action="store_true", help="Read-only SPI reader identity")
    parser.add_argument(
        "--stationary-tags",
        action="store_true",
        help="Opt into stationary spool reads with --reader-probe",
    )
    parser.add_argument(
        "--runout-guard",
        action="store_true",
        help="Optional supervised pause for a manually verified lane",
    )
    parser.add_argument(
        "--observe-motion",
        action="store_true",
        help="Measure armed Box encoder gaps without a stall threshold",
    )
    parser.add_argument(
        "--motion-distance",
        type=float,
        metavar="MM",
        help="Calibrated extrusion limit without a Box encoder edge. Requires --runout-guard",
    )
    parser.add_argument("--retained-rfid", action="store_true", help="Retained FM17550 MCU only")
    parser.add_argument(
        "--tools", type=Path, help="Manual T0–T15 lane map. Requires --runout-guard"
    )
    args = parser.parse_args()
    try:
        if args.tools is not None:
            args.tools = read_tools(args.tools)
        print(render_config(**vars(args)), end="")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
