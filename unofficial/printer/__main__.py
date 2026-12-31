"""Render or check an offline Plus4 X-7 configuration."""

import argparse
import json
from pathlib import Path

from .capture import capture, fetch
from .profile import render, verify
from .service import ServicePath


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate calibration key")
    return result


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
    create.add_argument(
        "--calibration", type=Path, help="Measured heater PID and/or input shaper JSON"
    )
    check = actions.add_parser("verify", help="Verify an unmodified rendered configuration")
    check.add_argument("--out", required=True, type=Path)
    match = actions.add_parser(
        "capture", help="Check X-7 Beacon wiring and optionally stage a private printer profile"
    )
    source = match.add_mutually_exclusive_group(required=True)
    source.add_argument("--url")
    source.add_argument("--snapshot", type=Path)
    match.add_argument("--chamber", action="store_true")
    match.add_argument("--include-model", action="store_true")
    match.add_argument("--out", type=Path)
    service = actions.add_parser("check-service", help="Check service station geometry offline")
    service.add_argument("measurements", type=Path)
    options = vars(cli.parse_args())
    action = options.pop("action")
    try:
        if action == "check-service":
            path = ServicePath(
                json.loads(options["measurements"].read_bytes(), object_pairs_hook=_unique_fields)
            )
            print(json.dumps(path.report(), indent=2))
            return
        if action == "capture":
            snapshot = options.pop("snapshot")
            url = options.pop("url")
            if snapshot:
                data = json.loads(snapshot.read_bytes(), object_pairs_hook=_unique_fields)
                if not isinstance(data, dict) or "error" in data:
                    raise ValueError("Invalid snapshot")
                result = data.get("result", data)
                if not isinstance(result, dict):
                    raise ValueError("Invalid query result")
                status = result.get("status", result)
            else:
                status = fetch(url)
            print(json.dumps(capture(status, **options), indent=2))
            return
        if path := options.get("calibration"):
            values = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
            if not isinstance(values, dict):
                raise ValueError("Expected a calibration JSON object")
            options["calibration"] = values
        (render if action == "render" else verify)(**options)
    except (OSError, ValueError) as exc:
        cli.error(str(exc))
    print(f"Verified {options['out']} for offline review")


if __name__ == "__main__":
    main()
