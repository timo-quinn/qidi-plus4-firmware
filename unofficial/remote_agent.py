"""Read-only probe and inactive staging receiver. Stock Python 3.7, stdlib only."""

import configparser
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote


class Refusal(ValueError):
    pass


BOARDS = {
    "mcu": (
        "v0.12.0-65-g96ab9069-dirty-20240301_100458-mkspi",
        "stm32f103xe",
        72000000,
        "/dev/ttyS2",
    ),
    "mcu U_1": (
        "v0.12.0-65-g96ab9069-dirty-20240301_100654-mkspi",
        "stm32f401xc",
        84000000,
        "/dev/ttyS0",
    ),
    "mcu mcu_box1": ("KLP_MCU_MKS_V1_1.1.1", "stm32f401xc", 84000000, None),
}
BOX = re.compile(
    r"/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1\.1\.1_[A-Za-z0-9][A-Za-z0-9_.-]*-if00"
)
MAX_BYTES = 96 * 1024**2
MAX_EXPANDED = 256 * 1024**2
EXECUTABLES = {
    "runtime/usr/bin/python3.12",
    "runtime/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
}
HELPER = "host/klipper/klippy/chelper/c_helper.so"
REQUIRED = EXECUTABLES | {
    "host/klipper/klippy/klippy.py",
    HELPER,
    "host/klipper/LICENSE",
    "recipe/unofficial/stack.py",
    "recipe/LICENSE",
    "recipe/NOTICE",
}


def metadata(version):
    return {"version": version, "architecture": "arm64", "scope": "retained-controllers-inactive"}


def validate(status):
    if (
        status.get("webhooks", {}).get("state") != "ready"
        or status.get("print_stats", {}).get("state") not in ("standby", "complete", "cancelled")
        or status.get("pause_resume", {}).get("is_paused") is not False
        or status.get("virtual_sdcard", {}).get("is_active") is not False
        or status.get("idle_timeout", {}).get("state") not in ("Idle", "Ready")
    ):
        raise Refusal("Printer must be ready and idle")
    heaters = status.get("heaters", {}).get("available_heaters")
    if not isinstance(heaters, list) or not {
        "extruder",
        "heater_bed",
        "heater_generic chamber",
    } <= set(heaters):
        raise Refusal("Missing heater inventory")
    for name in heaters:
        target = status.get(name, {}).get("target")
        if type(target) not in (int, float) or target != 0:
            raise Refusal("Every heater target must be zero")
    settings = {k.lower(): v for k, v in status.get("configfile", {}).get("settings", {}).items()}
    if {k for k in settings if k == "mcu" or k.startswith("mcu ")} != {k.lower() for k in BOARDS}:
        raise Refusal("Expected the two UART controllers and one Box")
    for name, (version, chip, clock, uart) in BOARDS.items():
        obj = status.get(name, {})
        constants = obj.get("mcu_constants", {})
        cfg = settings[name.lower()]
        path = cfg.get("serial", "")
        if (
            obj.get("mcu_version") != version
            or constants.get("MCU") != chip
            or str(constants.get("CLOCK_FREQ")) != str(clock)
            or str(constants.get("PWM_MAX")) != "255"
            or (uart and (path != uart or str(cfg.get("baud")) != "500000"))
            or (not uart and not BOX.fullmatch(path))
        ):
            raise Refusal("Retained controller mismatch for " + name)


def query(port, names):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        conn.request(
            "GET", "/printer/objects/query?" + "&".join(quote(name, safe="=") for name in names)
        )
        reply = conn.getresponse()
        if reply.status != 200:
            raise Refusal("Local Moonraker query failed")
        return json.loads(reply.read(4 * 1024**2))["result"]["status"]
    finally:
        conn.close()


def preflight(home, port):
    if (
        platform.machine() != "aarch64"
        or os.geteuid() == 0
        or Path("/dev_info.txt").read_text().strip() != "QIDI@x-plus_4"
    ):
        raise Refusal("Expected an unprivileged Plus4 ARM64 session")
    config = configparser.ConfigParser(interpolation=None)
    # The stock version file lives under /root. Only cat runs with elevated rights.
    config.read_string(
        subprocess.check_output(
            ["/usr/bin/sudo", "-n", "/bin/cat", "--", "/root/xindi/version"],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).decode()
    )
    if config.get("version", "soc", fallback="").strip().lstrip("Vv") != "2.1.3":
        raise Refusal("Expected stock SOC 2.1.3")
    if shutil.disk_usage(home).free < 512 * 1024**2:
        raise Refusal("Need 512 MiB free in the SSH home")
    heaters = query(port, ["heaters"])["heaters"]["available_heaters"]
    if not isinstance(heaters, list) or not 3 <= len(heaters) <= 32:
        raise Refusal("Unknown heater inventory")
    validate(
        query(
            port,
            [
                "webhooks",
                "idle_timeout",
                "print_stats",
                "virtual_sdcard",
                "pause_resume",
                "configfile=settings",
                "heaters",
                *heaters,
                *BOARDS,
            ],
        )
    )


def members(archive, version):
    entries = archive.infolist()
    if len(entries) > 12000 or sum(e.file_size for e in entries) > MAX_EXPANDED:
        raise Refusal("Bundle exceeds extraction limits")
    names = set()
    for entry in entries:
        name = entry.filename
        if (
            name in names
            or entry.orig_filename != name
            or "\\" in name
            or not name.isprintable()
            or {".", "..", ""} & set(name.split("/"))
            or not (
                name == "release.json"
                or name.startswith(("recipe/", "host/klipper/", "runtime/usr/"))
            )
            or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
        ):
            raise Refusal("Unsafe bundle member")
        names.add(name)
    if (
        not REQUIRED <= names
        or "release.json" not in names
        or json.loads(archive.read("release.json")) != metadata(version)
    ):
        raise Refusal("Incomplete or incompatible host bundle")
    return names


def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700)
    ):
        raise Refusal("Expected a private staging directory")


def mode(name):
    return 0o700 if name in EXECUTABLES else 0o600


def verify_tree(folder, archive, names):
    private_dir(folder)
    expected = set(names)
    latest_source = 0
    helper_time = 0
    directories = {parent.as_posix() for name in names for parent in Path(name).parents}
    for item in folder.rglob("*"):
        name = item.relative_to(folder).as_posix()
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode) and name in directories:
            private_dir(item)
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or name not in expected
            or (
                os.name == "posix"
                and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode(name))
            )
            or info.st_size != archive.getinfo(name).file_size
            or item.read_bytes() != archive.read(name)
        ):
            raise Refusal("Staged files differ, refusing overwrite")
        if name == HELPER:
            helper_time = info.st_mtime
        elif name.startswith("host/klipper/klippy/"):
            latest_source = max(latest_source, info.st_mtime)
        expected.remove(name)
    if expected:
        raise Refusal("Missing staged files, refusing overwrite")
    if helper_time < latest_source:
        raise Refusal("Klippy helper is older than its sources")


def stage(home, version, sha, stream, recheck):
    if not re.fullmatch(r"0\.1\.0-alpha\.[0-9]+", version):
        raise Refusal("Invalid release name")
    parent = home / ".plus4-unofficial"
    parent.mkdir(mode=0o700, exist_ok=True)
    private_dir(parent)
    dest = parent / version
    with tempfile.TemporaryFile(dir=parent) as buf:
        digest = hashlib.sha256()
        while True:
            chunk = stream.read(1024**2)
            if not chunk:
                break
            if buf.tell() + len(chunk) > MAX_BYTES:
                raise Refusal("Bundle too large")
            digest.update(chunk)
            buf.write(chunk)
        if digest.hexdigest() != sha:
            raise Refusal("Bundle SHA-256 mismatch")
        with zipfile.ZipFile(buf) as archive:
            names = members(archive, version)
            if dest.exists() or dest.is_symlink():
                verify_tree(dest, archive, names)
                return "unchanged"
            with tempfile.TemporaryDirectory(dir=parent) as temp:
                root = Path(temp) / "payload"
                root.mkdir(mode=0o700)
                for name in sorted(names):
                    target = root / name
                    for parent_dir in reversed(Path(name).parents):
                        (root / parent_dir).mkdir(mode=0o700, exist_ok=True)
                    with target.open("xb") as out, archive.open(name) as src:
                        shutil.copyfileobj(src, out)
                    target.chmod(mode(name))
                    # Klippy compares mtimes before loading the prebuilt helper.
                    # Archive order must never trigger a compiler on the printer.
                    if name.startswith("host/klipper/klippy/"):
                        stamp = 946684802 if name == HELPER else 946684800
                        os.utime(target, (stamp, stamp))
                verify_tree(root, archive, names)
                recheck()
                if dest.exists() or dest.is_symlink():
                    raise Refusal("Concurrent staging detected")
                root.rename(dest)
    return "staged"


def main(action, port, version, sha):
    os.umask(0o077)
    home = Path.home()

    def check():
        preflight(home, int(port))

    check()
    if action == "check":
        state = "eligible"
    elif action == "stage":
        state = stage(home, version, sha, sys.stdin.buffer, check)
    else:
        raise Refusal("Unknown action")
    print(json.dumps({"state": state, "version": version, "active": False, "sha256": sha}))


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Refusal as exc:
        print(json.dumps({"refused": str(exc)}))
        sys.exit(1)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        configparser.Error,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
        http.client.HTTPException,
    ):
        print(json.dumps({"refused": "Could not verify printer state or stage bundle"}))
        sys.exit(1)
