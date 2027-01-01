"""Service state transitions without accessing devices, systemd or the network."""

import json
from types import SimpleNamespace

import pytest

from unofficial.handover import control as ctl

DIGEST = "a" * 64
TOKEN = "b" * 32


@pytest.fixture
def bench(tmp_path, monkeypatch):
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
        units=units, events=events, original=original, change=change, home=tmp_path
    )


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


def test_readiness_requires_live_controllers_and_watchdog(monkeypatch):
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
    config = SimpleNamespace(get_printer=lambda: printer, error=ValueError)
    candidate.load_config(config)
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
    with pytest.raises(ValueError, match="ownership"):
        ctl.check_ports(box, True)
    processes.clear()
    ctl.check_ports(box, False)
