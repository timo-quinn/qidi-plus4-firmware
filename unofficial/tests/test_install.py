"""Release installation on a disposable filesystem without systemd or hardware."""

import hashlib
import json
import os
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from unofficial.handover import control as c
from unofficial.handover import install, resident

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux filesystem")


@pytest.fixture
def host(tmp_path, monkeypatch):
    for module, name, relative in (
        (c, "BASE", "lib/handover"),
        (c, "INSTALLED", "units"),
        (resident, "DISK", "data/services"),
        (c, "STATE", "run/lock"),
        (install, "INIT", "init"),
    ):
        path = tmp_path / relative
        monkeypatch.setattr(module, name, path)
        path.parent.mkdir(exist_ok=True)
    for path in (c.INSTALLED, install.INIT / "hooks", install.INIT / "scripts/local-premount"):
        path.mkdir(parents=True)
    archive = tmp_path / "host.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for name in c.agent.REQUIRED:
            z.writestr(name, b"test")
        for name in install.RUNTIME:
            z.write(Path(install.__file__).parent / name, "recipe/unofficial/handover/" + name)
        z.write(c.agent.__file__, "recipe/unofficial/remote_agent.py")
        z.writestr("release.json", json.dumps(c.agent.metadata(c.VERSION)))

    def trust(path):
        mode = path.lstat().st_mode
        if tmp_path in path.parents:
            assert not mode & 0o022 and (stat.S_ISREG(mode) or stat.S_ISDIR(mode))

    events = []

    def service(action, *args, **kwargs):
        events.append(action)
        if action == "show":
            path = c.INSTALLED / args[-1]
            text = "ActiveState=inactive\nLoadState="
            text += ("loaded\nFragmentPath=" + str(path)) if path.exists() else "not-found"
            return SimpleNamespace(returncode=0, stdout=text.encode())
        assert action in ("daemon-reload", "enable", "is-enabled")
        if action == "enable":
            assert args == (resident.BOOT,)
        return SimpleNamespace(returncode=0, stdout=b"enabled")

    monkeypatch.setattr(c, "trusted", trust)
    monkeypatch.setattr(c, "systemctl", service)
    monkeypatch.setattr(c, "properties", lambda name: {})
    monkeypatch.setattr(c, "check_platform", lambda: None)
    monkeypatch.setattr(c, "snapshot", lambda: list(c.STOCK))
    monkeypatch.setattr(c, "health", lambda: "none" if c.uart_only() else "box")
    monkeypatch.setattr(c, "check_ports", lambda *args: None)
    monkeypatch.setattr(os, "sync", lambda: None)
    monkeypatch.setattr(install.subprocess, "run", lambda argv, **kwargs: events.append(argv[0]))
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    return (c, archive, sha, b"", "", False), events


def test_interrupted_publication_and_conflict(host, monkeypatch):
    args, events = host
    with monkeypatch.context() as m:

        def interrupt(*args):
            raise InterruptedError

        m.setattr(install, "publish", interrupt)
        with pytest.raises(InterruptedError):
            install.deploy(*args)
    assert c.BASE.is_dir() and "enable" not in events
    report = install.deploy(*args)
    assert report == {
        "state": "installed",
        "active": False,
        "version": c.VERSION,
        "sha256": args[2],
    }
    unit = c.INSTALLED / c.UNIT
    stamp = unit.stat().st_ino
    assert install.deploy(*args) == report and unit.stat().st_ino == stamp
    assert "/usr/sbin/update-initramfs" not in events
    unit.write_bytes(b"local")
    with pytest.raises(ValueError, match="conflicting"):
        install.deploy(*args)
    assert unit.read_bytes() == b"local"


def test_commission_and_boot_opt_in(host, monkeypatch):
    args, events = host
    profile = b'{"box":"none"}'
    digest = hashlib.sha256(profile).hexdigest()

    def manifest(ctl, baseline, sha):
        assert baseline == {"sha256": args[2], "box": "none"} and sha == digest
        assert (ctl.BASE / c.printing.MANIFEST).read_bytes() == profile

    monkeypatch.setattr(c.printing, "check_manifest", manifest)
    with pytest.raises(ValueError, match="wrong profile"):
        install.deploy(*args[:3], profile, "b" * 64, True)
    assert not c.BASE.exists()
    report = install.deploy(*args[:3], profile, digest, True)
    assert report["profile_sha256"] == digest and c.uart_only()
    assert "/usr/sbin/update-initramfs" in events
    (c.BASE / "candidate.py").write_bytes(b"drift")
    with pytest.raises(ValueError, match="changed supervisor"):
        c.verify_release(args[2])


@pytest.mark.parametrize("fail", ["proof", "trial", "restore", "promotion", None])
def test_permanent_requires_complete_qualification(monkeypatch, tmp_path, fail):
    calls = []
    sha = "a" * 64

    def step(name, *args):
        calls.append(name)
        if name == fail:
            raise ValueError("refused")

    monkeypatch.setattr(resident, "record", lambda c: None)
    monkeypatch.setattr(c, "session_state", lambda: "stock")
    monkeypatch.setattr(c, "snapshot", lambda: list(c.STOCK))
    monkeypatch.setattr(c, "check_platform", lambda: None)
    monkeypatch.setattr(c, "verify_release", lambda s: step("verify", s))
    monkeypatch.setattr(resident, "prerequisites", lambda *args: step("proof"))
    monkeypatch.setattr(
        c, "operate", lambda action, *args: step("trial" if action == "handover" else action)
    )
    monkeypatch.setattr(c, "STATE", tmp_path)
    monkeypatch.setattr(c, "read", lambda key: {"boot": resident.boot_id()})
    (tmp_path / "restored").touch()
    monkeypatch.setattr(resident, "start", lambda *args: step("promotion"))
    if fail:
        with pytest.raises(ValueError, match="refused"):
            resident.dispatch(c, "permanent", sha)
    else:
        resident.dispatch(c, "permanent", sha)
    order = ["verify", "proof", "trial", "restore", "promotion"]
    assert calls == (order[: order.index(fail) + 1] if fail else order)
