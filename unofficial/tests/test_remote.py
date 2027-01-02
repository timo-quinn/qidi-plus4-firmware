"""All remote interactions here use synthetic fixtures."""

import ast
import hashlib
import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from unofficial import remote
from unofficial import remote_agent as agent
from unofficial.plus4_firmware import VERSION

TARGET = {
    "name": "bench16",
    "address": "192.0.2.16",
    "model": "plus4",
    "firmware": "stock",
    "user": "mks",
    "port": 22,
    "moonrakerPort": 7125,
    "identityFile": "/keys/bench 16",
}


READY = {
    **TARGET,
    "reachable": True,
    "klippyState": "ready",
    "printState": "standby",
    "idleState": "Idle",
    "paused": False,
}


@pytest.mark.parametrize(
    "override",
    [
        {"paused": True},
        {"bedTarget": 50},
        {"printState": "printing"},
        {"name": "different"},
        {"address": "192.0.2.17"},
        {"reachable": False},
    ],
)
def test_hlab_refusal_precedes_ssh(monkeypatch, override):
    def run(args, **kwargs):
        assert args[0] == "hlab"
        row = TARGET if "printers" in args else {**READY, **override}
        return subprocess.CompletedProcess(args, 0, json.dumps([row]).encode())

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="hlab"):
        remote.execute("check", "bench16")


def test_bootstrap_supports_stock_python():
    ast.parse(Path(agent.__file__).read_text(), feature_version=(3, 7))


def test_inventory_and_transport(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "hlab":
            return subprocess.CompletedProcess(
                args, 0, json.dumps([TARGET if "printers" in args else READY]).encode()
            )
        assert args[0] == "ssh" and "BatchMode=yes" in args and "StrictHostKeyChecking=yes" in args
        assert args[-2] == "mks@192.0.2.16" and str(Path(TARGET["identityFile"])) in args
        assert "check" in args[-1] and "7125" in args[-1]
        return subprocess.CompletedProcess(
            args,
            0,
            json.dumps(
                {"state": "eligible", "active": False, "version": VERSION, "sha256": ""}
            ).encode(),
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert remote.execute("check", "bench16", config="test.yaml")["state"] == "eligible"
    assert calls[0] == [
        "hlab",
        "--config",
        "test.yaml",
        "printer",
        "printers",
        "bench16",
        "-o",
        "json",
    ]
    assert len(calls) == 3
    assert calls[1][-5:] == ["printer", "status", "bench16", "-o", "json"]


@pytest.mark.parametrize(
    "inventory",
    [
        [],
        [TARGET, TARGET],
        [dict(TARGET, name="other")],
        [dict(TARGET, model="other")],
        [dict(TARGET, firmware="auto")],
        [dict(TARGET, address="-oProxyCommand")],
        [dict(TARGET, user="root")],
        [dict(TARGET, moonrakerPort=True)],
    ],
)
def test_reject_inventory(inventory):
    with pytest.raises(ValueError):
        remote.target(inventory, "bench16")


@pytest.mark.parametrize("name", ["all", "tag:lab", "printers,other", "-i", "@group", "*"])
def test_no_selectors(monkeypatch, name):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("contacted inventory"))
    with pytest.raises(ValueError):
        remote.execute("check", name)


def snapshot():
    data = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "standby"},
        "pause_resume": {"is_paused": False},
        "idle_timeout": {"state": "Idle"},
        "virtual_sdcard": {"is_active": False},
        "heaters": {"available_heaters": ["extruder", "heater_bed", "heater_generic chamber"]},
        "configfile": {"settings": {}},
    }
    for name in data["heaters"]["available_heaters"]:
        data[name] = {"target": 0}
    for name, (version, mcu, freq, serial) in agent.BOARDS.items():
        data[name] = {
            "mcu_version": version,
            "mcu_constants": {"MCU": mcu, "CLOCK_FREQ": freq, "PWM_MAX": 255},
        }
        data["configfile"]["settings"][name.lower()] = {
            "serial": serial or "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00",
            "baud": 500000,
        }
    return data


@pytest.mark.parametrize(
    "key,patch",
    [
        ("webhooks", {"state": "shutdown"}),
        ("print_stats", {"state": "printing"}),
        ("idle_timeout", {"state": "Printing"}),
        ("virtual_sdcard", {"is_active": True}),
        ("pause_resume", {"is_paused": True}),
        ("heater_generic chamber", {"target": 1}),
        ("extruder", {"target": False}),
        ("heaters", {"available_heaters": []}),
        ("mcu", {"mcu_version": "other"}),
        ("mcu U_1", {"mcu_constants": {}}),
        ("configfile", {"settings": {}}),
        ("mcu mcu_box1", {"mcu_version": "other"}),
    ],
)
def test_preflight(key, patch):
    data = snapshot()
    agent.validate(data)
    data[key].update(patch)
    with pytest.raises(ValueError):
        agent.validate(data)


def test_wrong_device():
    data = snapshot()
    data["configfile"]["settings"]["mcu"]["serial"] = "/dev/ttyS0"
    with pytest.raises(ValueError):
        agent.validate(data)


def bundle(extra=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        for name in agent.REQUIRED:
            z.writestr(name, b"test")
        z.writestr("host/klipper/klippy/chelper/trapq.c", b"source")
        z.writestr("release.json", json.dumps(agent.metadata(VERSION)))
        if extra:
            z.writestr(extra, b"bad")
    return stream.getvalue()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stage(home, data, sha=None):
    return agent.stage(home, VERSION, sha or digest(data), io.BytesIO(data), lambda: None)


def test_repeat_and_drift(tmp_path):
    data = bundle()
    assert stage(tmp_path, data) == "staged"
    folder = tmp_path / ".plus4-unofficial" / VERSION
    host = folder / "host/klipper/klippy/klippy.py"
    modified = host.stat().st_mtime_ns
    assert stage(tmp_path, data) == "unchanged"
    assert modified == host.stat().st_mtime_ns
    host.write_bytes(b"edit")
    with pytest.raises(ValueError):
        stage(tmp_path, data)
    assert host.read_bytes() == b"edit"


@pytest.mark.parametrize(
    "entry", ["host/../x", "firmware/x.bin", "/host/x", "host\\x", "host//x", "host/./x"]
)
def test_unsafe_archive(tmp_path, entry):
    with pytest.raises(ValueError):
        stage(tmp_path, bundle(entry))
    assert not (tmp_path / ".plus4-unofficial" / VERSION).exists()


def test_digest_checked_at_both_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("contacted inventory"))
    path = tmp_path / "bundle.zip"
    data = bundle()
    path.write_bytes(data)
    with pytest.raises(ValueError):
        remote.execute("stage", "bench16", bundle=path, sha256="0" * 64)
    with pytest.raises(ValueError):
        stage(tmp_path, data, "0" * 64)
    assert not (tmp_path / ".plus4-unofficial" / VERSION).exists()


def test_loss_of_idle_prevents_publish(tmp_path):
    data = bundle()

    def busy():
        raise ValueError("busy")

    with pytest.raises(ValueError, match="busy"):
        agent.stage(tmp_path, VERSION, digest(data), io.BytesIO(data), busy)
    assert not list((tmp_path / ".plus4-unofficial").iterdir())


@pytest.mark.skipif(os.name == "nt", reason="Linux target permissions")
def test_symlink_and_modes(tmp_path):
    data = bundle()
    parent = tmp_path / ".plus4-unofficial"
    parent.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        stage(tmp_path, data)
    parent.unlink()
    stage(tmp_path, data)
    dest = parent / VERSION
    assert (dest / "runtime/usr/bin/python3.12").stat().st_mode & 0o777 == 0o700
    (dest / "extra").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        stage(tmp_path, data)


def test_staging_transport(tmp_path, monkeypatch):
    import shlex
    import sys

    data = bundle()
    path = tmp_path / "input.zip"
    path.write_bytes(data)
    run = subprocess.run

    def local(args, **kwargs):
        if args[0] == "hlab":
            return subprocess.CompletedProcess(
                args, 0, json.dumps([TARGET if "printers" in args else READY]).encode()
            )
        assert args[0] == "ssh"
        cmd = shlex.split(args[-1])
        assert cmd[:4] == ["python3", "-I", "-B", "-c"]
        # Exercise the same stdin framing in a child interpreter. Replace
        # hardware checks with a no-op and confine its home to the fixture.
        code = cmd[4].replace("exec(compile", "__name__='fixture'; exec(compile")
        cmd[4] = code + "; preflight=lambda *a:None; main(*sys.argv[1:])"
        return run(
            [sys.executable, *cmd[1:]],
            env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)),
            **kwargs,
        )

    monkeypatch.setattr(subprocess, "run", local)
    for state in ("staged", "unchanged"):
        receipt = remote.execute("stage", "bench16", bundle=path, sha256=digest(data))
        assert receipt["state"] == state and receipt["active"] is False
    assert (tmp_path / ".plus4-unofficial" / VERSION / "release.json").is_file()


def test_probe_uses_local_moonraker_and_only_privileged_version_read(tmp_path, monkeypatch):
    import types

    monkeypatch.setattr(agent.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(agent.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(Path, "read_text", lambda p: "QIDI@x-plus_4")
    monkeypatch.setattr(agent.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=1024**3))
    version = "2.1.3"

    def version_read(args, **kwargs):
        assert args == ["/usr/bin/sudo", "-n", "/bin/cat", "--", "/root/xindi/version"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        return ("[version]\nsoc = V" + version + "\n").encode()

    monkeypatch.setattr(subprocess, "check_output", version_read)
    requests = []

    class Local:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == 7125

        def request(self, method, path):
            assert method == "GET"
            requests.append(path)

        def getresponse(self):
            return types.SimpleNamespace(
                status=200, read=lambda n: json.dumps({"result": {"status": snapshot()}}).encode()
            )

        def close(self):
            pass

    monkeypatch.setattr(agent.http.client, "HTTPConnection", Local)
    agent.preflight(tmp_path, 7125)
    assert requests[0] == "/printer/objects/query?heaters"
    assert "mcu%20U_1" in requests[1] and "heater_generic%20chamber" in requests[1]
    version = "2.1.1"
    with pytest.raises(ValueError, match="SOC"):
        agent.preflight(tmp_path, 7125)
    assert len(requests) == 2


def test_extraction_keeps_precompiled_helper_current(tmp_path):
    data = bundle()
    stage(tmp_path, data)
    directory = tmp_path / ".plus4-unofficial" / VERSION / "host/klipper/klippy/chelper"
    helper = directory / "c_helper.so"
    source = directory / "trapq.c"
    assert helper.stat().st_mtime > source.stat().st_mtime
    os.utime(source, (helper.stat().st_mtime + 10,) * 2)
    with pytest.raises(ValueError, match="helper"):
        stage(tmp_path, data)


class Manager:
    def __init__(self):
        self.calls = []
        self.unit = None
        self.fail = False
        self.ready = True

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        assert "--user" in cmd
        if cmd[0].endswith("systemd-run"):
            self.unit = next(v.split("=", 1)[1] for v in cmd if v.startswith("--unit="))
            self.desc = next(v.split("=", 1)[1] for v in cmd if v.startswith("--description="))
            if self.fail:
                raise subprocess.TimeoutExpired(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0, b"")
        if "stop" in cmd:
            assert self.unit and self.unit == cmd[-1]
            self.unit = None
            return subprocess.CompletedProcess(cmd, 0, b"")
        assert "show" in cmd
        if not self.unit:
            return subprocess.CompletedProcess(
                cmd, 4, b"LoadState=not-found\nActiveState=inactive\n"
            )
        assert cmd[-1] == self.unit
        state = "active" if self.ready else "activating"
        return subprocess.CompletedProcess(
            cmd,
            0,
            f"LoadState=loaded\nActiveState={state}\nSubState=running\nTransient=yes\nDescription={self.desc}\nType=notify\nPrivateDevices=yes\n".encode(),
        )


@pytest.fixture
def manager(monkeypatch, tmp_path):
    if os.name != "posix":
        pytest.skip("Linux user service manager")
    m = Manager()
    monkeypatch.setattr(subprocess, "run", m)
    stage(tmp_path, bundle())
    return m


def test_owned_trial_only(manager, tmp_path):
    assert agent.trial(tmp_path, VERSION, "activate", lambda: None) == "running"
    launch = next(cmd for cmd in manager.calls if cmd[0].endswith("systemd-run"))
    for flag in [
        "RuntimeMaxSec=120",
        "TimeoutStartSec=45",
        "TimeoutStopSec=5",
        "Type=notify",
        "KillMode=control-group",
        "PrivateDevices=yes",
        "Restart=no",
    ]:
        assert "--property=" + flag in launch
    assert agent.trial(tmp_path, VERSION, "status") == "running"
    with pytest.raises(ValueError):
        agent.trial(tmp_path, VERSION, "activate", lambda: None)
    manager.desc = "another service"
    with pytest.raises(ValueError):
        agent.trial(tmp_path, VERSION, "rollback")
    assert not any("stop" in cmd for cmd in manager.calls)


@pytest.mark.parametrize("expiry", [False, True])
def test_rollback_independent_of_moonraker(manager, tmp_path, monkeypatch, capsys, expiry):
    agent.trial(tmp_path, VERSION, "activate", lambda: None)
    if expiry:
        manager.unit = None
    monkeypatch.setattr(agent, "preflight", lambda *a: pytest.fail("queried printer"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(os, "umask", lambda *a: None)
    # Exercise non-root main guard while preserving real fixture ownership.
    monkeypatch.setattr(agent, "unprivileged", lambda: True)
    for action in ("rollback", "rollback", "status"):
        agent.main(action, "7125", VERSION, "")
        assert json.loads(capsys.readouterr().out)["state"] == "inactive"
    assert sum("stop" in cmd for cmd in manager.calls) == int(not expiry)


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_start_is_stopped(manager, tmp_path, timeout):
    manager.ready = False
    manager.fail = timeout
    with pytest.raises((ValueError, subprocess.TimeoutExpired)):
        agent.trial(tmp_path, VERSION, "activate", lambda: None)
    assert manager.unit is None and any("stop" in cmd for cmd in manager.calls)


def test_no_activation_with_drift(manager, tmp_path):
    data = bundle()
    (tmp_path / ".plus4-unofficial" / VERSION / "release.json").write_text("{}")
    with pytest.raises(ValueError):
        agent.stage(
            tmp_path, VERSION, digest(data), io.BytesIO(data), lambda: None, verify_only=True
        )
    assert not manager.calls


def test_manager_failure_is_not_inactive(manager, tmp_path, monkeypatch):
    agent.trial(tmp_path, VERSION, "activate", lambda: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, b""))
    with pytest.raises(ValueError):
        agent.trial(tmp_path, VERSION, "rollback")


def test_activation_requires_existing_stage_and_idle_recheck(manager, tmp_path):
    data = bundle()
    other = tmp_path / ".plus4-unofficial" / VERSION
    other.rename(tmp_path / "saved")
    with pytest.raises(ValueError, match="Stage"):
        agent.stage(
            tmp_path, VERSION, digest(data), io.BytesIO(data), lambda: None, verify_only=True
        )
    assert not other.exists()
    (tmp_path / "saved").rename(other)

    def busy():
        raise ValueError("busy")

    with pytest.raises(ValueError, match="busy"):
        agent.trial(tmp_path, VERSION, "activate", busy)
    assert not manager.calls


def test_trial_refuses_exposed_devices(monkeypatch):
    import sys

    from unofficial import trial

    if os.name != "posix":
        pytest.skip("Linux device namespaces")
    monkeypatch.setattr(sys, "argv", ["trial", str(os.stat("/dev").st_dev)])
    with pytest.raises(SystemExit, match="isolation"):
        trial.main()


def test_disconnect_before_ready_leaves_host_deadline_and_identity(manager, tmp_path, monkeypatch):
    class Disconnected(BaseException):
        pass

    def disconnect(cmd, **kwargs):
        result = manager(cmd, **kwargs)
        if cmd[0].endswith("systemd-run"):
            assert "--property=TimeoutStartSec=45" in cmd and "--property=RuntimeMaxSec=120" in cmd
            raise Disconnected
        return result

    monkeypatch.setattr(subprocess, "run", disconnect)
    with pytest.raises(Disconnected):
        agent.trial(tmp_path, VERSION, "activate", lambda: None)
    assert agent.trial(tmp_path, VERSION, "status") == "running"
    manager.unit = None  # Host collected the transient unit while the client was away.
    assert agent.trial(tmp_path, VERSION, "status") == "inactive"


def test_unconfirmed_stop_is_not_success(manager, tmp_path, monkeypatch):
    agent.trial(tmp_path, VERSION, "activate", lambda: None)

    def refuse(cmd, **kwargs):
        if "stop" in cmd:
            return subprocess.CompletedProcess(cmd, 1, b"")
        return manager(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", refuse)
    with pytest.raises(ValueError, match="unconfirmed"):
        agent.trial(tmp_path, VERSION, "rollback")
    assert agent.trial(tmp_path, VERSION, "status") == "running"


def test_concurrent_control_is_refused(manager, tmp_path):
    import fcntl

    fd = os.open(tmp_path / ".plus4-unofficial", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            agent.trial(tmp_path, VERSION, "activate", lambda: None)
    finally:
        os.close(fd)
    assert not manager.calls


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "busy",
        "pause",
        "sd",
        "state",
        "target",
        "hot",
        "chamber",
        "board",
        "serial",
        "baud",
        "clock",
        "version",
        "extra",
        "box",
        "unmarked",
        "invalid",
    ],
)
def test_uart_only_handover_requires_exact_stock_evidence(tmp_path, monkeypatch, fault):
    from unofficial.handover import control as ctl

    data = snapshot()
    for heater in data["heaters"]["available_heaters"]:
        data[heater]["temperature"] = 23
    settings = data["configfile"]["settings"]
    del settings["mcu mcu_box1"]
    if fault != "box":
        data["mcu mcu_box1"] = {}
    if fault == "busy":
        data["print_stats"]["state"] = "printing"
    if fault == "state":
        data["webhooks"]["state"] = "error"
    if fault == "pause":
        data["pause_resume"]["is_paused"] = True
    if fault == "sd":
        data["virtual_sdcard"]["is_active"] = True
    if fault == "target":
        data["heater_bed"]["target"] = 5
    if fault == "hot":
        data["extruder"]["temperature"] = 48
    if fault == "chamber":
        data["heaters"]["available_heaters"].pop()
    if fault == "board":
        del settings["mcu u_1"]
    if fault == "extra":
        settings["mcu mcu_box1"] = {}
    if fault == "serial":
        settings["mcu u_1"]["serial"] = "/dev/ttyS2"
    if fault == "baud":
        settings["mcu"]["baud"] = 115200
    if fault == "clock":
        data["mcu"]["mcu_constants"]["CLOCK_FREQ"] = 1
    if fault == "version":
        data["mcu U_1"]["mcu_version"] = "other"
    monkeypatch.setattr(ctl, "BASE", tmp_path)
    monkeypatch.setattr(ctl, "trusted", lambda _: None)
    monkeypatch.setattr(ctl.agent, "query", lambda *a: data)
    if fault != "unmarked":
        (tmp_path / "uart-only").write_bytes(b"bad" if fault == "invalid" else b"v1\n")
    if fault:
        with pytest.raises(ValueError):
            ctl.health()
    else:
        assert ctl.health() == "none"
        with pytest.raises(agent.Refusal):
            agent.validate(data)


@pytest.mark.parametrize("printing", [False, True])
def test_explicit_uart_only_provision(tmp_path, printing):
    from unofficial import printer
    from unofficial.handover import provision

    archive = tmp_path / "host.zip"
    archive.write_bytes(bundle())
    with zipfile.ZipFile(archive, "a") as z:
        z.writestr(
            "recipe/unofficial/remote_agent.py",
            Path(agent.__file__).read_bytes().replace(b"\r\n", b"\n"),
        )
        for name in provision.RUNTIME:
            z.write(provision.HERE / name, "recipe/unofficial/handover/" + name)
    args = archive, digest(archive.read_bytes()), tmp_path / "provisioned"
    for opts in (
        {"box": "none"},
        {"box": "test", "no_box": True},
        {"slot": "slot0", "no_box": True},
        {"box_environment": True, "no_box": True},
    ):
        with pytest.raises(ValueError, match="--no-box"):
            provision.prepare(*args, **opts)
        assert not args[2].exists()
    options = {}
    if printing:
        source = tmp_path / "profile"
        printer.render(
            source,
            stage="commission",
            part_fan="stock",
            x_offset=0,
            y_offset=0,
            z_offset=1,
            calibration={
                heater: {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20}
                for heater in ("extruder", "heater_bed")
            },
        )
        options = {"profile": source, "machine": "a" * 32, "panel": "2.1.3"}
    provision.prepare(*args, no_box=True, **options)
    assert (args[2] / "uart-only").read_bytes() == b"v1\n"
    manifest = args[2] / "commission.json"
    assert manifest.exists() is printing
    if printing:
        assert json.loads(manifest.read_bytes())["box"] == "none"
