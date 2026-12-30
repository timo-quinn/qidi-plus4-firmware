"""Render a Plus4 Box Klipper include to stdout."""

import argparse

from .config import render_config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--device",
        dest="devices",
        required=True,
        action="append",
        help="USB by-id path. Repeat once per Box in physical order",
    )
    parser.add_argument("--environment", action="store_true", help="AHT20 and both NTC sensors")
    parser.add_argument("--lights", action="store_true", help="Lane lights, initially off")
    parser.add_argument("--bench-drives", action="store_true", help="Empty bench drive checks only")
    parser.add_argument("--reader-probe", action="store_true", help="Read-only SPI reader identity")
    parser.add_argument("--retained-rfid", action="store_true", help="Retained FM17550 MCU only")
    try:
        print(render_config(**vars(parser.parse_args())), end="")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
