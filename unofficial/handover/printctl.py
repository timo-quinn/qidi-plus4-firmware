"""Local operator commands for a trusted, commissioned print service."""

import argparse
import json
import os
import socket
import stat
import struct
import tempfile
from pathlib import Path

WORK = Path("/run/plus4-diagnostics")
COMMANDS = {
    "home": "G28",
    "tram": "Z_TILT_ADJUST",
    "home-z": "G28 Z",
    "mesh": "BED_MESH_CALIBRATE",
    "pause": "PAUSE",
    "resume": "RESUME",
    "resume-filament": "RESUME CONFIRM=FILAMENT_CHANGED",
    "cancel": "CANCEL_PRINT",
    "cooldown": "PLUS_FOUR_STOP",
}
OBJECTS = (
    "webhooks",
    "print_stats",
    "virtual_sdcard",
    "pause_resume",
    "plus4_job",
    "gcode_macro M600",
    "idle_timeout",
    "toolhead",
    "bed_mesh",
    "z_tilt",
    "extruder",
    "heater_bed",
    "heater_generic chamber",
)


def request(work, method, **params):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(120)
        client.connect(str(work / "klippy.sock"))
        uid = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        if uid != os.geteuid():
            raise ValueError("Unexpected operator socket owner")
        client.sendall(json.dumps({"id": 7, "method": method, "params": params}).encode() + b"\x03")
        data = bytearray()
        while b"\x03" not in data:
            chunk = client.recv(65536)
            if not chunk or len(data) > 4194304:
                raise RuntimeError("Incomplete Klippy response")
            data.extend(chunk)
        reply = json.loads(data.split(b"\x03")[0])
        if reply.get("id") != 7 or "result" not in reply:
            raise RuntimeError(
                "Klippy rejected the request. Check status and the private Klippy log."
            )
        return reply["result"]


def stage(work, source):
    """Freeze a new selection. The packaged plus4_job runs full SD preflight."""
    directory = work / "printer_data/gcodes"
    if source.is_symlink() or not source.is_file():
        raise ValueError("Expected a regular local G-code file")
    with source.open("rb") as src:
        info = os.fstat(src.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or not info.st_size
            or info.st_size + 16 * 1024**2 > free_bytes(directory)
        ):
            raise ValueError("Empty job or insufficient runtime space")
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".gcode", delete=False) as out:
            path = Path(out.name)
            try:
                first = last = None
                while True:
                    line = src.readline(65537)
                    if not line:
                        break
                    if (
                        len(line) > 65536
                        or not line.endswith(b"\n")
                        or out.tell() + len(line) > info.st_size
                    ):
                        raise ValueError("Expected complete, bounded G-code lines")
                    command = line.decode("utf-8").split(";", 1)[0].strip().upper()
                    if command:
                        if first is None:
                            first = command.split()[0]
                        elif command.split()[0] == "PRINT_START" or last in (
                            "PRINT_END",
                            "END_PRINT",
                        ):
                            raise ValueError("Expected a single print lifecycle")
                        last = command
                    out.write(line)
                if first != "PRINT_START" or last not in ("PRINT_END", "END_PRINT"):
                    raise ValueError("Require PRINT_START first and PRINT_END or END_PRINT last")
                after = os.fstat(src.fileno())
                if out.tell() != info.st_size or (info.st_mtime_ns, info.st_ctime_ns) != (
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise ValueError("Job changed while staging")
                out.flush()
                os.fchmod(out.fileno(), 0o400)
            except (OSError, ValueError):
                out.close()
                path.unlink()
                raise
    return path.name


def free_bytes(directory):
    fs = os.statvfs(directory)
    return fs.f_bavail * fs.f_frsize


def operate(work, action, source=None):
    if action == "status":
        return request(work, "objects/query", objects=dict.fromkeys(OBJECTS))["status"]
    if action in ("home", "home-z", "tram", "mesh", "start"):
        state = operate(work, "status")
        if (
            state["webhooks"]["state"] != "ready"
            or state["print_stats"]["state"] not in ("standby", "cancelled", "complete")
            or state["pause_resume"]["is_paused"] is not False
            or state["virtual_sdcard"]["file_path"] is not None
            or state["virtual_sdcard"]["is_active"] is not False
            or state["idle_timeout"]["state"] not in ("Idle", "Ready")
            or state["gcode_macro M600"]["pending"] is not False
        ):
            raise ValueError("Check job, motion and pause state")
    if action == "start":
        if not source:
            raise ValueError("A trusted job is required")
        matrix = state["bed_mesh"]["mesh_matrix"]
        if (
            state["toolhead"]["homed_axes"] != "xyz"
            or state["z_tilt"]["applied"] is not True
            or not matrix
            or not matrix[0]
        ):
            raise ValueError("Check homing, tramming, loaded mesh, job and pause state")
        name = stage(work, source)
        command = "SDCARD_PRINT_FILE FILENAME=" + name
    else:
        command = COMMANDS[action]
    request(work, "gcode/script", script=command)
    return {"accepted": action}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "start", *COMMANDS])
    parser.add_argument("--job", type=Path)
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if os.geteuid() == 0 or WORK.stat().st_uid != os.geteuid():
        parser.error("Run as the local print service user")
    if (args.action == "start") != bool(args.job):
        parser.error("Use --job only and always with start")
    if args.action != "status" and not args.yes:
        parser.error("Explicit --yes required for printer controls")
    try:
        print(json.dumps(operate(WORK, args.action, args.job), allow_nan=False))
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"{error}. Confirm status before retrying.\n")


if __name__ == "__main__":
    main()
