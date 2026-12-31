"""Inspect Plus4 panel status, replay traces or monitor an isolated panel."""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
from pathlib import Path

from . import check_versions, session, startup_plan
from .bench import monitor, preview
from .protocol import VERSIONS, PanelDecoder, decode
from .status import PAGES, render


def _status(path: Path) -> dict:
    obj = json.loads(path.read_bytes())
    if isinstance(obj, dict):
        obj = obj.get("result", obj)
    if isinstance(obj, dict):
        obj = obj.get("status", obj)
    if not isinstance(obj, dict):
        raise TypeError("Expected Moonraker status JSON")
    return obj


def replay(path: Path):
    """Accept the existing capture format or arbitrary framed hex chunks."""
    decoder = PanelDecoder()
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise TypeError(f"Line {number} must be an object")
            keys = {"raw_hex", "chunk_hex"} & record.keys()
            if len(keys) != 1 or not isinstance(record[next(iter(keys))], str):
                raise ValueError(f"Line {number} needs raw_hex or chunk_hex")
            if "raw_hex" in record:
                decoder.finish()
                yield decode(bytes.fromhex(record["raw_hex"]))
            else:
                yield from decoder.feed(bytes.fromhex(record["chunk_hex"]))
    decoder.finish()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    simulate = sub.add_parser("render", help="Print the status frames for a snapshot")
    simulate.add_argument("snapshot", type=Path)
    simulate.add_argument("--page", type=int, choices=PAGES, default=3)
    simulate.add_argument("--box", type=int, choices=range(1, 5))
    simulate.add_argument("--panel", choices=VERSIONS, help="Include profile-specific status")
    sub.add_parser("replay", help="Decode panel JSONL offline").add_argument("trace", type=Path)
    boot = sub.add_parser("startup", help="List the normal boot sequence offline")
    boot.add_argument("--panel", choices=VERSIONS, required=True)
    boot.add_argument("--host-ui", choices=VERSIONS)
    check = sub.add_parser("check", help="Compare independently known panel and host UI versions")
    check.add_argument("--panel", choices=VERSIONS, required=True)
    check.add_argument("--host-ui", choices=VERSIONS, required=True)
    once = sub.add_parser("preview", help="One status refresh on an isolated test panel")
    watch = sub.add_parser("monitor", help="Continuous status on a dedicated Linux bench panel")
    for command in (once, watch):
        command.add_argument("--panel", choices=VERSIONS, required=True)
        command.add_argument("--host-ui", choices=VERSIONS, required=True)
        command.add_argument("--write-status", action="store_true", required=True)
    connect = sub.add_parser("session", help="Replay or run an event-aware status session")
    for command in (watch, connect):
        command.add_argument("--interval", type=float, help="Seconds between bench batches (1–10)")
    connect.add_argument("--panel", choices=VERSIONS, required=True)
    connect.add_argument("--host-ui", choices=VERSIONS, required=True)
    connect.add_argument(
        "--initialize-on-ready",
        action="store_true",
        help="Initialize an idle 2.1.3 GLOBAL panel on a fresh ready notification",
    )
    connect.add_argument(
        "--controls-socket", type=Path, help="Opt into 2.1.3 actions using a local Klippy socket"
    )
    connect.add_argument(
        "--rehearse-controls", action="store_true", help="Preview actions offline with --trace"
    )
    mode = connect.add_mutually_exclusive_group(required=True)
    mode.add_argument("--trace", type=Path, help="Offline JSONL session cycles")
    mode.add_argument("--write-status", action="store_true", help="Dedicated bench panel only")
    args = parser.parse_args(argv)
    if args.action == "session" and (
        (args.trace and args.controls_socket) or (args.write_status and args.rehearse_controls)
    ):
        parser.error(
            "Use --controls-socket only with --write-status and --rehearse-controls only with --trace"
        )
    try:
        if args.action == "replay":
            for event in replay(args.trace):
                print(json.dumps(event))
        elif args.action == "check":
            check_versions(args.panel, args.host_ui)
            print(json.dumps({"matching_profiles": True, "version": args.panel}))
        elif args.action == "preview":
            page, count = preview(args.panel, host_ui=args.host_ui, write_status=args.write_status)
            print(json.dumps({"page": page, "properties": count}))
        elif args.action == "session" and args.trace:
            if args.interval is not None:
                raise ValueError("--interval is only available for a bench session")
            with args.trace.open(encoding="utf-8") as stream:
                cycles = (json.loads(line) for line in stream if line.strip())
                for report in session.replay(
                    cycles,
                    args.panel,
                    host_ui=args.host_ui,
                    controls=args.rehearse_controls,
                    initialize=args.initialize_on_ready,
                ):
                    print(json.dumps(report))
        elif args.action in ("monitor", "session"):
            previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
            try:
                runner = monitor if args.action == "monitor" else session.watch
                runner(
                    args.panel,
                    host_ui=args.host_ui,
                    write_status=args.write_status,
                    interval=1.0 if args.interval is None else args.interval,
                    **(
                        {"initialize": True}
                        if args.action == "session" and args.initialize_on_ready
                        else {}
                    ),
                    **(
                        {"controls_socket": args.controls_socket}
                        if args.action == "session" and args.controls_socket
                        else {}
                    ),
                )
            finally:
                signal.signal(signal.SIGTERM, previous)
        else:
            if args.action == "startup":
                frames = startup_plan(args.panel, host_ui=args.host_ui)
            else:
                frames = render(_status(args.snapshot), args.page, box=args.box, panel=args.panel)
            for frame in frames:
                print(json.dumps({"command": frame[:-3].decode("ascii"), "frame_hex": frame.hex()}))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
