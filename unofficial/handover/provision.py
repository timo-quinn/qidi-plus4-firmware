"""Assemble a separate administrator-controlled handover tree offline."""

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from .. import remote_agent as agent
from . import control, printing

HERE = Path(__file__).resolve().parent
EXTRA = "host/klipper/klippy/extras/plus4_handover.py"

RUNTIME = (
    "candidate.py",
    "accounts.py",
    "accessories.py",
    "box_environment.py",
    "panel_files.py",
    "panel_images.py",
    "panel_more.py",
    "panel_mqtt.py",
    "panel_accounts.py",
    "panel_wifi.py",
    "feed.py",
    "incidents.py",
    "colours.py",
    "reload_store.py",
    "runout.py",
    "station.py",
    "control.py",
    "resident.py",
    "printing.py",
    "printctl.py",
    "slicer.py",
    "octoprint.py",
    "box_view.py",
    "job_library.py",
    "cloud.py",
    "updates.py",
    "usb.py",
    "job_history.py",
    "run_log.py",
    "power_loss.py",
    "preferences.py",
    "dashboard.py",
    "peripherals.py",
    "announcements.py",
    "lighting.py",
    "manual.py",
    "print_status.py",
    "bridge_rpc.py",
    "camera.py",
    "timelapse.py",
    "reporting.py",
    "mqtt_controls.py",
    "mqtt_bridge.py",
    "mqtt_report.py",
    "device_report.py",
    "pairing.py",
    "notifier.py",
    "studio.py",
    "premount.sh",
    "initramfs-hook.sh",
    control.UNIT,
    control.resident.BOOT,
    control.resident.UNIT,
)


def qualify(calibration, trace, machine, box, slot):
    from ..box.inventory import unique_keys
    from ..box.transport import Transport

    if (
        not calibration
        or not trace
        or calibration.stat().st_size > 4096
        or trace.stat().st_size > 4194304
    ):
        raise ValueError("Supply bounded feed calibration and trace files together")
    limits = json.loads(calibration.read_bytes(), object_pairs_hook=unique_keys)
    data = trace.read_bytes()
    printing.check_feed(limits, machine, box, slot)
    if limits["trace_sha256"] != printing.digest(data):
        raise ValueError("Feed trace digest mismatch")
    plan = Transport(max_age=1, stall_timeout=30, operation_timeout=120)
    counters = None
    rows = data.splitlines()
    if not 4 <= len(rows) <= 1200:
        raise ValueError("Expected a complete manual load trace")
    for i, line in enumerate(rows):
        row = json.loads(line, object_pairs_hook=unique_keys)
        action = ("select", "load")[i] if i < 2 else "observe"
        expected = {"now", "sampled_at", "status"}
        if i < 2:
            expected.add("action")
        if i == 0:
            expected.add("slot")
        printing.require(
            set(row) == expected
            and row.get("action", "observe") == action
            and row.get("slot", slot) == slot,
            "unexpected load trace request",
        )
        sample = row["status"]
        box_state = sample["plus4_box box1"]
        current = box_state.get("lane_changes")
        printing.require(
            isinstance(current, list)
            and len(current) == 4
            and all(type(n) is int and n >= 0 for n in current)
            and (counters is None or counters == current)
            and "path_changes" in box_state
            and set(sample)
            == {
                "webhooks",
                "print_stats",
                "pause_resume",
                "plus4_box box1",
                "filament_switch_sensor filament",
            }
            and box_state.get("trace_source") == printing.trace_source(machine, box, slot),
            "mismatched trace source, missing counters or changed spool during load",
        )
        counters = current
        result = plan.step(**row)
        printing.require(
            not result["reason"] and (result["phase"] == "loaded") == (i == len(rows) - 1),
            "expected ordered, uninterrupted path and inlet evidence",
        )
    printing.require(result["loaded_slot"] == slot, "wrong loaded lane")
    return limits


def colours_from(path, machine, box, slot):
    from ..box.inventory import unique_keys
    from ..printer.service import ServicePath

    printing.require(path.stat().st_size <= 8192, "oversized colour profile")
    profile = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
    printing.require(
        isinstance(profile, dict)
        and set(profile) - {"automatic"} == {"tools", "service", "hotend", "park_mm"}
        and isinstance(profile["tools"], dict)
        and 2 <= len(profile["tools"]) <= 4,
        "invalid colour settings",
    )
    ServicePath(profile["service"])
    lanes = profile["lanes"] = {}
    for lane in printing.colour_lanes(profile):
        lanes[lane] = qualify(
            path.with_name(lane + ".json"), path.with_name(lane + ".jsonl"), machine, box, lane
        )
    printing.check_colours(profile, machine, box, slot)
    return profile


def prepare(
    bundle,
    sha,
    out,
    *,
    profile=None,
    machine=None,
    box=None,
    no_box=False,
    panel=None,
    slot=None,
    calibration=None,
    trace=None,
    colours=None,
    box_environment=False,
    box_air_test=False,
    reader_map=None,
    automatic_tags=False,
    power_loss=False,
):
    if (
        type(no_box) is not bool
        or box == "none"
        or no_box
        and (
            box is not None
            or box_environment
            or box_air_test
            or automatic_tags
            or any(value is not None for value in (reader_map, slot, calibration, trace, colours))
        )
    ):
        raise ValueError("Use --no-box alone for a printer without a Box")
    if out.exists() or out.is_symlink():
        raise FileExistsError("Use a new output directory")
    if not bundle.is_file() or bundle.stat().st_size > agent.MAX_BYTES:
        raise ValueError("Invalid ZIP")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        root = Path(temp) / "plus4-handover"
        root.mkdir()
        archive = root / "host.zip"
        shutil.copyfile(bundle, archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != sha:
            raise ValueError("Unexpected host digest")
        tree = root / "payload"
        with zipfile.ZipFile(archive) as z:
            names = agent.members(z, control.VERSION)
            if EXTRA in names or "recipe/unofficial/remote_agent.py" not in names:
                raise ValueError("Expected unmodified alpha.17 host ZIP")
            if z.read("recipe/unofficial/remote_agent.py") != Path(
                agent.__file__
            ).read_bytes().replace(b"\r\n", b"\n"):
                raise ValueError("Receiver and ZIP versions differ")
            for name in sorted(names):
                target = tree / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                if name.startswith("host/klipper/klippy/"):
                    stamp = 946684802 if name == agent.HELPER else 946684800
                    os.utime(target, (stamp, stamp))
        for name in RUNTIME:
            shutil.copyfile(HERE / name, root / name)
        shutil.copyfile(tree / "recipe/unofficial/remote_agent.py", root / "remote_agent.py")
        shutil.copyfile(root / "candidate.py", tree / EXTRA)
        if no_box:
            (root / "uart-only").write_bytes(b"v1\n")
        if (
            box_environment
            or box_air_test
            or automatic_tags
            or power_loss
            or reader_map is not None
            or any(
                item is not None
                for item in (profile, machine, box, panel, slot, calibration, trace, colours)
            )
        ):
            if no_box:
                box = "none"
            if not all((profile, machine, box)):
                raise ValueError(
                    "Print provisioning requires a commissioned profile, machine ID and --box or --no-box"
                )
            feed = qualify(calibration, trace, machine, box, slot) if calibration or trace else None
            printing.provision(
                root,
                profile,
                sha,
                machine,
                box,
                panel=panel,
                box_environment=box_environment,
                box_air_test=box_air_test,
                reader_map=reader_map,
                automatic_tags=automatic_tags,
                power_loss=power_loss,
                slot=slot,
                feed=feed,
                colours=colours_from(colours, machine, box, slot) if colours else None,
            )
        for path in root.rglob("*"):
            executable = (
                path.is_relative_to(tree) and path.relative_to(tree).as_posix() in agent.EXECUTABLES
            )
            path.chmod(0o755 if path.is_dir() or executable else 0o644)
        archive.chmod(0o600)
        root.chmod(0o755)
        root.rename(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--commissioned-profile", type=Path)
    parser.add_argument("--machine-id")
    topology = parser.add_mutually_exclusive_group()
    topology.add_argument("--box")
    topology.add_argument(
        "--no-box", action="store_true", help="Require just the two stock UART controllers"
    )
    parser.add_argument(
        "--box-environment", action="store_true", help="Read Box climate and both thermistors"
    )
    parser.add_argument(
        "--box-air-test",
        action="store_true",
        help="Enable bounded cold fan checks with --box-environment and no commissioned lane",
    )
    parser.add_argument(
        "--box-reader-map",
        help="Measured reader number for each lane A through D, two lanes per reader",
    )
    parser.add_argument(
        "--box-auto-tags",
        action="store_true",
        help="Allow opt-in stationary scans at startup and insertion",
    )
    parser.add_argument(
        "--power-loss",
        action="store_true",
        help="Enable attended recovery for external filament, a guarded lane or automatic colours with measured travel",
    )
    parser.add_argument("--panel", choices=["2.1.3"])
    parser.add_argument("--box-slot", choices=["slot0", "slot1", "slot2", "slot3"])
    parser.add_argument("--feed-calibration", type=Path)
    parser.add_argument("--feed-trace", type=Path)
    parser.add_argument("--colours", type=Path)
    args = parser.parse_args()
    prepare(
        args.bundle,
        args.sha256,
        args.out,
        profile=args.commissioned_profile,
        machine=args.machine_id,
        box=args.box,
        no_box=args.no_box,
        panel=args.panel,
        box_environment=args.box_environment,
        box_air_test=args.box_air_test,
        reader_map=args.box_reader_map,
        automatic_tags=args.box_auto_tags,
        power_loss=args.power_loss,
        slot=args.box_slot,
        calibration=args.feed_calibration,
        trace=args.feed_trace,
        colours=args.colours,
    )
    result = {"version": control.VERSION, "sha256": args.sha256, "installed": False}
    if args.commissioned_profile:
        result["profile_sha256"] = printing.digest((args.out / printing.MANIFEST).read_bytes())
    print(json.dumps(result))
