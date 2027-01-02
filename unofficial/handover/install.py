"""Install the authenticated release without taking ownership of any hardware."""

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path

EXTRA = "host/klipper/klippy/extras/plus4_handover.py"

RUNTIME = (
    "install.py",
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
    "host_store.py",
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
    "root-uuid.sh",
    "initramfs-hook.sh",
    "plus4-handover.service",
    "plus4-boot.service",
    "plus4-resident.service",
)


def extract(root, bundle, sha, control, agent_source=None):
    agent = control.agent
    archive = root / "host.zip"
    shutil.copyfile(bundle, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != sha:
        raise ValueError("Unexpected host digest")
    tree = root / "payload"
    with zipfile.ZipFile(archive) as z:
        names = agent.members(z, control.VERSION)
        if EXTRA in names or "recipe/unofficial/remote_agent.py" not in names:
            raise ValueError("Expected unmodified alpha.18 host ZIP")
        if agent_source is not None and z.read("recipe/unofficial/remote_agent.py") != agent_source:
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
        shutil.copyfile(tree / "recipe/unofficial/handover" / name, root / name)
    shutil.copyfile(tree / "recipe/unofficial/remote_agent.py", root / "remote_agent.py")
    shutil.copyfile(root / "candidate.py", tree / EXTRA)


def permissions(root, agent):
    archive = root / "host.zip"
    tree = root / "payload"
    for path in root.rglob("*"):
        executable = tree in path.parents and path.relative_to(tree).as_posix() in agent.EXECUTABLES
        path.chmod(0o755 if path.is_dir() or executable else 0o644)
    archive.chmod(0o600)
    root.chmod(0o755)


INIT = Path("/etc/initramfs-tools")


def directory(c, path):
    for parent in [*reversed(path.parents), path]:
        c.trusted(parent)
        c.ensure(parent.is_dir(), "expected a system directory")


def matches(c, path, source, mode):
    if not path.is_symlink() and not path.exists():
        return False
    c.trusted(path)
    info = path.stat()
    c.ensure(
        stat.S_IMODE(info.st_mode) == mode
        and path.is_file()
        and info.st_size == source.stat().st_size
        and path.read_bytes() == source.read_bytes(),
        "conflicting installation file",
    )
    return True


def publish(c, target, source, mode):
    # Never replace a pre-existing file, including after an interrupted run.
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        stage = Path(folder) / "file"
        shutil.copyfile(source, stage)
        stage.chmod(mode)
        with stage.open("rb") as f:
            os.fsync(f.fileno())
        os.link(stage, target)
        c.sync_dir(target.parent)


def deploy(c, archive, sha, profile, digest, prepare_boot):
    import fcntl

    c.check_platform()
    for parent in (
        c.BASE.parent,
        c.INSTALLED,
        c.resident.DISK.parent,
        c.STATE.parent,
        INIT / "hooks",
        INIT / "scripts/local-premount",
    ):
        directory(c, parent)
    c.STATE.mkdir(mode=0o711, exist_ok=True)
    c.trusted(c.STATE)
    c.STATE.chmod(0o711)
    scratch = tempfile.TemporaryDirectory
    with (c.STATE / "control.lock").open("a") as lock, scratch(dir=c.BASE.parent) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        disk = c.resident.DISK
        if disk.exists() or disk.is_symlink():
            directory(c, disk)
            c.ensure(stat.S_IMODE(disk.stat().st_mode) == 0o700, "unprotected recovery directory")
        c.ensure(
            c.resident.record(c) is None
            and not (c.STATE / "ledger").exists()
            and not (c.STATE / "request").exists(),
            "handover outstanding",
        )
        root = Path(tmp) / "release"
        root.mkdir()
        extract(root, archive, sha, c)
        if profile:
            c.ensure(
                len(profile) <= 65536 and hashlib.sha256(profile).hexdigest() == digest,
                "wrong profile",
            )
            (root / c.printing.MANIFEST).write_bytes(profile)
            if json.loads(profile)["box"] == "none":
                (root / "uart-only").write_bytes(b"v1\n")
        else:
            c.ensure(not digest, "missing profile")
        permissions(root, c.agent)
        final = c.BASE
        try:
            c.BASE = root
            c.ensure(c.snapshot()[:2] == [c.KLIPPER, c.MOONRAKER], "stock services unavailable")
            box = c.health()
            c.check_ports(box, True)
            if profile:
                c.printing.check_manifest(c, {"sha256": sha, "box": box}, digest)
        finally:
            c.BASE = final
        units = (c.UNIT, c.resident.UNIT, c.resident.BOOT)
        files = [(c.INSTALLED / name, name, 0o644) for name in units] + [
            (INIT / "hooks/plus4-tools", "initramfs-hook.sh", 0o755),
            (INIT / "scripts/local-premount/plus4-proof", "premount.sh", 0o755),
            (INIT / "scripts/local-premount/plus4-root-uuid", "root-uuid.sh", 0o755),
        ]
        missing = [
            (path, name, mode)
            for path, name, mode in files
            if not matches(c, path, root / name, mode)
        ]
        existing = final.exists() or final.is_symlink()
        if existing:
            directory(c, final)
            c.ensure(
                {p.name for p in final.iterdir()} == {p.name for p in root.iterdir()},
                "different installation",
            )
            for file in root.iterdir():
                if file.is_file():
                    c.ensure(
                        matches(c, final / file.name, file, stat.S_IMODE(file.stat().st_mode)),
                        "missing file",
                    )
        else:
            c.ensure(len(missing) == len(files), "orphaned installation files")
        for unit in units:
            result = c.systemctl(
                "show", "--property=LoadState,ActiveState,FragmentPath,DropInPaths", unit
            )
            fields = dict(
                line.split("=", 1) for line in result.stdout.decode().splitlines() if "=" in line
            )
            c.ensure(
                result.returncode in (0, 4)
                and fields.get("ActiveState") in ("inactive", "failed")
                and not fields.get("DropInPaths")
                and (
                    fields.get("LoadState") == "not-found"
                    or (existing and fields.get("FragmentPath") == str(c.INSTALLED / unit))
                ),
                "conflicting service",
            )
        disk.mkdir(mode=0o700, exist_ok=True)
        if not existing:
            root.rename(final)
            c.sync_dir(final.parent)
        for target, name, mode in missing:
            publish(c, target, final / name, mode)
        c.verify_release(sha)
        c.ensure(c.systemctl("daemon-reload", timeout=60).returncode == 0, "reload failed")
        for unit in units:
            c.properties(unit)
        if prepare_boot:
            subprocess.run(
                ["/usr/sbin/update-initramfs", "-u", "-k", platform.release()],
                check=True,
                timeout=420,
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
        c.ensure(
            c.systemctl("enable", c.resident.BOOT, timeout=60).returncode == 0
            and c.systemctl("is-enabled", c.resident.BOOT).stdout.strip() == b"enabled",
            "boot recovery disabled",
        )
        os.sync()
        return dict(
            version=c.VERSION,
            sha256=sha,
            state="installed",
            active=False,
            **({"profile_sha256": digest} if profile else {}),
        )
