"""Runs only in the networkless systemd guest built by power.Dockerfile."""

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/usr/local/lib/plus4-handover")
import bench
import control as c
import resident


def check():
    stage = Path("/proc/cmdline").read_text().split("scenario=")[1].split()[0]
    printing = "printmode=1" in Path("/proc/cmdline").read_text().split()
    state = "print-service" if printing else "resident"
    bench.CASE.write_text("resident")
    bench.CASE.chmod(0o644)

    def call(*args):
        data = subprocess.check_output(["/usr/bin/python3", "-IB", bench.__file__, *args])
        return json.loads(data)["state"]

    assert (
        c.systemctl("show", "--property=Result", "--value", resident.BOOT).stdout.strip()
        == b"success"
    )
    if stage == "activate":
        assert call("handover", bench.ZIP_SHA) == "diagnostics"
        assert call("restore") == "stock"
        if printing:
            assert call("promote-print", bench.ZIP_SHA, bench.PROFILE) == state
        else:
            assert call("promote", bench.ZIP_SHA) == state
    if stage == "revoke":
        assert call("handover-status") == state
        assert call("restore") == "stock"
        assert call("restore") == "stock"
        assert resident.record(c) is None
        assert c.snapshot() == list(c.STOCK[:-1])
    elif stage == "dirty":
        assert not resident.PROOF.exists()
        assert call("handover-status") == "stock"
        assert c.snapshot() == list(c.STOCK[:-1])
        assert resident.record(c) is None
    else:
        assert call("handover-status") == state
        assert not c.snapshot()
        assert resident.record(c)["phase"] == "running"
    if printing:
        # Both service state and the administrator ledger use the same
        # persistent guest disk, with separate ownership and permissions.
        from reload_store import DIRECTORY

        assert (DIRECTORY / (bench.PROFILE + ".reload")).read_bytes() == b"0\n"
        print("RELOAD_PERSISTED", stage, flush=True)
        runs = DIRECTORY / (bench.PROFILE + ".runs")
        assert runs.stat().st_mode & 0o777 == 0o600
        (record,) = json.loads(runs.read_bytes())
        assert record[2] == "completed" and record[4:] == [17, 12, 42]
        print("HISTORY_PERSISTED", stage, flush=True)
    if printing and stage == "resume":
        bench.CASE.write_text("busy")
        try:
            call("restore")
        except subprocess.CalledProcessError:
            assert call("handover-status") == state
            assert resident.record(c)["phase"] == "running"
            print("BUSY_RESTORE_REFUSED", flush=True)
        else:
            raise AssertionError("busy print was interrupted")
    if stage != "late":
        print("POWER_PASS", stage, flush=True)
    if stage == "resume":
        # The outer test terminates the emulator without a guest shutdown.
        time.sleep(90)
    subprocess.run(["systemctl", "--no-block", "poweroff"], check=True)


if __name__ == "__main__":
    if "plus4_test_guest=1" not in Path("/proc/cmdline").read_text().split():
        raise SystemExit("Requires the isolated Plus4 test guest")
    try:
        if sys.argv[1:] == ["unmount"]:
            if "scenario=late" in Path("/proc/cmdline").read_text().split():
                assert resident.record(c)["phase"] == "clean"
                print("POWER_PASS late", flush=True)
                time.sleep(70)
            subprocess.run(["/bin/umount", str(resident.DISK.parent)], check=True)
        else:
            check()
    except (AssertionError, OSError, ValueError, KeyError, subprocess.SubprocessError):
        import traceback

        traceback.print_exc()
        subprocess.run(["journalctl", "-n", "45", "--no-pager"], check=False)
        subprocess.run(["systemctl", "--force", "poweroff"], check=False)
