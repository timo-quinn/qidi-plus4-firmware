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
