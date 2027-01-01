"""Persistence of the QIDIStudio Box setting on the resident Linux service."""

import os
import stat

import pytest

from unofficial.handover import reload_store

pytestmark = pytest.mark.skipif(os.name != "posix", reason="resident Linux service")
PROFILE = "7" * 64


def test_persistent_reload_is_private_and_bound_to_the_commission(tmp_path):
    store = reload_store.Preference(tmp_path, PROFILE)
    assert store.read() is None
    store.write(False)
    assert reload_store.Preference(tmp_path, PROFILE).read() is False
    assert reload_store.Preference(tmp_path, "6" * 64).read() is None
    store.write(True)
    assert reload_store.Preference(tmp_path, PROFILE).read() is True
    (record,) = tmp_path.iterdir()
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    with pytest.raises(ValueError):
        reload_store.Preference(tmp_path, "../other")


def test_bad_settings_never_enable_a_spare(tmp_path):
    store = reload_store.Preference(tmp_path, PROFILE)
    store.write(True)
    (record,) = tmp_path.iterdir()
    record.write_bytes(b"1\nextra")
    assert store.read() is False
    record.unlink()
    os.mkfifo(record)
    assert store.read() is False
    record.unlink()
    other = tmp_path / "other"
    other.write_bytes(b"1\n")
    record.symlink_to(other)
    assert store.read() is False
    store.write(False)
    assert store.read() is False and other.read_bytes() == b"1\n"
    record.chmod(0o644)
    assert store.read() is False


def test_failed_reload_commit_preserves_old_setting(tmp_path, monkeypatch):
    store = reload_store.Preference(tmp_path, PROFILE)
    store.write(False)

    def interrupted(*args, **kwargs):
        raise OSError("interrupted")

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(OSError):
        store.write(True)
    assert store.read() is False
    assert len(list(tmp_path.iterdir())) == 1


def test_insecure_directory_is_rejected(tmp_path):
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        reload_store.Preference(tmp_path, PROFILE)


def test_failed_flush_retries_even_when_value_matches_previous_preference(tmp_path, monkeypatch):
    store = reload_store.Preference(tmp_path, PROFILE)
    store.write(True)
    original = os.fsync

    def interrupted(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory flush failed")
        original(fd)

    with monkeypatch.context() as changes:
        changes.setattr(os, "fsync", interrupted)
        store.write(True)
        with pytest.raises(OSError):
            store.write(False)
        with pytest.raises(OSError):
            store.write(True)
    store.write(False)
    assert reload_store.Preference(tmp_path, PROFILE).read() is False
