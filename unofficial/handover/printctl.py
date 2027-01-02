"""Local operator commands for a trusted, commissioned print service."""

import argparse
import json
import os
import re
import socket
import stat
import struct
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

WORK = Path("/run/plus4-diagnostics")
START = ("start", "start-colour", "start-auto")
MOVING = (
    "box_start",
    "box_insert_wait",
    "box_insert",
    "box_insert_back",
    "box_insert_settle",
    "box_eject",
    "box_eject_settle",
    "box_feed",
    "box_settle",
    "box_heat",
    "box_purge",
    "box_cut",
    "box_withdraw",
    "box_clear",
    "box_return",
    "box_done",
    "end_parking",
    "end_cutting",
    "end_withdrawing",
    "end_clear",
    "end_return",
    "parking",
    "draining",
    "cleared",
    "restoring",
    "initial_feed",
    "priming",
    "cutting",
    "unloading",
    "loading",
    "material_wait",
    "purging",
)
COLOUR = ("transfer", "purge", "abort-change", "reset-colour")
FEED = ("feed", "reset-feed", "abort-feed")
COMMANDS = {
    "disarm": "PLUS_FOUR_BOX_DISARM",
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
    "print_stats_manager",
    "virtual_sdcard",
    "pause_resume",
    "plus4_job",
    "plus4_tools",
    "plus4_handover",
    "plus4_box box1",
    "plus4_box_guard",
    "filament_switch_sensor filament",
    "gcode_macro M600",
    "idle_timeout",
    "toolhead",
    "bed_mesh",
    "z_tilt",
    "extruder",
    "heater_bed",
    "heater_generic chamber",
)


def request(work, method, *, timeout=120, **params):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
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


def colour_request(work, action, filename=None):
    current = request(work, "objects/query", objects={"plus4_handover": None})
    service = current["status"]["plus4_handover"]
    if not service.get("colour"):
        raise ValueError("No colour profile")
    return request(
        work,
        "plus4/colour",
        action=action,
        instance=service["instance"],
        sample=current["eventtime"],
        ticket=service["colour"].get("fault_id")
        if action == "reset-colour"
        else service["colour"]["ticket"],
        filename=filename,
        timeout=2460 if action in ("transfer", "start-auto") else 300,
    )


class PanelStart(NamedTuple):
    instance: str
    panel: str
    sample: float


def checked_stage(work, source, staged):
    name = stage(work, source)
    if staged is not None:
        try:
            staged(name)
        except Exception:
            # No SD command has been submitted. Discard only this new copy.
            (work / "printer_data/gcodes" / name).unlink()
            raise
    return name


AIR_TESTS = {"box-fan-a": "A", "box-fan-b": "B", "box-fan-board": "BOARD"}


def operate(work, action, source=None, *, staged=None, remote=None, panel=None):
    if action in AIR_TESTS:
        if remote is not None or panel is not None or source is not None or staged is not None:
            raise ValueError("Box fan checks are local only")
        sample = request(
            work,
            "objects/query",
            objects={"plus4_handover": ["instance", "box_environment"]},
            timeout=3,
        )
        service = sample["status"]["plus4_handover"]
        if (service.get("box_environment") or {}).get("air_test") is not True:
            raise ValueError("Commission the isolated fan test first")
        return request(
            work,
            "plus4/box_air",
            fan=AIR_TESTS[action],
            instance=service["instance"],
            sample=sample["eventtime"],
            timeout=4,
        )
    if action in ("prepare", "prepare-start", "prepare-auto", "abort-prepare"):
        if remote is not None:
            raise ValueError("Cold preparation is local only")
        options = {}
        if action in ("prepare-start", "prepare-auto"):
            if not source:
                raise ValueError("A trusted job is required")
            if panel is not None:
                if not re.fullmatch("[0-9a-f]{32}", panel.panel):
                    raise ValueError("Expected a paired panel")
                # Never renew an old gesture or retarget a restarted service.
                options.update(panel._asdict())
            options["filename"] = checked_stage(work, source, staged)
        if "sample" not in options:
            current = request(work, "objects/query", objects={"plus4_handover": None}, timeout=3)
            options.update(
                instance=current["status"]["plus4_handover"]["instance"],
                sample=current["eventtime"],
            )
        return request(
            work,
            "plus4/prepare",
            action=action,
            timeout={"abort-prepare": 3, "prepare-auto": 4260}.get(action, 2110),
            **options,
        )
    if action in ("cancel", "cooldown"):
        # The G-code mutex may belong to a long-running exchange. Interrupt
        # the private operation first instead of waiting behind all moves.
        try:
            result = request(work, "objects/query", objects={"plus4_handover": None}, timeout=1)
            service = result["status"].get("plus4_handover", {})
            if service.get("thermal_wait") is not None:
                result_wait = request(
                    work,
                    "plus4/interrupt",
                    action="breakheater",
                    instance=service["instance"],
                    sample=result["eventtime"],
                    timeout=3,
                )
                # If the sampled wait has already finished, the print may
                # still be running. Fall through to the ordinary stop.
                if result_wait.get("wait_interrupted") is True:
                    return {"accepted": action}
            if service.get("preparation", {}).get("phase") == "running":
                return request(
                    work,
                    "plus4/prepare",
                    action="abort-prepare",
                    instance=service["instance"],
                    sample=result["eventtime"],
                    timeout=3,
                )
            colour = service.get("colour")
            if colour and colour["phase"] in MOVING:
                return colour_request(work, "abort-change")
        except (KeyError, OSError, ValueError, RuntimeError):
            pass  # Still request the ordinary stop below.
    if action in COLOUR:
        return colour_request(work, action)
    if action == "permit-resume":
        current = request(
            work, "objects/query", objects={"plus4_handover": None, "plus4_panel": None}
        )
        return request(
            work,
            "plus4/panel_resume",
            action="permit",
            instance=current["status"]["plus4_handover"]["instance"],
            job=current["status"]["plus4_panel"]["job"],
            sample=current["eventtime"],
            timeout=3,
        )
    if action in FEED:
        current = request(work, "objects/query", objects={"plus4_handover": None})
        service = current["status"]["plus4_handover"]
        if not service.get("feed"):
            raise ValueError("No calibrated loader")
        return request(
            work,
            "plus4/feed",
            action=action,
            instance=service["instance"],
            slot=service["slot"],
            sample=current["eventtime"],
            timeout=1210 if action == "feed" else 3,
        )
    if action == "status":
        return request(work, "objects/query", objects=dict.fromkeys(OBJECTS))["status"]
    if action in ("home", "home-z", "tram", "mesh", *START):
        state = operate(work, "status")
        if (
            state["webhooks"]["state"] != "ready"
            or state.get("plus4_handover", {}).get("preparation", {}).get("phase") == "running"
            or state["print_stats"]["state"] not in ("standby", "cancelled", "complete")
            or state["pause_resume"]["is_paused"] is not False
            or state["virtual_sdcard"]["file_path"] is not None
            or state["virtual_sdcard"]["is_active"] is not False
            or state["idle_timeout"]["state"] not in ("Idle", "Ready")
            or state["gcode_macro M600"]["pending"] is not False
        ):
            raise ValueError("Check job, motion and pause state")
    if action == "confirm-loaded":
        slot = operate(work, "status")["plus4_handover"]["slot"]
        if slot not in ("slot0", "slot1", "slot2", "slot3"):
            raise ValueError("No commissioned Box lane")
        command = "PLUS_FOUR_BOX_ARM SLOT=" + slot + " CONFIRM=LOADED"
    elif action in START:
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
        slot = state.get("plus4_handover", {}).get("slot")
        guard = state.get("plus4_box_guard", {})
        colour = state.get("plus4_handover", {}).get("colour")
        if action == "start-auto":
            if not colour or not colour.get("automatic") or guard.get("state") != "disarmed":
                raise ValueError(
                    "Automatic start requires an automatic profile and clear disarmed path"
                )
        elif colour and colour.get("automatic"):
            raise ValueError("Use start-auto with the automatic profile")
        elif slot and (
            guard.get("slot") != slot
            or guard.get("state") != "armed"
            or guard.get("latched") is not False
        ):
            raise ValueError("Confirm the loaded Box lane before starting")
        if bool(colour) != (action != "start"):
            raise ValueError("Use start-colour only with a commissioned colour profile")
        name = checked_stage(work, source, staged)
        if remote is not None:
            return request(
                work,
                "plus4/remote_start",
                action=action,
                filename=name,
                timeout=2460 if action == "start-auto" else 300,
                **remote,
            )
        if action != "start":
            return colour_request(work, action, name)
        command = "SDCARD_PRINT_FILE FILENAME=" + name
    else:
        command = COMMANDS[action]
    request(work, "gcode/script", script=command)
    return {"accepted": action}


def trace_load(work):
    """Emit a bounded replay of manual loading. Never send a printer command."""
    box = "plus4_box box1"
    switch = "filament_switch_sensor filament"
    objects = {
        "webhooks": ["state"],
        "print_stats": ["state"],
        "pause_resume": ["is_paused"],
        "virtual_sdcard": ["is_active", "file_path"],
        "plus4_handover": ["slot", "instance", "trace_source", "colour"],
        "plus4_box_guard": ["state", "latched"],
        box: None,
        switch: ["enabled", "filament_detected"],
    }
    previous, owner = -1, None
    until = time.monotonic() + 120
    for index in range(1200):
        if time.monotonic() >= until:
            break
        reply = request(work, "objects/query", timeout=1, objects=objects)
        now = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        stamp = reply["eventtime"]
        data = reply["status"]
        identity = data.pop("plus4_handover")
        sd = data.pop("virtual_sdcard")
        guard = data.pop("plus4_box_guard")
        if (
            not previous < stamp <= now
            or now - stamp >= 1
            or (previous >= 0 and stamp - previous >= 1)
            or identity.get("colour") is not None
            or not identity.get("instance")
            or (owner and identity != owner)
            or identity.get("slot") not in ("slot0", "slot1", "slot2", "slot3")
            or data["webhooks"]["state"] != "ready"
            or data["print_stats"]["state"] not in ("standby", "complete", "cancelled")
            or data["pause_resume"]["is_paused"] is not False
            or sd["file_path"] is not None
            or sd["is_active"] is not False
            or guard["state"] != "disarmed"
            or guard["latched"] is not False
            or data[box]["online"] is not True
            or data[switch]["enabled"] is not True
        ):
            raise ValueError("Expected a fresh, idle, disarmed Box session")
        owner, previous = identity, stamp
        data[box]["trace_source"] = identity["trace_source"]
        row = {"now": now, "sampled_at": stamp, "status": data}
        if index < 2:
            slot = identity["slot"]
            if (
                data[box]["path_occupied"] is not False
                or data[switch]["filament_detected"] is not False
                or data[box]["present"][int(slot[-1])] is not True
            ):
                raise ValueError("Expected a present lane and clear path before recording")
            if index == 0:
                row.update(action="select", slot=slot)
            else:
                row.update(action="load")
        yield row
        if data[switch]["filament_detected"] is True:
            return
        time.sleep(0.1)
    raise ValueError("Load recording timed out")


def recovery(work, action, checkpoint=None, directory=None):
    if __package__:
        from . import power_loss, run_log
    else:
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import power_loss
        import run_log
    method = "plus4/power_loss"
    info = request(work, method, action="inspect")
    if action == "power-loss-status":
        return info
    record = info["record"]
    permit = action == "power-loss-permit"
    if (
        (not permit and action != "power-loss-resume")
        or not record
        or checkpoint != record["checkpoint"]
    ):
        raise ValueError("Select the current checkpoint after inspection")
    store = power_loss.Store(directory or power_loss.ROOT, info["profile"])
    last = next(run_log.decode([info["last"]]))
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        out = Path(tmp) / "continuation.gcode"
        store.build(last, checkpoint, out)
        name = stage(work, out)
    try:
        sample = request(work, "objects/query", objects={"toolhead": ["print_time"]})
        params = {
            "instance": info["instance"],
            "filename": name,
            "checkpoint": checkpoint,
            "sample": sample["eventtime"],
            "print_time": sample["status"]["toolhead"]["print_time"],
        }
        if permit:
            answer = request(work, method, action="permit", timeout=35, **params)
            if answer.get("accepted") != "permit" or type(answer.get("sample")) not in (int, float):
                raise ValueError("Recovery not confirmed on panel")
            params["sample"] = answer["sample"]
        elif request(work, method, action="check", **params) != {"accepted": "check"}:
            raise ValueError("Recovery unavailable")
        # Fail closed across a second power loss, even if submission is ambiguous.
        store.consume(checkpoint)
    except (Exception, KeyboardInterrupt):
        (work / "printer_data/gcodes" / name).unlink()
        raise
    return request(
        work, method, action="resume", timeout=2460 if "box" in record else 120, **params
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "status",
            "trace-load",
            *AIR_TESTS,
            "power-loss-status",
            "power-loss-permit",
            "power-loss-resume",
            "prepare",
            "prepare-start",
            "prepare-auto",
            "abort-prepare",
            *START,
            "confirm-loaded",
            "permit-resume",
            *FEED,
            *COLOUR,
            *COMMANDS,
        ],
    )
    parser.add_argument("--job", type=Path)
    parser.add_argument("--checkpoint")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if os.geteuid() == 0 or WORK.stat().st_uid != os.geteuid():
        parser.error("Run as the local print service user")
    if (args.action in (*START, "prepare-start", "prepare-auto")) != bool(args.job):
        parser.error(
            "Use --job only and always with prepare-start, prepare-auto, start, start-colour or start-auto"
        )
    if (args.action in ("power-loss-resume", "power-loss-permit")) != (args.checkpoint is not None):
        parser.error("Use --checkpoint only and always with power-loss-resume or power-loss-permit")
    if args.action not in ("status", "trace-load", "power-loss-status") and not args.yes:
        parser.error("Explicit --yes required for printer controls")
    try:
        if args.action.startswith("power-loss-"):
            print(json.dumps(recovery(WORK, args.action, args.checkpoint), allow_nan=False))
            return
        if args.action == "trace-load":
            for row in trace_load(WORK):
                print(json.dumps(row, allow_nan=False), flush=True)
            return
        print(json.dumps(operate(WORK, args.action, args.job), allow_nan=False))
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"{error}. Confirm status before retrying.\n")


if __name__ == "__main__":
    main()
