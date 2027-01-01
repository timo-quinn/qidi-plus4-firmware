"""Managed USB lifecycle with synthetic Linux mount records and no host commands."""

import os
from pathlib import Path, PurePosixPath

import pytest

from unofficial.handover import usb

DEVICE = "/dev/disk/by-id/usb-Example_Station-0:0-part1"
TARGET = PurePosixPath("/media/plus4")
OPTIONS = "noauto,user,ro,nosuid,nodev,noexec,uid=1000"
ENTRY = f"{DEVICE} {TARGET} vfat {OPTIONS} 0 0"
ACTIVE = f"45 31 8:1 / {TARGET} ro,nodev,nosuid,noexec,relatime - vfat /dev/sda1 ro"


def test_explicit_read_only_partition():
    assert usb.partition(ENTRY, TARGET) == (Path(DEVICE), "vfat")
    ext = ENTRY.replace("vfat", "ext4").replace("uid=1000", "noload")
    assert usb.partition(ext, TARGET) == (Path(DEVICE), "ext4")
    with pytest.raises(ValueError):
        usb.partition(ext.replace(",noload", ""), TARGET)


@pytest.mark.skipif(not Path("/proc/self/mountinfo").exists(), reason="Linux kernel mount IDs")
def test_directory_identity_uses_its_live_kernel_mount(tmp_path):
    with usb.directory(tmp_path) as fd:
        info = os.fstat(fd)
        number = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
        record = next(
            line.split()
            for line in usb.mount_table().splitlines()
            if line.split()[0] == str(usb.mount_id(fd))
        )
        assert record[2] == number


@pytest.mark.parametrize(
    "line",
    [
        ENTRY.replace("usb-", "ata-"),
        ENTRY.replace("-part1", ""),
        ENTRY.replace("ro", "rw"),
        ENTRY.replace("user", "users"),
        ENTRY.replace("noauto", "auto"),
        ENTRY.replace("vfat", "auto"),
        ENTRY.replace("nodev", "dev"),
        ENTRY.replace("nosuid", "suid"),
        ENTRY.replace("noexec", "exec"),
        ENTRY.replace("uid=1000", "uid=1000,rw"),
        ENTRY + "\n" + ENTRY,
        ENTRY.replace("usb-", "usb-../"),
        ENTRY.replace("/media/plus4", "/media/other"),
    ],
)
def test_refuse_untrusted_or_ambiguous_fstab(line):
    with pytest.raises(ValueError):
        usb.partition(line, TARGET)


@pytest.fixture
def disk(monkeypatch):
    class Disk:
        connected = "8:1"
        mounts = ""
        table = ENTRY

        def __init__(self):
            self.commands = []

        def command(self, action, target):
            assert target == TARGET
            self.commands.append(action)
            self.mounts = ACTIVE if action == "mount" else ""

    d = Disk()
    monkeypatch.setattr(usb, "fstab", lambda: d.table)
    monkeypatch.setattr(usb, "device_number", lambda path: d.connected)
    monkeypatch.setattr(usb, "mount_table", lambda: d.mounts)
    monkeypatch.setattr(usb, "mount_command", d.command)
    monkeypatch.setattr(usb, "mount_id", lambda fd: 45)
    return d


def test_insert_eject_and_insert_again(disk):
    volume = usb.Volume(TARGET)
    disk.connected = None
    assert not volume.poll() and not disk.commands
    disk.connected = "8:1"
    assert volume.poll() and volume.poll()
    assert disk.commands == ["mount"]
    volume.verify(5)
    token = volume.token
    volume.eject(token)
    assert not volume.poll() and not volume.token
    assert disk.commands == ["mount", "umount"]
    disk.connected = None
    assert not volume.poll()
    disk.connected = "8:1"
    assert volume.poll() and volume.token != token
    with pytest.raises(usb.Failure):
        volume.eject(token)
    assert disk.commands == ["mount", "umount", "mount"]


@pytest.mark.parametrize(
    "bad",
    [
        ACTIVE.replace("8:1", "8:2"),
        ACTIVE.replace("ro,", "rw,"),
        ACTIVE.replace("nodev,", ""),
        ACTIVE.replace("vfat", "ext4"),
        ACTIVE.replace(" / ", " /nested "),
        ACTIVE + "\n" + ACTIVE,
        ACTIVE + "\n" + ACTIVE.replace("45 ", "46 ").replace("/media/plus4", "/mnt/duplicate"),
    ],
)
def test_unexpected_mount_never_read_or_ejected(disk, bad):
    volume = usb.Volume(TARGET)
    disk.mounts = bad
    assert not volume.poll() and volume.state == "fault"
    assert not volume.token and not disk.commands
    with pytest.raises(OSError):
        volume.verify(5)


def test_preexisting_mount_belongs_to_operator(disk):
    disk.mounts = ACTIVE
    volume = usb.Volume(TARGET)
    assert volume.poll() and not volume.token
    with pytest.raises(usb.Failure):
        volume.eject(None)
    volume.close()
    assert not disk.commands


def test_changed_mount_id_even_on_same_device(disk, monkeypatch):
    volume = usb.Volume(TARGET)
    assert volume.poll()
    token = volume.token
    monkeypatch.setattr(usb, "mount_id", lambda fd: 57)
    with pytest.raises(OSError):
        volume.verify(5)
    disk.mounts = ACTIVE.replace("45 ", "57 ")
    with pytest.raises(usb.Failure):
        volume.eject(token)
    volume.close()
    assert disk.commands == ["mount"]


def test_lost_reply_does_not_repeat_mount(disk, monkeypatch):
    def timeout(action, target):
        disk.commands.append(action)
        raise OSError("timeout")

    monkeypatch.setattr(usb, "mount_command", timeout)
    volume = usb.Volume(TARGET)
    assert not volume.poll() and not volume.poll() and disk.commands == ["mount"]
    disk.mounts = ACTIVE
    assert volume.poll() and not volume.token
    volume.close()
    assert disk.commands == ["mount"]


def test_unplug_cleans_only_previous_mount(disk):
    volume = usb.Volume(TARGET)
    assert volume.poll()
    disk.connected = None
    assert not volume.poll()
    assert not disk.mounts and disk.commands == ["mount", "umount"]
    disk.connected = "8:1"
    assert volume.poll()
    volume.close()
    assert disk.commands == ["mount", "umount", "mount", "umount"]


def test_busy_or_missing_unmount_reply_never_loops(disk, monkeypatch):
    volume = usb.Volume(TARGET)
    assert volume.poll()

    def busy(action, target):
        disk.commands.append(action)
        raise OSError("busy")

    monkeypatch.setattr(usb, "mount_command", busy)
    disk.connected = None
    assert not volume.poll() and not volume.poll() and volume.state == "fault"
    volume.close()
    assert disk.commands == ["mount", "umount"]
    monkeypatch.setattr(usb, "mount_command", disk.command)
    volume.eject(volume.token)
    assert volume.state == "ejected" and not disk.mounts


def test_refuse_mount_flags_changed_while_browsing(disk):
    volume = usb.Volume(TARGET)
    assert volume.poll()
    disk.mounts = ACTIVE.replace("ro,", "rw,")
    with pytest.raises(OSError):
        volume.verify(5)
    volume.close()
    assert disk.commands == ["mount"]


def test_refuse_changed_fstab_or_mount_result(disk, monkeypatch):
    volume = usb.Volume(TARGET)
    disk.table = ENTRY.replace("ro,", "rw,")
    assert not volume.poll() and not disk.commands
    disk.table = ENTRY
    monkeypatch.setattr(usb, "mount_command", lambda a, p: None)
    assert not volume.poll() and volume.state == "fault"


@pytest.mark.parametrize("action", ["mount", "umount"])
def test_command_is_fixed_and_unprivileged(action, monkeypatch):
    commands = []
    monkeypatch.setattr(usb.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(usb.subprocess, "run", lambda *args, **kw: commands.append((args, kw)))
    with pytest.raises(OSError):
        usb.mount_command(action, TARGET)
    assert not commands
    monkeypatch.setattr(usb.os, "geteuid", lambda: 1001)
    usb.mount_command(action, TARGET)
    [(args, options)] = commands
    assert args == (["/usr/bin/" + action, "--", str(TARGET)],)
    assert options["timeout"] == 5 and options["check"] and not options.get("shell")
