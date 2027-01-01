"""Guest-only systemd test. Uses synthetic stock services in an isolated VM."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

BASE = Path("/usr/local/lib/plus4-handover")
sys.path.insert(0, str(BASE))
import control as ctl

CASE = Path("/run/case")
ZIP_SHA = "a" * 64
PROFILE = "b" * 64


def candidate():
    assert os.geteuid() != 0
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM):
            raise AssertionError("candidate network access")
    except OSError:
        pass
    mode = CASE.read_text() if CASE.exists() else "resident"
    if mode == "startup-timeout":
        time.sleep(45)
    if mode == "startup-failure":
        raise SystemExit(1)
    listener = None
    if (ctl.STATE / "device").exists() and "profile" in ctl.read("device"):
        args = Path("/proc/cmdline").read_text().split()
        if "printmode=1" in args:
            import reload_store
            import run_log

            log = run_log.RunLog("c" * 32, PROFILE)
            if "scenario=activate" in args:
                assert not log.recent
                log.start("tmpabcde123.gcode")
                log.finish(
                    {
                        "filename": "tmpabcde123.gcode",
                        "total_duration": 17,
                        "print_duration": 12,
                        "filament_used": 42,
                    },
                    "completed",
                )
            log.close()
            assert log.storage == "ready" and len(log.recent) == 1
            assert log.recent[0].outcome == "completed" and log.recent[0].filament == 42
            preference = reload_store.Preference(reload_store.DIRECTORY, PROFILE)
            if "scenario=activate" in args:
                assert preference.read() is None
                preference.write(False)
            assert preference.read() is False
            assert not os.access("/var/lib/plus4-handover", os.W_OK)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(ctl.printing.SOCKET)
        listener.listen()
        listener.settimeout(0.2)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(os.environ["NOTIFY_SOCKET"])
        sock.send(b"READY=1")
        while True:
            if listener:
                try:
                    client, _ = listener.accept()
                except TimeoutError:
                    pass
                else:
                    with client:
                        request = json.loads(client.recv(4096).rstrip(b"\x03"))
                        assert request["method"] == "plus4/ownership"
                        idle = not CASE.exists() or CASE.read_text() != "busy"
                        result = {
                            "profile": PROFILE,
                            "idle": idle,
                            "sealed": idle and request["params"]["action"] == "seal",
                        }
                        client.sendall(json.dumps({"id": 1, "result": result}).encode() + b"\x03")
            else:
                time.sleep(0.25)
            if mode != "watchdog":
                sock.send(b"WATCHDOG=1")


def shim():
    # Exercise the coordinator unchanged except for hardware and archive checks.
    def platform():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM):
            pass

    ctl.check_platform = platform
    ctl.verify_release = lambda digest: ctl.ensure(digest == ZIP_SHA, "digest")
    ctl.check_ports = lambda *args: None
    ctl.last_idle = lambda box: ctl.ensure(
        not CASE.exists() or CASE.read_text() != "partial-stop", "late print"
    )

    def health():
        assert ctl.snapshot()[:2] == [ctl.KLIPPER, ctl.MOONRAKER]
        return "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SYNTHETIC-if00"

    ctl.printing.check_manifest = lambda c, r, sha: c.ensure(sha == PROFILE, "profile")
    ctl.health = health
    ctl.main(sys.argv[1:])


def suite():
    for name in ctl.STOCK[:-1]:
        ctl.change("start", name)
    baseline = ctl.snapshot()
    assert baseline == list(ctl.STOCK[:-1])

    def call(*args):
        return json.loads(subprocess.check_output(["/usr/bin/python3", "-IB", __file__, *args]))[
            "state"
        ]

    def inactive():
        return ctl.properties(ctl.UNIT)["ActiveState"] in ("inactive", "failed")

    def wait(predicate):
        # Client loss can occur in prepare. Allow startup, the whole runtime
        # and stock health verification to complete under CPU emulation.
        until = time.monotonic() + 55
        while not predicate():
            if time.monotonic() > until:
                raise RuntimeError("service transition timed out")
            time.sleep(0.2)

    for case in (
        "manual",
        "retry",
        "partial-stop",
        "startup-failure",
        "startup-timeout",
        "watchdog",
        "expired",
        "disconnect",
    ):
        print("Testing", case, flush=True)
        CASE.write_text(case)
        CASE.chmod(0o644)
        if case == "disconnect":
            client = subprocess.Popen(["/usr/bin/python3", "-IB", __file__, "handover", ZIP_SHA])
            wait(lambda: (ctl.STATE / "ledger").exists())
            client.kill()
            client.wait()
        elif case in ("startup-failure", "partial-stop", "startup-timeout"):
            try:
                call("handover", ZIP_SHA)
            except subprocess.CalledProcessError:
                pass
            else:
                raise AssertionError("unsafe acceptance")
        else:
            assert call("handover", ZIP_SHA) == "diagnostics"
            assert ctl.snapshot() == []
            if case == "retry":
                Path("/run/fail-screen").touch()
                ctl.systemctl("stop", ctl.UNIT, timeout=25)
                assert call("handover-status") == "recovery-required"
                (Path("/run/fail-screen")).unlink()
                assert call("restore") == "stock"
            if case == "manual":
                ctl.systemctl("start", ctl.KLIPPER)
                assert ctl.snapshot() == []
                assert call("restore") == "stock"
                assert call("restore") == "stock"
        wait(inactive)
        assert ctl.snapshot() == baseline
        assert not (ctl.STATE / "ledger").exists()
        assert call("handover-status") == "stock"
        expected = {
            "watchdog": "watchdog",
            "expired": "timeout",
            "disconnect": "timeout",
            "startup-timeout": "timeout",
        }.get(case)
        if expected:
            result = ctl.systemctl("show", "--property=Result", "--value", ctl.UNIT)
            assert result.stdout.decode().strip() == expected, result.stdout
        print("Restored", case, flush=True)
    print("HANDOVER_PASS", flush=True)


if __name__ == "__main__":
    if "plus4_test_guest=1" not in Path("/proc/cmdline").read_text().split():
        raise SystemExit("Requires the isolated Plus4 test guest")
    if sys.argv[1] == "candidate":
        candidate()
    elif sys.argv[1] == "suite":
        try:
            suite()
        except Exception:
            import traceback

            traceback.print_exc()
            time.sleep(0.25)
            raise
        finally:
            subprocess.run(["journalctl", "-u", ctl.UNIT, "-n", "20", "--no-pager"], check=False)
            subprocess.run(["systemctl", "--force", "poweroff"], check=False)
    else:
        shim()
