"""Service state transitions without accessing devices, systemd or the network."""

import json
from types import SimpleNamespace

import pytest

from unofficial.handover import control as ctl
from unofficial.tests.test_remote import snapshot as stock_snapshot

DIGEST = "a" * 64
TOKEN = "b" * 32


@pytest.fixture
def bench(tmp_path, monkeypatch):
    real_health = ctl.health
    monkeypatch.setattr(ctl, "STATE", tmp_path)
    monkeypatch.setenv("INVOCATION_ID", TOKEN)
    units = {name: True for name in ctl.STOCK}
    units[ctl.LINK] = False
    original = units.copy()
    events = []

    def change(action, name):
        events.append((action, name))
        units[name] = action == "start"

    def health():
        assert units[ctl.KLIPPER] and units[ctl.MOONRAKER]
        return "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00"

    monkeypatch.setattr(ctl, "snapshot", lambda *a: [n for n in ctl.STOCK if units[n]])
    monkeypatch.setattr(ctl, "change", change)
    monkeypatch.setattr(ctl, "health", health)
    monkeypatch.setattr(ctl, "verify_release", lambda sha: None)
    monkeypatch.setattr(ctl, "check_ports", lambda *a: None)
    monkeypatch.setattr(ctl, "last_idle", lambda *a: None)
    monkeypatch.setattr(ctl, "candidate_config", lambda *a: None)
    monkeypatch.setattr(ctl, "check_platform", lambda: None)
    monkeypatch.setattr(ctl, "interlock", lambda *args: None)
    ctl.save("request", {"sha256": DIGEST})
    return SimpleNamespace(
        units=units,
        events=events,
        original=original,
        change=change,
        home=tmp_path,
        real_health=real_health,
    )


def link_status(monkeypatch, code=0, **changes):
    fields = {
        "LoadState": "masked",
        "ActiveState": "inactive",
        "SubState": "dead",
        "MainPID": "0",
        "FragmentPath": "/dev/null",
        **changes,
    }

    def show(action, option, name):
        assert action == "show" and option.startswith("--property=")
        return SimpleNamespace(
            returncode=code, stdout="".join(f"{k}={v}\n" for k, v in fields.items()).encode()
        )

    monkeypatch.setattr(ctl, "systemctl", show)


def test_masked_link_excluded_from_transitions_and_guards(monkeypatch):
    link_status(monkeypatch)
    # No FragmentPath means the interlock must skip this unit.
    assert ctl.properties(ctl.LINK) == {"ActiveState": "inactive"}
    for unit in (
        ctl.KLIPPER,
        ctl.MOONRAKER,
        ctl.SCREEN,
        ctl.UNIT,
        ctl.resident.UNIT,
        ctl.resident.BOOT,
    ):
        with pytest.raises(ValueError):
            ctl.properties(unit)


@pytest.mark.parametrize(
    "changes",
    [
        {"code": 1},
        {"ActiveState": "active"},
        {"ActiveState": "failed"},
        {"ActiveState": "deactivating"},
        {"ActiveState": ""},
        {"SubState": "running"},
        {"MainPID": "21"},
        {"MainPID": ""},
    ],
)
def test_masked_link_requires_confirmed_inactivity(monkeypatch, changes):
    link_status(monkeypatch, **changes)
    with pytest.raises(ValueError):
        ctl.properties(ctl.LINK)


def test_loaded_link_remains_managed(monkeypatch):
    link_status(
        monkeypatch,
        LoadState="loaded",
        ActiveState="active",
        SubState="running",
        MainPID="100",
        FragmentPath="/etc/systemd/system/" + ctl.LINK,
    )
    fields = ctl.properties(ctl.LINK)
    assert fields["ActiveState"] == "active" and "FragmentPath" in fields


@pytest.mark.parametrize("ready_at", [0, 71, 119, 120, None])
def test_stock_restart_deadline(monkeypatch, ready_at):
    now = [0]
    checked = []

    def health():
        if ready_at is None or now[0] < ready_at:
            raise ValueError("stock still reconnecting")
        return "box"

    monkeypatch.setattr(
        ctl,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay)
        ),
    )
    monkeypatch.setattr(ctl, "health", health)
    monkeypatch.setattr(ctl, "check_ports", lambda *args: checked.append(args))
    if ready_at is None or ready_at >= 120:
        with pytest.raises(ValueError, match="stock health unconfirmed"):
            ctl.restored("box")
        assert now[0] == 120 and not checked
    else:
        ctl.restored("box")
        assert now[0] == ready_at and checked == [("box", True)]


def test_order_and_exact_restore(bench):
    ctl.prepare()
    assert not any(bench.units.values())
    assert bench.events == [("stop", ctl.SCREEN), ("stop", ctl.MOONRAKER), ("stop", ctl.KLIPPER)]
    ctl.recover(TOKEN)
    assert bench.units == bench.original
    assert bench.events[-3:] == [
        ("start", ctl.KLIPPER),
        ("start", ctl.MOONRAKER),
        ("start", ctl.SCREEN),
    ]
    ctl.recover(TOKEN)
    assert len(bench.events) == 6
    assert not (bench.home / "ledger").exists()


@pytest.mark.parametrize("fail_after", range(1, 4))
def test_partial_stop(bench, monkeypatch, fail_after):
    def interrupt(action, name):
        assert (bench.home / "ledger").is_file()
        bench.change(action, name)
        if len(bench.events) == fail_after:
            raise OSError("lost manager call")

    monkeypatch.setattr(ctl, "change", interrupt)
    with pytest.raises(OSError):
        ctl.prepare()
    ctl.recover(TOKEN)
    assert bench.units == bench.original


@pytest.mark.parametrize("failure", ["health", "verify_release", "check_platform", "check_ports"])
def test_failed_preflight_preserves_services(bench, monkeypatch, failure):
    def fail(*args):
        raise ValueError("guard")

    monkeypatch.setattr(ctl, failure, fail)
    with pytest.raises(ValueError, match="guard"):
        ctl.prepare()
    assert not bench.events and not (bench.home / "ledger").exists()


def test_last_moment_activity(bench, monkeypatch):
    def busy(*args):
        raise ValueError("busy")

    monkeypatch.setattr(ctl, "last_idle", busy)
    with pytest.raises(ValueError, match="busy"):
        ctl.prepare()
    assert bench.units[ctl.KLIPPER]
    ctl.recover(TOKEN)
    assert bench.units == bench.original


@pytest.mark.parametrize("failed", [0, 1, 2])
def test_failed_recovery_requires_retry(bench, monkeypatch, failed):
    ctl.prepare()

    def fail(action, name):
        if name == (ctl.KLIPPER, ctl.MOONRAKER, ctl.SCREEN)[failed]:
            raise OSError("start failed")
        bench.change(action, name)

    monkeypatch.setattr(ctl, "change", fail)
    with pytest.raises(OSError):
        ctl.recover(TOKEN)
    assert (bench.home / "ledger").exists()
    monkeypatch.setattr(ctl, "change", bench.change)
    ctl.recover(TOKEN)
    assert bench.units == bench.original


def test_stale_invocation_or_modified_record(bench):
    ctl.prepare()
    with pytest.raises(ValueError):
        ctl.recover("c" * 32)
    record = json.loads((bench.home / "ledger").read_bytes())
    record["active"].append("foreign.service")
    ctl.save("ledger", record)
    with pytest.raises(ValueError):
        ctl.recover(TOKEN)
    assert not any(bench.units.values())


def test_unknown_device_owner_retains_recovery(bench, monkeypatch):
    ctl.prepare()

    def refuse(*args):
        raise ValueError("busy device")

    monkeypatch.setattr(ctl, "check_ports", refuse)
    with pytest.raises(ValueError, match="busy device"):
        ctl.recover(TOKEN)
    assert not any(bench.units.values())
    assert (bench.home / "ledger").exists()


@pytest.mark.parametrize("temperature", [None, True, 0, 45, 60, float("nan")])
def test_refuse_heat_or_invalid_sensor(temperature, monkeypatch):
    monkeypatch.setattr(ctl.agent, "validate", lambda data: None)
    with pytest.raises(ValueError, match="temperature"):
        ctl.cool(
            {
                "heaters": {"available_heaters": ["extruder"]},
                "extruder": {"temperature": temperature},
            }
        )


def test_guard_interruption_retains_ledger(bench, monkeypatch):
    def fail(*args):
        raise OSError("reload failure")

    monkeypatch.setattr(ctl, "interlock", fail)
    with pytest.raises(OSError):
        ctl.prepare()
    assert bench.units == bench.original
    with pytest.raises(OSError):
        ctl.recover(TOKEN)
    assert (bench.home / "ledger").is_file()


@pytest.mark.parametrize("uart_only", [False, True])
def test_readiness_requires_live_controllers_and_watchdog(monkeypatch, uart_only):
    from unofficial.handover import candidate

    callbacks = {}
    signals = []
    timers = []
    controllers = {}
    for name, (v, chip, hz, _) in ctl.agent.BOARDS.items():
        controllers[name] = {
            "mcu_version": v,
            "mcu_constants": {"MCU": chip, "CLOCK_FREQ": hz, "PWM_MAX": 255},
        }
    monkeypatch.setattr(candidate, "notify", signals.append)
    reactor = SimpleNamespace(
        NOW=0, NEVER=1e12, monotonic=lambda: 1, register_timer=lambda fn, t: timers.append(fn)
    )
    args = {"debuginput": "/proc/self/fd/3"}
    printer = SimpleNamespace(
        get_start_args=lambda: args,
        register_event_handler=callbacks.__setitem__,
        get_state_message=lambda: ("ready", "ready"),
        get_reactor=lambda: reactor,
        request_exit=signals.append,
        lookup_object=lambda name: SimpleNamespace(get_status=lambda t: controllers[name]),
    )
    printer.lookup_objects = lambda kind: list(controllers.items())
    config = SimpleNamespace(
        get_printer=lambda: printer, error=ValueError, get={"uart_only": str(uart_only)}.get
    )
    candidate.load_config(config)
    if uart_only:
        with pytest.raises(ValueError, match="UART"):
            callbacks["klippy:ready"]()
        assert not timers
        del controllers["mcu mcu_box1"]
    assert not signals
    callbacks["klippy:ready"]()
    assert not signals
    assert timers[0](4) == 7 and signals == [b"READY=1", b"WATCHDOG=1"]
    printer.get_state_message = lambda: ("error", "shutdown")
    assert timers[0](7) == reactor.NEVER and signals[-1] == "error_exit"
    controllers["mcu"]["mcu_version"] = "other"
    with pytest.raises(ValueError, match="mismatch"):
        callbacks["klippy:ready"]()
    args["debugoutput"] = "packets"
    with pytest.raises(ValueError, match="transports"):
        candidate.load_config(config)


def test_failed_health_preserves_retry_record(bench, monkeypatch):
    ctl.prepare()

    def unhealthy(*args):
        raise ValueError("unconfirmed")

    monkeypatch.setattr(ctl, "restored", unhealthy)
    with pytest.raises(ValueError, match="unconfirmed"):
        ctl.recover(TOKEN)
    assert (bench.home / "ledger").is_file()
    assert bench.units == bench.original


def test_slow_stop_and_late_service_loss(bench, monkeypatch):
    ctl.prepare()
    get = ctl.snapshot
    busy = [True]

    def snapshot(*args):
        if busy:
            busy.pop()
            raise ValueError("stopping")
        return get()

    monkeypatch.setattr(ctl, "snapshot", snapshot)
    monkeypatch.setattr(ctl.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ctl, "restored", lambda box: bench.units.update({ctl.SCREEN: False}))
    with pytest.raises(ValueError, match="during recovery"):
        ctl.recover(TOKEN)
    assert not busy and (bench.home / "ledger").exists()


@pytest.mark.parametrize("fault", ["foreign", "pid", "port", "lost", "stock", "none"])
def test_handover_verifies_exclusive_ownership(bench, monkeypatch, fault):
    service = {
        "ActiveState": "active",
        "SubState": "running",
        "InvocationID": TOKEN,
        "MainPID": "41",
    }
    if fault == "pid":
        service["MainPID"] = "0"
    events = []

    def systemctl(action, unit, **kwargs):
        assert unit == ctl.UNIT
        events.append(action)
        if action == "start":
            ctl.prepare()
            if fault == "foreign":
                service["InvocationID"] = "c" * 32
            if fault == "stock":
                bench.units[ctl.SCREEN] = True
        return SimpleNamespace(returncode=0)

    def ownership(box, stock, pid=None):
        if pid is not None:
            assert pid == 41 and not stock
            if fault == "port":
                raise ValueError("wrong owner")
            if fault == "lost":
                service["MainPID"] = "42"

    monkeypatch.setattr(ctl, "systemctl", systemctl)
    monkeypatch.setattr(
        ctl, "properties", lambda unit: service.copy() if events else {"ActiveState": "inactive"}
    )
    monkeypatch.setattr(ctl, "check_ports", ownership)
    if fault == "none":
        assert ctl.operate("handover", DIGEST) == "diagnostics"
        assert events == ["start"]
    else:
        with pytest.raises(ValueError):
            ctl.operate("handover", DIGEST)
        assert events == (["start"] if fault == "foreign" else ["start", "stop"])


def test_unit_drift_refused_before_start(tmp_path, monkeypatch):
    provisioned = tmp_path / "tree"
    installed = tmp_path / "units"
    provisioned.mkdir()
    installed.mkdir()
    monkeypatch.setattr(ctl, "BASE", provisioned)
    monkeypatch.setattr(ctl, "INSTALLED", installed)
    monkeypatch.setattr(ctl, "trusted", lambda path: None)
    (provisioned / ctl.UNIT).write_bytes(b"RuntimeMaxSec=120")
    (installed / ctl.UNIT).write_bytes(b"RuntimeMaxSec=infinity")
    with pytest.raises(ValueError, match="unit differs"):
        ctl.verify_release(DIGEST)


def test_controller_fd_scan_rejects_missing_and_shared_ports(monkeypatch):
    import stat

    box = "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00"
    ids = {"/dev/ttyS0": 2, "/dev/ttyS2": 3, box: 4}

    def info(device):
        return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=device)

    class Process:
        def __init__(self, pid, devices):
            self.name, self.devices = str(pid), devices

        def __truediv__(self, name):
            assert name == "fd"
            return self

        def iterdir(self):
            return [SimpleNamespace(stat=lambda n=n: info(n)) for n in self.devices]

    processes = [Process(45, [2, 3, 4])]
    monkeypatch.setattr(ctl, "Path", lambda name: SimpleNamespace(iterdir=lambda: processes))
    monkeypatch.setattr(ctl, "os", SimpleNamespace(stat=lambda path: info(ids[path])))
    monkeypatch.setattr(ctl, "stock_pid", lambda: 45)
    ctl.check_ports(box, True)
    ctl.check_ports(box, False, 45)
    processes.append(Process(78, [3]))
    with pytest.raises(ValueError, match="ownership"):
        ctl.check_ports(box, False, 45)
    processes.pop()
    processes[0].devices.pop()
    monkeypatch.setattr(ctl, "uart_only", lambda: True)
    attached = []
    ctl.os.listdir = lambda path: attached
    ctl.check_ports("none", True)
    ctl.check_ports("none", False, 45)
    attached.append("usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00")
    with pytest.raises(ValueError, match="attached"):
        ctl.check_ports("none", True)
    attached.clear()
    with pytest.raises(ValueError, match="ownership"):
        ctl.check_ports(box, True)
    processes.clear()
    ctl.check_ports(box, False)
    ids["/dev/ttyS1"] = 5
    ctl.check_ports(box, False, None, True)
    processes.append(Process(45, [2, 3, 4, 5]))
    ctl.check_ports(box, False, 45, True)
    with pytest.raises(ValueError, match="panel"):
        ctl.check_ports(box, True, None, True)
    processes[0].devices.pop()
    ctl.check_ports(box, True, None, True)
    processes[0].devices.append(5)
    processes.append(Process(78, [5]))
    with pytest.raises(ValueError, match="ownership"):
        ctl.check_ports(box, False, 45, True)
    with pytest.raises(ValueError, match="ownership"):
        ctl.check_ports(box, False, None, True)


@pytest.fixture
def disk(bench, monkeypatch):
    from contextlib import nullcontext

    r = ctl.resident
    folder = bench.home / "persistent"
    folder.mkdir()
    monkeypatch.setattr(r, "DISK", folder)
    monkeypatch.setattr(r, "locked", lambda c: nullcontext())
    monkeypatch.setattr(ctl, "trusted", lambda path: None)
    monkeypatch.setattr(ctl, "sync_dir", lambda path: None)
    monkeypatch.setattr(r, "boot_id", lambda: "1" * 36)
    monkeypatch.setattr(ctl, "properties", lambda name: {"ActiveState": "inactive"})
    monkeypatch.setattr(ctl, "recover_with_deadline", ctl.recover)
    data = {
        "token": TOKEN,
        "active": ctl.snapshot(),
        "box": ctl.health(),
        "boot": "2" * 36,
        "sha256": DIGEST,
        "unit": r.UNIT,
    }
    return SimpleNamespace(api=r, data=data, path=folder / r.RECORD)


@pytest.fixture
def startup(bench, disk, monkeypatch):
    """Run the coordinator against a stock API that goes busy just after ready."""
    r = disk.api
    clock = SimpleNamespace(
        now=0, restoring=False, starts=[], busy_from=72, busy_until=96, fault=None
    )
    services = {unit: {"ActiveState": "inactive"} for unit in (ctl.UNIT, r.UNIT)}

    def query(port, names):
        status = stock_snapshot()
        for heater in status["heaters"]["available_heaters"]:
            status[heater]["temperature"] = 25
        if clock.restoring:
            if clock.now < 71:
                raise ConnectionRefusedError
            if clock.busy_from <= clock.now < clock.busy_until:
                status["idle_timeout"]["state"] = "Printing"
                if clock.fault:
                    name, field, value = clock.fault
                    status[name][field] = value
        return status

    def systemctl(action, unit, **kwargs):
        if action == "start":
            clock.starts.append(unit)
            services[unit] = {
                "ActiveState": "activating",
                "SubState": "running",
                "InvocationID": TOKEN,
                "MainPID": "42",
            }
            ctl.prepare(unit)
            if unit == r.UNIT:
                r.confirm(ctl)
            services[unit]["ActiveState"] = "active"
        else:
            assert (action, unit) == ("stop", ctl.UNIT)
            clock.restoring = True
            ctl.recover(TOKEN)
            services[unit]["ActiveState"] = "inactive"
            clock.now += 1  # elapsed before systemctl returns to the SSH command
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("SERVICE_RESULT", "success")
    monkeypatch.setattr(
        ctl,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.now,
            sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
        ),
    )
    monkeypatch.setattr(ctl, "health", bench.real_health)
    monkeypatch.setattr(ctl.agent, "query", query)
    monkeypatch.setattr(ctl, "systemctl", systemctl)
    monkeypatch.setattr(ctl, "properties", lambda unit: services[unit].copy())
    monkeypatch.setattr(r, "prerequisites", lambda *a: None)
    monkeypatch.setattr(ctl.printing, "check_manifest", lambda *a: True)
    monkeypatch.setattr(ctl.printing, "query", lambda *a: None)
    return clock


@pytest.mark.parametrize(("profile", "expected"), [("", "resident"), (DIGEST, "print-service")])
def test_permanent_waits_out_stock_startup(startup, profile, expected):
    r = ctl.resident
    assert r.dispatch(ctl, "permanent", DIGEST, profile) == expected
    assert startup.starts == [ctl.UNIT, r.UNIT]
    assert r.record(ctl)["phase"] == "running"
    assert startup.now >= startup.busy_until + 6


def test_restore_restarts_idle_count_after_late_activity(startup, bench):
    startup.busy_from = 77
    assert ctl.operate("handover", DIGEST) == "diagnostics"
    assert ctl.operate("restore", "") == "stock"
    assert startup.now >= startup.busy_until + 6
    assert bench.units == bench.original
    assert ctl.read("restored")["sha256"] == DIGEST


@pytest.mark.parametrize(
    "fault",
    [
        ("print_stats", "state", "printing"),
        ("virtual_sdcard", "is_active", True),
        ("pause_resume", "is_paused", True),
        ("heater_bed", "target", 60),
        ("extruder", "temperature", 70),
    ],
)
def test_permanent_never_waits_through_a_job_or_heat(startup, bench, fault):
    startup.fault = fault
    with pytest.raises(ValueError):
        ctl.resident.dispatch(ctl, "permanent", DIGEST, DIGEST)
    assert startup.now < startup.busy_until
    assert startup.starts == [ctl.UNIT] and bench.units == bench.original
    assert not (bench.home / "restored").exists()


def test_permanent_times_out_without_replaying_trial(startup, bench):
    startup.busy_until = 1000
    with pytest.raises(ValueError, match="did not settle"):
        ctl.resident.dispatch(ctl, "permanent", DIGEST, DIGEST)
    assert startup.now == 72 + 60
    assert startup.starts == [ctl.UNIT] and bench.units == bench.original
    assert not (bench.home / "restored").exists()


@pytest.mark.parametrize(
    ("phase", "clean", "expected"),
    [
        ("starting", True, False),
        ("running", True, False),
        ("recovering", True, False),
        ("clean", False, False),
        ("clean", True, True),
    ],
)
def test_boot_consumes_intent_once(disk, bench, monkeypatch, phase, clean, expected):
    r = disk.api
    r.write(ctl, disk.data, phase)
    monkeypatch.setattr(r, "witness", lambda c: clean)
    calls = []
    monkeypatch.setattr(r, "start", lambda c, sha, baseline: calls.append(sha))
    bench.units[ctl.SCREEN] = False
    r.dispatch(ctl, "boot", "")
    assert bench.units == bench.original and not disk.path.exists()
    r.dispatch(ctl, "boot", "")
    assert calls == ([DIGEST] if expected else [])


def test_recovery_failure_cannot_replay_clean_intent(disk, monkeypatch):
    r = disk.api
    r.write(ctl, disk.data, "clean")
    monkeypatch.setattr(r, "witness", lambda c: True)

    def fail(box):
        raise ValueError("no confirmation")

    with monkeypatch.context() as m:
        m.setattr(ctl, "restored", fail)
        with pytest.raises(ValueError, match="no confirmation"):
            r.dispatch(ctl, "boot", "")
    assert r.record(ctl)["phase"] == "recovering"
    r.dispatch(ctl, "boot", "")
    assert not disk.path.exists()


def test_restore_revokes_before_shutdown_race(disk, monkeypatch):
    r = disk.api
    r.write(ctl, dict(disk.data, boot=r.boot_id()), "running")
    monkeypatch.setattr(ctl, "properties", lambda unit: {"ActiveState": "active"})
    monkeypatch.setattr(ctl, "systemctl", lambda *a: SimpleNamespace(stdout=b"stopping"))
    monkeypatch.setenv("SERVICE_RESULT", "success")

    def stop(*args):
        assert r.record(ctl)["phase"] == "recovering"
        assert r.ending(ctl, TOKEN)
        raise OSError("client lost")

    monkeypatch.setattr(ctl, "operate", stop)
    with pytest.raises(OSError):
        r.dispatch(ctl, "restore", "")
    assert r.record(ctl)["phase"] == "recovering"


@pytest.mark.parametrize("reason", ["boot", "sha", "box", "units", "proof"])
def test_promote_requires_matching_qualified_trial(disk, monkeypatch, reason):
    r = disk.api
    baseline = dict(disk.data, boot=r.boot_id())
    if reason == "boot":
        baseline["boot"] = "3" * 36
    elif reason == "sha":
        baseline["sha256"] = "c" * 64
    elif reason == "box":
        baseline["box"] = "other"
    elif reason == "units":
        baseline["active"] = []
    else:
        monkeypatch.setattr(r, "witness", lambda c: False)
    ctl.save("restored", baseline)
    with pytest.raises(ValueError):
        r.dispatch(ctl, "promote", DIGEST)
    assert not disk.path.exists()


def test_corrupt_intent_blocks_new_activation(disk):
    disk.path.write_bytes(b"{")
    for action in ("boot", "promote", "handover", "restore", "handover-status"):
        with pytest.raises(ValueError):
            disk.api.dispatch(ctl, action, DIGEST)
    assert disk.path.read_bytes() == b"{"


def test_disk_sync_failure_precedes_interruption(bench, disk, monkeypatch):
    r = disk.api

    def fail(path):
        raise OSError("sync")

    monkeypatch.setattr(ctl, "sync_dir", fail)
    monkeypatch.setattr(r, "prerequisites", lambda *args: None)
    ctl.save("request", dict(disk.data, boot=r.boot_id()))
    with pytest.raises(OSError, match="sync"):
        ctl.prepare(r.UNIT)
    assert bench.units == bench.original and not bench.events
    assert r.record(ctl)["phase"] == "starting"


def test_witness_requires_this_boot_and_device(disk, monkeypatch):
    import os

    r = disk.api
    proof = disk.path.parent / "proof"
    monkeypatch.setattr(r, "PROOF", proof)
    dev = r.DISK.stat().st_dev
    suffix = f"{os.major(dev):x}:{os.minor(dev):x}" if hasattr(os, "major") else "1:2"
    if not hasattr(os, "major"):
        monkeypatch.setattr(r, "os", SimpleNamespace(major=lambda d: 1, minor=lambda d: 2))
    assert not r.witness(ctl)
    proof.write_text("other " + suffix)
    assert not r.witness(ctl)
    proof.write_text(r.boot_id() + " invalid")
    assert not r.witness(ctl)
    proof.write_text(r.boot_id() + " " + suffix)
    assert r.witness(ctl)


@pytest.mark.parametrize("result", ["watchdog", "timeout", "exit-code"])
def test_failure_during_shutdown_never_rearms(disk, monkeypatch, result):
    r = disk.api
    r.write(ctl, dict(disk.data, boot=r.boot_id()), "running")
    monkeypatch.setattr(ctl, "systemctl", lambda *a: SimpleNamespace(stdout=b"stopping"))
    monkeypatch.setenv("SERVICE_RESULT", result)
    assert r.ending(ctl, TOKEN)
    assert r.record(ctl)["phase"] == "recovering"


@pytest.mark.parametrize(
    ("phase", "result"), [("starting", "exit-code"), ("running", "watchdog"), ("running", "signal")]
)
def test_resident_failure_restores_without_an_ssh_client(disk, bench, monkeypatch, phase, result):
    r = disk.api
    data = dict(disk.data, boot=r.boot_id())
    r.write(ctl, data, phase)
    ctl.save("ledger", data)
    for name in bench.units:
        bench.units[name] = False
    monkeypatch.setattr(ctl, "systemctl", lambda *a: SimpleNamespace(stdout=b"running"))
    monkeypatch.setenv("SERVICE_RESULT", result)
    assert not r.ending(ctl, TOKEN)
    assert r.record(ctl)["phase"] == "recovering"
    ctl.recover(TOKEN)
    assert bench.units == bench.original and not disk.path.exists()
    assert not (bench.home / "restored").exists()


def test_only_verified_timed_restore_can_qualify_promote(bench, monkeypatch):
    monkeypatch.setattr(ctl.resident, "boot_id", lambda: "1" * 36)
    monkeypatch.setenv("SERVICE_RESULT", "success")
    ctl.prepare()
    ctl.recover(TOKEN)
    assert not (bench.home / "restored").exists()
    ctl.save("request", {"sha256": DIGEST})
    ctl.prepare()
    ctl.save("verified", ctl.read("ledger"))
    ctl.recover(TOKEN)
    assert ctl.read("restored")["sha256"] == DIGEST


def test_disabled_boot_recovery_blocks_promotion(disk, monkeypatch):
    r = disk.api
    monkeypatch.setattr(r, "witness", lambda c: True)
    monkeypatch.setattr(ctl, "BASE", disk.path.parent)
    monkeypatch.setattr(ctl, "INSTALLED", disk.path.parent)
    for unit in (r.UNIT, r.BOOT):
        (disk.path.parent / unit).touch()
    monkeypatch.setattr(
        ctl, "systemctl", lambda *args: SimpleNamespace(returncode=1, stdout=b"disabled")
    )
    with pytest.raises(ValueError, match="disabled"):
        r.prerequisites(ctl, disk.data["active"])


def test_print_recovery_waits_for_direct_klippy_before_clients(disk, bench, monkeypatch):
    r = disk.api
    r.write(ctl, dict(disk.data, profile=DIGEST), "running")
    for name in bench.units:
        bench.units[name] = False
    now = [0]
    monkeypatch.setattr(ctl.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ctl.time, "sleep", lambda duration: now.__setitem__(0, now[0] + duration))

    def connecting(box):
        assert bench.events == [("start", ctl.KLIPPER)]
        if now[0] < 71:
            raise ValueError("still restarting")

    monkeypatch.setattr(ctl, "last_idle", connecting)
    assert r.dispatch(ctl, "restore", "") == "stock"
    assert now[0] == 71 and bench.units == bench.original


def test_interrupted_print_recovers_only_after_independent_check(disk, bench, monkeypatch):
    r = disk.api
    data = dict(disk.data, profile=DIGEST)
    r.write(ctl, data, "running")
    for name in bench.units:
        bench.units[name] = False

    def not_safe(box):
        raise ValueError("hot")

    with monkeypatch.context() as m:
        times = iter([0, 0, 120])
        m.setattr(ctl.time, "monotonic", lambda: next(times))
        m.setattr(ctl, "last_idle", not_safe)
        with pytest.raises(ValueError, match="hot"):
            r.dispatch(ctl, "boot", "")
    assert r.record(ctl)["phase"] == "recovering"
    assert bench.events == [("start", ctl.KLIPPER)]
    assert r.dispatch(ctl, "restore", "") == "stock"
    assert not disk.path.exists()
    assert bench.units == bench.original


def test_print_requires_fresh_shutdown_seal(disk, monkeypatch):
    r = disk.api
    data = dict(disk.data, profile=DIGEST, boot=r.boot_id())
    monkeypatch.setattr(ctl, "systemctl", lambda *a: SimpleNamespace(stdout=b"stopping"))
    monkeypatch.setenv("SERVICE_RESULT", "success")
    for token, expected in (("f" * 32, "recovering"), (TOKEN, "clean")):
        r.write(ctl, data, "running")
        ctl.save("quiesced", token)
        assert r.ending(ctl, TOKEN)
        assert r.record(ctl)["phase"] == expected


def test_active_job_blocks_restore_before_revocation(disk, monkeypatch):
    r = disk.api
    r.write(ctl, dict(disk.data, profile=DIGEST, boot=r.boot_id()), "running")
    monkeypatch.setattr(ctl, "properties", lambda unit: {"ActiveState": "active"})

    def busy(*args):
        raise ValueError("printing")

    monkeypatch.setattr(ctl.printing, "query", busy)
    with pytest.raises(ValueError, match="printing"):
        r.dispatch(ctl, "restore", "")
    assert r.record(ctl)["phase"] == "running"


def test_print_rollback_holds_screen_until_uart_free(bench, monkeypatch):
    ctl.prepare()
    ctl.save("ledger", dict(ctl.read("ledger"), profile=DIGEST))

    def busy(box, stock, pid=None, panel=False):
        if stock and panel:
            raise ValueError("panel still in use")

    monkeypatch.setattr(ctl, "check_ports", busy)
    with pytest.raises(ValueError, match="panel"):
        ctl.recover(TOKEN)
    assert bench.units[ctl.KLIPPER] and bench.units[ctl.MOONRAKER] and not bench.units[ctl.SCREEN]
    assert (bench.home / "ledger").exists()
    monkeypatch.setattr(ctl, "check_ports", lambda *args: None)
    ctl.recover(TOKEN)
    assert bench.units == bench.original


def test_uart_only_restore_requires_original_topology(bench, disk, monkeypatch):
    monkeypatch.setattr(ctl, "BASE", bench.home)
    (bench.home / "uart-only").write_bytes(b"v1\n")
    monkeypatch.setattr(ctl, "health", lambda: "none")
    ctl.prepare()
    assert ctl.read("ledger")["box"] == "none"
    disk.api.write(ctl, dict(disk.data, box="none"), "clean")
    assert disk.api.record(ctl)["box"] == "none"
    (bench.home / "uart-only").write_bytes(b"bad")
    with pytest.raises(ValueError):
        ctl.recover(TOKEN)
    assert not any(bench.units.values())
    (bench.home / "uart-only").write_bytes(b"v1\n")
    ctl.recover(TOKEN)
    assert bench.units == bench.original
