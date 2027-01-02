"""Independent host installations. The synthetic ZIPs never run."""

import hashlib
import json
import os
import zipfile

import pytest

from unofficial import remote_agent as agent
from unofficial.handover import host_store, updates

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private Linux release store")
OLD = "0.1.0-alpha.16"
NEW = "0.1.0-alpha.17"


def release(root, version, extra=None):
    path = root / (version + ".zip")
    with zipfile.ZipFile(path, "w") as archive:
        metadata = agent.metadata(version)
        names = agent.REQUIRED
        if version == OLD:
            metadata["scope"] = "retained-controllers-inactive"
            names = {n for n in names if not n.startswith("replay/") and not n.endswith("trial.py")}
        for name in sorted(names):
            archive.writestr(name, version)
        archive.writestr("release.json", json.dumps(metadata))
        if extra:
            archive.writestr(extra, b"extra")
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "host"
    root.mkdir(mode=0o700)
    store = host_store.Store(root)
    store.prepare(OLD, *release(tmp_path, OLD), initial=True)
    return store


def test_host_update_recovery_and_repeat(store, tmp_path):
    old = updates.read(store.path)
    assert old["system"] == {"version": OLD, "remote_version": OLD, "rollback_version": None}
    store.prepare(NEW, *release(tmp_path, NEW))
    offered = updates.read(store.path)
    assert offered["system"]["version"] == OLD and offered["system"]["remote_version"] == NEW
    assert not (store.root / ".plus4-unofficial" / NEW).exists()
    with store.install("plus4-update-system.service", offered):
        assert updates.read(store.path)["system"]["version"] == NEW
        with pytest.raises(ValueError):
            store.prepare(NEW, *release(tmp_path, NEW))
    current = updates.read(store.path)
    assert current["system"]["rollback_version"] == OLD
    with store.install("plus4-recover-system.service", current):
        assert updates.read(store.path)["system"] == dict(offered["system"], rollback_version=NEW)
    with store.install("plus4-update-full.service", updates.read(store.path)):
        assert updates.read(store.path) == current
    for version in (OLD, NEW):
        assert (store.root / ".plus4-unofficial" / version / agent.HELPER).read_text() == version


@pytest.mark.parametrize(
    "fault",
    [
        "digest",
        "wrong-version",
        "replace",
        "traversal",
        "changed",
        "damaged",
        "old",
        "invalid-unit",
        "interrupt",
        "permissions",
        "symlink",
    ],
)
def test_host_store_preserves_previous_selection(store, tmp_path, monkeypatch, fault):
    bundle, sha = release(tmp_path, NEW, "../escape" if fault == "traversal" else None)
    original = store.path.read_bytes()
    if fault in ("digest", "wrong-version", "replace", "traversal", "permissions", "symlink"):
        if fault == "permissions":
            store.root.chmod(0o755)
        if fault == "symlink":
            link = tmp_path / "link"
            link.symlink_to(bundle)
            bundle = link
        if fault == "replace":
            bundle, sha = release(tmp_path, OLD, "recipe/modified")
        version = {"wrong-version": "0.1.0-alpha.19", "replace": OLD}.get(fault, NEW)
        with pytest.raises((ValueError, OSError)):
            store.prepare(version, bundle, sha if fault != "digest" else "0" * 64)
        assert store.path.read_bytes() == original
        return
    store.prepare(NEW, bundle, sha)
    original = store.path.read_bytes()
    expected = updates.read(store.path)
    unit = "plus4-update-system.service"
    if fault == "damaged":
        (store.root / NEW / "host.zip").write_bytes(b"broken")
    if fault == "old":
        (store.root / ".plus4-unofficial" / OLD / agent.HELPER).write_bytes(b"changed")
    if fault == "invalid-unit":
        unit = "plus4-update-fluidd.service"
    if fault == "changed":
        expected["system"]["remote_version"] = "0.1.0-alpha.20"
    if fault == "interrupt":
        monkeypatch.setattr(
            host_store.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("no space"))
        )
    with pytest.raises((ValueError, OSError)), store.install(unit, expected):
        pytest.fail("Should not publish")
    assert store.path.read_bytes() == original
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("fault", [None, "archive", "other-inventory", "no-control", "busy"])
def test_system_route_uses_only_private_release_store(store, tmp_path, monkeypatch, fault):
    from types import SimpleNamespace

    from unofficial.handover import printctl, slicer
    from unofficial.handover.job_library import Failure

    store.prepare(NEW, *release(tmp_path, NEW))
    calls = []

    def endpoint(work, method, **kw):
        if method == "objects/query":
            return {
                "status": {
                    "webhooks": {"state": "ready"},
                    "print_stats": {"state": "standby"},
                    "plus4_handover": {"instance": "b" * 32, "colour": None},
                },
                "eventtime": 11,
            }
        if method == "plus4/ownership":
            return {"profile": "e" * 64, "idle": fault != "busy", "sealed": False}
        if method == "plus4/hold_power":
            calls.append("held")
            return {"held": kw["ticket"]}
        assert method == "plus4/reject_power"
        calls.append("released")
        return {"released": True}

    monkeypatch.setattr(printctl, "request", endpoint)
    monkeypatch.setattr(
        slicer, "systemctl", lambda *a, **kw: pytest.fail("External installer invoked")
    )
    opts = {"host_store": store.root, "port": 0, "control": fault != "no-control"}
    if fault == "other-inventory":
        with pytest.raises(ValueError):
            slicer.Server(tmp_path, "a" * 64, **opts, update_state=store.path)
        return
    with slicer.Server(tmp_path, "a" * 64, **opts) as server:

        def run(action, **args):
            return server.invoke(
                "POST", "/machine/update/" + action, args, caller=SimpleNamespace(admin=True)
            )

        if fault:
            if fault == "archive":
                (store.root / NEW / "host.zip").write_bytes(b"oops")
            with pytest.raises(Failure):
                run("system")
            assert store.inventory()["system"]["version"] == OLD and not server.power_pending
            assert calls == (["held", "released"] if fault == "archive" else [])
            return
        assert run("system") == "ok"
        assert store.inventory()["system"]["version"] == NEW
        assert run("system") == "ok"
        assert calls == ["held", "released"]
        assert run("recover", name="system") == "ok"
        assert store.inventory()["system"]["version"] == OLD
        assert calls == ["held", "released"] * 2


@pytest.mark.parametrize(
    "extra",
    [
        "../escape",
        "replay/plus4-box-klipper.dict",
        "runtime/usr/./bad",
        "recipe/../bad",
        "recipe/a\\b",
    ],
)
def test_alpha16_is_confined_to_original_inactive_layout(tmp_path, extra):
    store = host_store.Store(tmp_path)
    with pytest.raises(ValueError):
        store.prepare(OLD, *release(tmp_path, OLD, extra), initial=True)
    assert not store.path.exists()
