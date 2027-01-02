"""Durable activation and one-shot resume for administrator-provisioned hosts."""

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

UNIT = "plus4-resident.service"
BOOT = "plus4-boot.service"
DISK = Path("/var/lib/plus4-handover")
PROOF = Path("/run/plus4-premount")
RECORD = "intent.json"


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def witness(c):
    # The initramfs inspects the journal before mount or replay.
    if not PROOF.exists():
        return False
    c.trusted(PROOF)
    device = DISK.stat().st_dev
    return PROOF.read_text().strip() == f"{boot_id()} {os.major(device):x}:{os.minor(device):x}"


@contextmanager
def locked(c):
    import fcntl

    with (c.STATE / "intent.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def record(c):
    path = DISK / RECORD
    if not path.is_symlink() and not path.exists():
        return None
    c.trusted(DISK)
    c.trusted(path)
    r = json.loads(path.read_bytes())
    c.ensure(
        isinstance(r, dict)
        and set(r) - {"profile"} == {"phase", "token", "boot", "sha256", "box", "active", "unit"}
        and ("profile" not in r or re.fullmatch("[a-f0-9]{64}", r["profile"]))
        and r["unit"] == UNIT
        and r["phase"] in ("starting", "running", "clean", "recovering")
        and re.fullmatch("[a-f0-9]{32}", r["token"])
        and re.fullmatch("[a-f0-9]{64}", r["sha256"])
        and re.fullmatch("[a-f0-9-]{36}", r["boot"])
        and c.valid_device(r["box"])
        and r["active"] == [n for n in c.STOCK if n in r["active"]]
        and r["active"][:2] == list(c.STOCK[:2]),
        "invalid durable recovery record",
    )
    return r


def write(c, r, phase):
    c.save(RECORD, dict(r, phase=phase), DISK)


def prerequisites(c, active):
    c.trusted(DISK)
    c.ensure(witness(c), "missing clean pre-mount evidence")
    for unit in (UNIT, BOOT):
        for folder in (c.BASE, c.INSTALLED):
            c.trusted(folder / unit)
        c.ensure(
            (c.BASE / unit).read_bytes() == (c.INSTALLED / unit).read_bytes(),
            "modified permanent service",
        )
        c.properties(unit)
    for name in (BOOT, *active):
        result = c.systemctl("is-enabled", name)
        c.ensure(
            result.returncode == 0 and result.stdout.strip() == b"enabled",
            "boot recovery or stock service disabled",
        )


def begin(c, ledger, request):
    prerequisites(c, ledger["active"])
    c.ensure(
        request["active"] == ledger["active"]
        and request["box"] == ledger["box"]
        and request["boot"] == boot_id(),
        "changed handover baseline",
    )
    with locked(c):
        c.ensure(record(c) is None, "recovery in progress")
        write(c, dict(ledger, boot=boot_id()), "starting")


def confirm(c):
    # ExecStartPost runs after READY=1 and before systemd declares success.
    with locked(c):
        r = record(c)
        service = c.properties(UNIT)
        pid = int(service["MainPID"])
        c.ensure(
            r
            and r["phase"] == "starting"
            and r["boot"] == boot_id()
            and r["token"] == c.invocation() == service["InvocationID"]
            and service["ActiveState"] == "activating"
            and pid > 1
            and not c.snapshot(),
            "unexpected permanent activation",
        )
        panel = "profile" in r and c.printing.check_manifest(c, r, r["profile"])
        if panel:
            c.check_ports(r["box"], False, pid, True)
        else:
            c.check_ports(r["box"], False, pid)
        if "profile" in r:
            c.printing.query(c, r, False)
        write(c, r, "running")


def quiesce(c):
    # ExecStop can run after the main process is gone. Only a live, idle
    # candidate can qualify a later clean boot, never a stale file.
    with locked(c):
        r = record(c)
        if r and "profile" in r and r["phase"] == "running":
            c.ensure(r["token"] == c.invocation(), "unrelated print service")
            c.printing.query(c, r, True)
            c.save("quiesced", r["token"])


def ending(c, token):
    # The lock protects the shutdown decision against explicit revocation.
    with locked(c):
        r = record(c)
        if not r:
            return False
        c.ensure(r["token"] == token, "unrelated recovery")
        if c.systemctl("is-system-running").stdout.strip() == b"stopping":
            clean = (
                r["phase"] == "running"
                and r["boot"] == boot_id()
                and os.environ.get("SERVICE_RESULT") == "success"
                and (
                    "profile" not in r
                    or ((c.STATE / "quiesced").exists() and c.read("quiesced") == token)
                )
            )
            write(c, r, "clean" if clean else "recovering")
            return True
        write(c, r, "recovering")
        return False


def finish(c, token):
    with locked(c):
        r = record(c)
        if r:
            c.ensure(r["token"] == token and r["phase"] == "recovering", "unexpected completion")
            (DISK / RECORD).unlink()
            c.sync_dir(DISK)


def start(c, sha, baseline):
    c.ensure(
        re.fullmatch("[a-f0-9]{64}", sha)
        and baseline["sha256"] == sha
        and baseline["box"] == c.health()
        and baseline["active"] == c.snapshot(),
        "missing matching restored trial",
    )
    prerequisites(c, baseline["active"])
    request = {
        "sha256": sha,
        "active": baseline["active"],
        "box": baseline["box"],
        "boot": boot_id(),
    }
    if "profile" in baseline:
        c.printing.check_manifest(c, baseline, baseline["profile"])
        request["profile"] = baseline["profile"]
    c.operate("handover", sha, UNIT, request)
    return "print-service" if "profile" in baseline else "resident"


def recover_previous(c, r):
    c.ensure(
        c.properties(UNIT)["ActiveState"] in ("failed", "inactive")
        and c.properties(c.UNIT)["ActiveState"] in ("failed", "inactive"),
        "live service prevents boot recovery",
    )
    if (c.STATE / "ledger").exists():
        c.ensure(c.read("ledger")["token"] == r["token"], "different live trial")
    else:
        c.save("ledger", r)
    c.recover_with_deadline(r["token"])


def dispatch(c, action, sha, profile=""):
    if action == "permanent":
        c.ensure(record(c) is None and c.session_state() == "stock", "not in stock state")
        c.ensure(not profile or re.fullmatch("[a-f0-9]{64}", profile), "invalid profile")
        c.check_platform()
        c.verify_release(sha)
        prerequisites(c, c.snapshot())
        if profile:
            c.printing.check_manifest(c, {"sha256": sha, "box": c.health()}, profile)
        # Hold control.lock across both services. Only the recovery handler can
        # mint the same-boot proof consumed below, after verifying stock health.
        c.operate("handover", sha)
        c.operate("restore", "")
        action = "promote-print" if profile else "promote"
    c.ensure(
        (action == "promote-print" and re.fullmatch("[a-f0-9]{64}", profile))
        or (action != "promote-print" and not profile),
        "invalid profile request",
    )
    if action in ("promote", "promote-print"):
        c.ensure(record(c) is None and c.session_state() == "stock", "not in stock state")
        proof = c.read("restored")
        c.ensure(proof["boot"] == boot_id(), "stale trial")
        if profile:
            proof["profile"] = profile
        (c.STATE / "restored").unlink()
        return start(c, sha, proof)
    with locked(c):
        r = record(c)
        if r and action in ("restore", "boot"):
            if action == "boot":
                c.ensure(r["boot"] != boot_id(), "already handled this boot")
            elif "profile" in r and c.properties(UNIT)["ActiveState"] == "active":
                c.printing.query(c, r, True)
            # Consume permission even if preflight or the next boot is interrupted.
            write(c, r, "recovering")
    if action == "boot":
        if not r:
            return
        recover_previous(c, r)
        if r["phase"] == "clean" and witness(c):
            start(c, r["sha256"], r)
        return
    if not r:
        return c.operate(action, sha)
    if action == "restore":
        if c.properties(UNIT)["ActiveState"] == "active":
            c.operate("restore", "", UNIT)
        else:
            recover_previous(c, r)
        c.ensure(record(c) is None and c.session_state() == "stock", "stock recovery pending")
        return "stock"
    c.ensure(action == "handover-status", "permanent handover outstanding")
    if r["phase"] == "running" and r["boot"] == boot_id():
        c.ensure(c.session_state(UNIT) == "diagnostics" and record(c) == r, "resident changed")
        return "print-service" if "profile" in r else "resident"
    return "recovery-required"
