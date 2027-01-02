"""Privileged host coordinator. Only operate on the fixed system service set."""

import configparser
import hashlib
import json
import os
import platform
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

if __package__:
    from .. import remote_agent as agent
    from . import printing, resident
else:
    # Installed under a root-owned administrator directory. Never import from HOME.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import printing
    import remote_agent as agent
    import resident

BASE = Path("/usr/local/lib/plus4-handover")
INSTALLED = Path("/etc/systemd/system")
STATE = Path("/run/plus4-recovery")
UNITS = Path("/run/systemd/system")
UNIT = "plus4-handover.service"
KLIPPER = "klipper.service"
MOONRAKER = "moonraker.service"
SCREEN = "makerbase-client.service"
LINK = "QIDILink-client.service"
STOCK = (KLIPPER, MOONRAKER, SCREEN, LINK)
VERSION = printing.BASE_VERSION
SOCKET_PORT = 7125


def ensure(ok, reason):
    if not ok:
        raise ValueError(reason)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(name, value, directory=None):
    folder = directory or STATE
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as handle:
        handle.write(json.dumps(value, sort_keys=True).encode())
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, folder / name)
    if directory is not None:
        sync_dir(folder)


def read(name):
    return json.loads((STATE / name).read_bytes())


def systemctl(*args, timeout=12):
    return subprocess.run(
        ["/usr/bin/systemctl", "--system", *args],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )


def properties(name):
    ensure(name in (*STOCK, UNIT, resident.UNIT, resident.BOOT), "unknown service")
    result = systemctl(
        "show",
        "--property=ActiveState,SubState,LoadState,MainPID,User,InvocationID,FragmentPath,DropInPaths,NeedDaemonReload",
        name,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.decode().splitlines() if "=" in line)
    if (
        result.returncode in (0, 4)
        and name in (SCREEN, LINK)
        and fields.get("LoadState") == "not-found"
    ):
        return {"ActiveState": "inactive"}
    if (
        result.returncode == 0
        and name == LINK
        and fields.get("LoadState") == "masked"
        and fields.get("ActiveState") == "inactive"
        and fields.get("SubState") == "dead"
        and fields.get("MainPID") == "0"
    ):
        # The administrator's mask already prevents starts. Omit FragmentPath
        # so interlock() leaves it alone and snapshot() records no restart.
        return {"ActiveState": "inactive"}
    ensure(result.returncode == 0 and fields.get("LoadState") == "loaded", "service unavailable")
    if name in (UNIT, resident.UNIT, resident.BOOT):
        ensure(
            fields.get("FragmentPath") == "/etc/systemd/system/" + name
            and not fields.get("DropInPaths")
            and fields.get("NeedDaemonReload") == "no"
            and fields.get("User") == ("root" if name == resident.BOOT else "mks"),
            "unexpected handover unit",
        )
    return fields


def snapshot(retrying=()):
    active = []
    for name in STOCK:
        fields = properties(name)
        state = fields["ActiveState"]
        if state == "failed" and name in retrying:
            continue
        ensure(state in ("active", "inactive"), "stock service not settled")
        if state == "active":
            if name in (KLIPPER, MOONRAKER):
                ensure(
                    fields["SubState"] == "running" and int(fields["MainPID"]) > 1,
                    "missing stock process",
                )
            active.append(name)
    return active


def change(action, name):
    ensure(action in ("start", "stop") and name in STOCK, "invalid stock operation")
    ensure(systemctl(action, name, timeout=16).returncode == 0, "stock service transition failed")


def check_platform():
    ensure(
        platform.machine() == "aarch64"
        and Path("/dev_info.txt").read_text().strip() == "QIDI@x-plus_4",
        "unexpected platform",
    )
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read("/root/xindi/version")
    ensure(cfg.get("version", "soc").strip().lstrip("Vv") == "2.1.3", "expected stock SOC 2.1.3")


def stock_pid():
    service = properties(KLIPPER)
    pid = int(service["MainPID"])
    ensure(
        pid > 1 and service.get("User") == "mks" and service["ActiveState"] == "active",
        "unknown Klippy owner",
    )
    return pid


def uart_only():
    # This administrator choice applies to diagnostics, printing and recovery.
    # An absent or unresponsive USB controller is never an opt-in.
    marker = BASE / "uart-only"
    if not marker.is_symlink() and not marker.exists():
        return False
    trusted(BASE)
    trusted(marker)
    ensure(marker.is_file() and marker.read_bytes() == b"v1\n", "invalid UART-only marker")
    return True


def valid_device(box):
    return uart_only() if box == "none" else agent.BOX.fullmatch(box)


def check_ports(box, stock, candidate_pid=None, panel=False):
    ensure(valid_device(box), "unknown Box path")
    devices = {}
    paths = ["/dev/ttyS0", "/dev/ttyS2"]
    if box == "none":
        try:
            attached = os.listdir("/dev/serial/by-id")
        except FileNotFoundError:
            attached = []
        ensure(not any("QIDI_BOX" in name.upper() for name in attached), "unexpected attached Box")
    else:
        paths.append(box)
    if panel:
        paths.append("/dev/ttyS1")
    for path in paths:
        info = os.stat(path)
        ensure(stat.S_ISCHR(info.st_mode), "expected controller device")
        devices[info.st_rdev] = set()
        if path == "/dev/ttyS1":
            screen_id = info.st_rdev
    ensure(len(devices) == len(paths), "overlapping devices")
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            for fd in (proc / "fd").iterdir():
                try:
                    info = fd.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISCHR(info.st_mode) and info.st_rdev in devices:
                    devices[info.st_rdev].add(int(proc.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
    if stock and panel:
        # Stock Klippy never owns the panel UART.
        # Require it free immediately before restarting makerbase-client.
        ensure(not devices.pop(screen_id), "panel still in use")
    expected = {stock_pid()} if stock else ({candidate_pid} if candidate_pid else set())
    ensure(all(owners == expected for owners in devices.values()), "controller ownership mismatch")


def validate_uarts(status):
    # The staging receiver checks a three-controller set only.
    # Keep it byte-identical and verify this smaller set independently.
    ensure(
        status.get("webhooks", {}).get("state") == "ready"
        and status.get("print_stats", {}).get("state") in ("standby", "complete", "cancelled")
        and status.get("pause_resume", {}).get("is_paused") is False
        and status.get("virtual_sdcard", {}).get("is_active") is False
        and status.get("idle_timeout", {}).get("state") in ("Idle", "Ready"),
        "Printer must be ready and idle",
    )
    check_heaters(status)
    raw = status.get("configfile", {}).get("settings", {})
    settings = {k.lower(): v for k, v in raw.items()}
    ensure(
        len(settings) == len(raw)
        and {k for k in settings if k == "mcu" or k.startswith("mcu ")} == {"mcu", "mcu u_1"}
        and status.get("mcu mcu_box1", {}) == {},
        "Expected only the two UART controllers",
    )
    for name in ("mcu", "mcu U_1"):
        version, chip, clock, port = agent.BOARDS[name]
        cfg = settings[name.lower()]
        obj = status.get(name, {})
        constants = obj.get("mcu_constants", {})
        ensure(
            cfg.get("serial") == port
            and str(cfg.get("baud")) == "500000"
            and obj.get("mcu_version") == version
            and constants.get("MCU") == chip
            and str(constants.get("CLOCK_FREQ")) == str(clock)
            and str(constants.get("PWM_MAX")) == "255",
            "Retained controller mismatch for " + name,
        )


def check_heaters(status):
    heaters = status.get("heaters", {}).get("available_heaters")
    ensure(
        isinstance(heaters, list)
        and 3 <= len(heaters) <= 32
        and {"extruder", "heater_bed", "heater_generic chamber"} <= set(heaters),
        "Missing heater inventory",
    )
    for name in heaters:
        target = status.get(name, {}).get("target")
        ensure(type(target) in (int, float) and target == 0, "Every heater target must be zero")


def check_temperatures(status):
    for name in status["heaters"]["available_heaters"]:
        temp = status[name].get("temperature")
        ensure(type(temp) in (float, int) and 0 < temp < 45, "missing or elevated temperature")


def cool(status):
    direct = uart_only()
    if direct:
        validate_uarts(status)
    else:
        agent.validate(status)
    check_temperatures(status)
    if direct:
        return "none"
    settings = {k.lower(): v for k, v in status["configfile"]["settings"].items()}
    return settings["mcu mcu_box1"]["serial"]


def objects(heaters):
    return [
        "webhooks",
        "idle_timeout",
        "print_stats",
        "virtual_sdcard",
        "pause_resume",
        "heaters",
        *heaters,
        *agent.BOARDS,
    ]


class StockBusy(ValueError):
    """Stock reports activity with cold heaters and no print or pause."""


def health():
    heaters = agent.query(SOCKET_PORT, ["heaters"])["heaters"]["available_heaters"]
    ensure(isinstance(heaters, list) and 3 <= len(heaters) <= 32, "invalid heater list")
    status = agent.query(SOCKET_PORT, [*objects(heaters), "configfile=settings"])
    if (
        status.get("idle_timeout", {}).get("state") == "Printing"
        and status.get("webhooks", {}).get("state") == "ready"
        and status.get("print_stats", {}).get("state") == "standby"
        and status.get("virtual_sdcard", {}).get("is_active") is False
        and status.get("pause_resume", {}).get("is_paused") is False
    ):
        check_heaters(status)
        check_temperatures(status)
        raise StockBusy("Printer must be ready and idle")
    return cool(status)


def last_idle(box):
    # Re-query the running Klippy directly after the API and display are stopped.
    pid = stock_pid()
    argv = Path("/proc", str(pid), "cmdline").read_bytes().split(b"\0")
    path = argv[argv.index(b"-a") + 1]
    ensure(path.startswith(b"/"), "expected an absolute Klippy socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        conn.connect(path)
        peer = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        ensure(peer == pid, "unexpected Klippy socket owner")

        def query(names, seq):
            request = {"id": seq, "method": "objects/query", "params": {"objects": names}}
            conn.sendall(json.dumps(request).encode() + b"\x03")
            data = bytearray()
            while b"\x03" not in data:
                chunk = conn.recv(65536)
                ensure(chunk and len(data) < 4194304, "invalid Klippy response")
                data.extend(chunk)
            result = json.loads(data.split(b"\x03")[0])
            ensure(result["id"] == seq, "unexpected Klippy response")
            return result["result"]["status"]

        heaters = query({"heaters": None}, 1)["heaters"]["available_heaters"]
        names = dict.fromkeys(objects(heaters))
        names["configfile"] = ["settings"]
        ensure(cool(query(names, 2)) == box, "Box changed before takeover")


def trusted(path):
    info = path.lstat()
    ensure(
        info.st_uid == 0
        and not info.st_mode & 0o022
        and (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)),
        "untrusted service path",
    )


def verify_release(sha):
    ensure(re.fullmatch("[0-9a-f]{64}", sha), "missing release digest")
    for path in (
        BASE,
        BASE / "host.zip",
        BASE / "candidate.py",
        BASE / "payload",
        BASE / UNIT,
        INSTALLED / UNIT,
    ):
        trusted(path)
    ensure(
        (BASE / UNIT).read_bytes() == (INSTALLED / UNIT).read_bytes(),
        "installed handover unit differs from the provisioned copy",
    )
    archive = BASE / "host.zip"
    ensure(
        archive.stat().st_size <= agent.MAX_BYTES
        and hashlib.sha256(archive.read_bytes()).hexdigest() == sha,
        "host ZIP hash mismatch",
    )
    tree = BASE / "payload"
    extra = "host/klipper/klippy/extras/plus4_handover.py"
    with zipfile.ZipFile(archive) as z:
        expected = agent.members(z, VERSION) | {extra}
        if __package__:
            from .install import RUNTIME
        else:
            from install import RUNTIME
        for name in (*RUNTIME, "remote_agent.py"):
            trusted(BASE / name)
            prefix = "recipe/unofficial/" + ("" if name == "remote_agent.py" else "handover/")
            ensure(
                prefix + name in expected and (BASE / name).read_bytes() == z.read(prefix + name),
                "changed supervisor file",
            )
        for path in tree.rglob("*"):
            trusted(path)
            if path.is_dir():
                continue
            name = path.relative_to(tree).as_posix()
            ensure(name in expected, "unexpected host file")
            body = (BASE / "candidate.py").read_bytes() if name == extra else z.read(name)
            ensure(path.read_bytes() == body, "changed host file")
            expected.remove(name)
        ensure(not expected, "incomplete host tree")


def candidate_config(box, request):
    # RuntimeDirectory is owned by the unprivileged candidate. Never follow a
    # path inside it as root. Pass a read-only, validated device name instead.
    data = {"box": box}
    if "profile" in request:
        data.update(profile=request["profile"], sha256=request["sha256"])
    save("device", data)
    (STATE / "device").chmod(0o644)


def invocation():
    token = os.environ["INVOCATION_ID"]
    ensure(re.fullmatch("[0-9a-f]{32}", token), "missing service invocation")
    return token


def interlock(token, enable):
    # Runtime-only guards keep a second client from restarting stock during
    # takeover. Unique names let a partial prepare unwind its own files.
    ensure(re.fullmatch("[0-9a-f]{32}", token), "invalid interlock token")
    content = b"[Unit]\nConditionPathExists=!/run/plus4-recovery/ledger\n"
    paths = {}
    for name in STOCK:
        directory = UNITS / (name + ".d")
        path = directory / ("95-plus4-" + token + ".conf")
        if enable:
            if "FragmentPath" not in properties(name):
                continue
            directory.mkdir(mode=0o755, exist_ok=True)
            trusted(directory)
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
                f.write(content)
            os.chmod(f.name, 0o644)
            os.link(f.name, path)
            os.unlink(f.name)
            paths[name] = path
        elif path.exists():
            trusted(directory)
            trusted(path)
            ensure(path.read_bytes() == content, "modified runtime guard")
            path.unlink()
    ensure(systemctl("daemon-reload", timeout=25).returncode == 0, "cannot reload runtime guards")
    for name, path in paths.items():
        ensure(str(path) in properties(name)["DropInPaths"].split(), "guard not loaded")


def prepare(unit=UNIT):
    token = invocation()
    ensure(not (STATE / "ledger").exists(), "pending stock recovery")
    request = read("request")
    (STATE / "request").unlink()
    ensure(request.get("unit", UNIT) == unit, "wrong unit request")
    check_platform()
    verify_release(request["sha256"])
    active = snapshot()
    ensure(active[:2] == [KLIPPER, MOONRAKER], "stock services required")
    box = health()
    check_ports(box, True)
    candidate_config(box, request)
    # ExecStopPost can now compensate even if this process never returns.
    ledger = {
        "token": token,
        "active": active,
        "box": box,
        "sha256": request["sha256"],
        "unit": unit,
    }
    panel = False
    if unit == resident.UNIT:
        if "profile" in request:
            ledger["profile"] = request["profile"]
            panel = printing.check_manifest(sys.modules[__name__], ledger, request["profile"])
        resident.begin(sys.modules[__name__], ledger, request)
    save("ledger", ledger)
    interlock(token, True)
    ensure(snapshot() == active and health() == box, "stock changed while arming")
    for name in reversed(active):
        if name == KLIPPER:
            last_idle(box)
        change("stop", name)
    ensure(not snapshot(), "stock service still running")
    if panel:
        check_ports(box, False, None, True)
    else:
        check_ports(box, False)


def restored(box):
    # Stock Klippy may reset the MCUs for its own configuration, then
    # reconnect through a systemd restart before Moonraker is ready.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            if health() == box:
                check_ports(box, True)
                if time.monotonic() < deadline:
                    return
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(1, remaining))
    raise ValueError("stock health unconfirmed")


def recover_with_deadline(token):
    # Leave a margin inside TimeoutStopSec. The ledger survives a timeout.
    import signal

    def expired(*_):
        raise RuntimeError("stock recovery deadline exceeded")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(165)
    try:
        recover(token)
    finally:
        signal.alarm(0)


def recover(token):
    if not (STATE / "ledger").exists():
        return
    ledger = read("ledger")
    active = ledger["active"]
    ensure(
        ledger["token"] == token and re.fullmatch("[0-9a-f]{32}", token),
        "different handover invocation",
    )
    ensure(
        active == [name for name in STOCK if name in active] and active[:2] == [KLIPPER, MOONRAKER],
        "invalid stock service record",
    )
    box = ledger["box"]
    ensure(valid_device(box), "invalid Box in ledger")
    # A timed-out stop client does not cancel a pending job in PID 1.
    settle_until = time.monotonic() + 25
    while True:
        try:
            current = snapshot(active)
            break
        except (ValueError, subprocess.TimeoutExpired):
            if time.monotonic() >= settle_until:
                raise
            time.sleep(0.5)
    ensure(set(current) <= set(active), "unexpected service activation")
    if KLIPPER not in current:
        check_ports(box, False)
    interlock(token, False)
    for name in active:
        if name == MOONRAKER and "profile" in ledger:
            # Before releasing the stock interfaces, verify safety independently
            # via the restarted stock Klippy, even if the candidate died.
            until = time.monotonic() + 120
            while True:
                try:
                    check_ports(box, True)
                    last_idle(box)
                    break
                except (ValueError, OSError, KeyError, subprocess.SubprocessError):
                    if time.monotonic() >= until:
                        raise
                    time.sleep(1)
        if name not in current:
            if name == SCREEN and "profile" in ledger:
                check_ports(box, True, None, True)
            change("start", name)
    ensure(snapshot() == active, "stock service mismatch")
    restored(box)
    ensure(snapshot() == active, "stock services changed during recovery")
    if ledger.get("unit") == resident.UNIT:
        resident.finish(sys.modules[__name__], token)
    elif (STATE / "verified").exists():
        verified = read("verified")
        (STATE / "verified").unlink()
        if verified == ledger and os.environ.get("SERVICE_RESULT") == "success":
            save("restored", dict(ledger, boot=resident.boot_id()))
    (STATE / "ledger").unlink()


def session_state(unit=UNIT):
    service = properties(unit)
    state = service["ActiveState"]
    if state == "active":
        ensure(
            service["SubState"] == "running" and service["InvocationID"] == read("ledger")["token"],
            "unconfirmed candidate",
        )
        pid = int(service["MainPID"])
        ensure(pid > 1 and not snapshot(), "unexpected candidate ownership")
        check_ports(read("ledger")["box"], False, pid)
        latest = properties(unit)
        ensure(
            all(
                service[key] == latest[key]
                for key in ("SubState", "ActiveState", "InvocationID", "MainPID")
            ),
            "candidate changed",
        )
        return "diagnostics"
    ensure(state in ("failed", "inactive"), "handover transitioning")
    if (STATE / "ledger").exists():
        return "recovery-required"
    ensure(snapshot()[:2] == [KLIPPER, MOONRAKER], "stock unavailable")
    check_ports(health(), True)
    ensure(properties(unit)["ActiveState"] in ("failed", "inactive"), "candidate transitioning")
    return "stock"


def settle_stock(ledger):
    # ExecStopPost can see Ready before stock startup G-code runs. Observe
    # the restarted clients under control.lock, outside the recovery alarm.
    deadline = time.monotonic() + 60
    consecutive = 0
    while time.monotonic() < deadline:
        ensure(snapshot() == ledger["active"], "stock services changed after recovery")
        try:
            ensure(health() == ledger["box"], "Box changed after recovery")
        except StockBusy:
            consecutive = 0
        else:
            consecutive += 1
        check_ports(ledger["box"], True)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            if consecutive == 3:
                return
            time.sleep(min(3 if consecutive else 1, remaining))
    raise ValueError("stock did not settle after recovery")


def operate(action, sha, unit=UNIT, request=None):
    if action == "handover":
        ensure(session_state(unit) == "stock", "handover already active or recovery outstanding")
        ensure(re.fullmatch("[a-f0-9]{64}", sha), "trusted ZIP digest required")
        for name in ("verified", "restored"):
            if (STATE / name).exists():
                (STATE / name).unlink()
        save("request", dict(request or {}, sha256=sha, unit=unit))
        try:
            result = systemctl("start", unit, timeout=275)
            ensure(
                result.returncode == 0 and session_state(unit) == "diagnostics",
                "handover unconfirmed",
            )
            if unit == UNIT:
                save("verified", read("ledger"))
            else:
                r = resident.record(sys.modules[__name__])
                ensure(
                    r and r["phase"] == "running" and r["token"] == read("ledger")["token"],
                    "unconfirmed permanent state",
                )
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            # A READY signal alone cannot prove exclusive controller ownership.
            if (STATE / "ledger").exists():
                service = properties(unit)
                if (
                    service["ActiveState"] == "active"
                    and service["InvocationID"] == read("ledger")["token"]
                ):
                    systemctl("stop", unit, timeout=190)
            raise
        finally:
            if (STATE / "request").exists():
                (STATE / "request").unlink()
        return "diagnostics"
    if action == "restore":
        service = properties(unit)
        ensure(
            service["ActiveState"] in ("active", "inactive", "failed"),
            "wait for service transition",
        )
        ledger = read("ledger") if (STATE / "ledger").exists() else None
        if service["ActiveState"] == "active":
            ensure(ledger and service["InvocationID"] == ledger["token"], "foreign invocation")
            systemctl("stop", unit, timeout=190)
        elif ledger is not None:
            ensure(
                properties(unit)["ActiveState"] in ("inactive", "failed"), "candidate still active"
            )
            recover_with_deadline(ledger["token"])
        try:
            if ledger is not None:
                ensure(not (STATE / "ledger").exists(), "stock recovery unconfirmed")
                settle_stock(ledger)
            ensure(session_state(unit) == "stock", "stock recovery unconfirmed")
        except Exception:
            # Never promote a timed trial whose final stock checks failed.
            if ledger is not None and unit == UNIT and (STATE / "restored").exists():
                (STATE / "restored").unlink()
            raise
        return "stock"
    ensure(action == "handover-status", "unknown operation")
    return session_state(unit)


def main(args):
    import fcntl

    ensure(os.geteuid() == 0, "requires administrator provisioning")
    os.umask(0o077)
    STATE.mkdir(exist_ok=True)
    trusted(STATE)
    STATE.chmod(0o711)
    this = sys.modules[__name__]
    if args == ["quiesce"]:
        resident.quiesce(this)
        return
    if args == ["confirm"]:
        resident.confirm(this)
        return
    if args in (["prepare"], ["prepare-resident"]):
        unit = UNIT if args == ["prepare"] else resident.UNIT
        service = properties(unit)
        ensure(
            service["ActiveState"] == "activating" and service["InvocationID"] == invocation(),
            "unauthorized preparation",
        )
        prepare(unit)
        return
    if args == ["recover"]:
        token = invocation()
        if not resident.ending(this, token):
            recover_with_deadline(token)
        return
    ensure(
        args
        and (
            len(args) in (2, 3)
            if args[0] == "permanent"
            else len(args) == {"promote-print": 3, "promote": 2, "handover": 2}.get(args[0], 1)
        ),
        "unexpected arguments",
    )
    with (STATE / "control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sha = args[1] if len(args) >= 2 else ""
        profile = args[2] if len(args) == 3 else ""
        state = resident.dispatch(this, args[0], sha, profile)
        if args == ["boot"]:
            return
        print(
            json.dumps(
                {
                    "state": state,
                    "active": state in ("diagnostics", "resident", "print-service"),
                    **({"profile_sha256": profile} if profile else {}),
                    "sha256": sha,
                    "version": VERSION,
                }
            )
        )


if __name__ == "__main__":
    main(sys.argv[1:])
