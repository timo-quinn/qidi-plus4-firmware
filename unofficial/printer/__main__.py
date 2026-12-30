"""Render or check an offline Plus4 X-7 configuration."""

import argparse
from pathlib import Path

from .profile import render, verify


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    create = actions.add_parser("render", help="Create a new offline configuration directory")
    create.add_argument("--out", required=True, type=Path)
    create.add_argument("--stage", choices=("diagnostics", "commission"), default="diagnostics")
    create.add_argument("--probe", choices=("stock", "beacon"), default="stock")
    create.add_argument("--beacon-serial")
    create.add_argument(
        "--beacon-axes", help="Measured Rev H orientation, e.g. --beacon-axes=-y,x,z"
    )
    for axis in "xyz":
        create.add_argument(f"--{axis}-offset", type=float)
    create.add_argument("--part-fan", choices=("stock", "pb4"))
    create.add_argument("--chamber", action="store_true", help="Include active chamber hardware")
    create.add_argument("--adxl345", action="store_true", help="Include the toolhead accelerometer")
    create.add_argument("--hall-raw", nargs=2, type=int, metavar=("RAW_1.50", "RAW_2.00"))
    check = actions.add_parser("verify", help="Verify an unmodified rendered configuration")
    check.add_argument("--out", required=True, type=Path)
    options = vars(cli.parse_args())
    action = options.pop("action")
    try:
        (render if action == "render" else verify)(**options)
    except (OSError, ValueError) as exc:
        cli.error(str(exc))
    print(f"Verified {options['out']} for offline review")


if __name__ == "__main__":
    main()
