"""Install and recover independent host ZIPs in a private, inactive Linux release tree."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .. import remote_agent as agent
    from . import updates
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import remote_agent as agent
    import updates


def check(ok, message):
    if not ok:
        raise ValueError(message)


def version(value):
    check(
        isinstance(value, str) and re.fullmatch(r"0\.1\.0-alpha\.[1-9][0-9]{0,2}", value),
        "Expected a host alpha version",
    )
    check(int(value.rsplit(".", 1)[1]) >= 16, "Release predates the host ZIP format")
    return value


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def source(path):
    return open(
        path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    )


def members(archive, label):
    if label != "0.1.0-alpha.16":
        return agent.members(archive, label)
    # The original inactive ZIP predates the three replay dictionaries and
    # trial code. Its layout is for this store only, never for live handover.
    entries = archive.infolist()
    check(
        len(entries) <= 12000 and sum(e.file_size for e in entries) <= agent.MAX_EXPANDED,
        "Oversized archive",
    )
    names = set()
    for entry in entries:
        name = entry.filename
        check(
            name not in names
            and entry.orig_filename == name
            and "\\" not in name
            and name.isprintable()
            and not {".", "..", ""}.intersection(name.split("/"))
            and (
                name == "release.json"
                or name.startswith(("recipe/", "host/klipper/", "runtime/usr/"))
            )
            and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG),
            "Unsafe legacy member",
        )
        names.add(name)
    required = agent.EXECUTABLES | {
        "host/klipper/klippy/klippy.py",
        agent.HELPER,
        "host/klipper/LICENSE",
        "recipe/unofficial/stack.py",
        "recipe/LICENSE",
        "recipe/NOTICE",
        "release.json",
    }
    check(
        required <= names
        and json.loads(archive.read("release.json"), object_pairs_hook=updates.unique)
        == {"version": label, "architecture": "arm64", "scope": "retained-controllers-inactive"},
        "Invalid inactive host release",
    )
    return names


def copy_archive(src, dst, digest):
    actual = hashlib.sha256()
    check(stat.S_ISREG(os.fstat(src.fileno()).st_mode), "Expected regular ZIP")
    while True:
        chunk = src.read(1024**2)
        if not chunk:
            break
        check(dst.tell() + len(chunk) <= agent.MAX_BYTES, "Host ZIP too large")
        actual.update(chunk)
        dst.write(chunk)
    check(actual.hexdigest() == digest, "Host ZIP digest mismatch")


class Store:
    def __init__(self, root):
        check(os.name == "posix" and root.is_absolute(), "Use an absolute private Linux directory")
        agent.private_dir(root)
        self.root = root
        self.path = root / "versions.json"

    @contextmanager
    def locked(self):
        import fcntl

        agent.private_dir(self.root)
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Host store busy") from None
            yield
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            zlib.error,
            EOFError,
            NotImplementedError,
        ) as exc:
            raise ValueError("Invalid host archive") from exc
        finally:
            os.close(fd)

    def inventory(self):
        data = updates.read(self.path)
        check(set(data) == {"system"}, "Expected only the independent host")
        for label in data["system"].values():
            if label is not None:
                version(label)
        return data

    def publish(self, current, target, previous):
        data = {
            "system": {"version": current, "remote_version": target, "rollback_version": previous}
        }
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            path = Path(tmp) / "inventory"
            path.write_bytes(json.dumps(data, sort_keys=True).encode())
            path.chmod(0o600)
            sync(path)
            os.replace(path, self.path)
            sync(self.root)

    def save(self, label, bundle, digest):
        check(re.fullmatch("[a-f0-9]{64}", digest), "Expected a trusted SHA-256")
        dest = self.root / label
        if os.path.lexists(dest):
            check(self.digest(label) == digest, "Release label already used for another ZIP")
            with self.verified_zip(label):
                return
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            candidate = Path(tmp) / "release"
            candidate.mkdir(mode=0o700)
            archive = candidate / "host.zip"
            with source(bundle) as src, archive.open("xb") as dst:
                copy_archive(src, dst, digest)
            with zipfile.ZipFile(archive) as z:
                members(z, label)
            checksum = candidate / "sha256"
            checksum.write_text(digest, encoding="ascii")
            for item in (archive, checksum):
                item.chmod(0o600)
                sync(item)
            sync(candidate)
            candidate.rename(dest)
            sync(self.root)

    def digest(self, label):
        folder = self.root / version(label)
        agent.private_dir(folder)
        with source(folder / "sha256") as src:
            check(stat.S_ISREG(os.fstat(src.fileno()).st_mode), "Invalid digest file")
            digest = src.read(65).decode("ascii")
        check(re.fullmatch("[a-f0-9]{64}", digest), "Missing release digest")
        return digest

    @contextmanager
    def verified_zip(self, label):
        digest = self.digest(label)
        with tempfile.TemporaryFile(dir=self.root) as tmp:
            with source(self.root / label / "host.zip") as src:
                copy_archive(src, tmp, digest)
            with zipfile.ZipFile(tmp) as archive:
                yield archive, members(archive, label)

    def stage(self, label, verify=False):
        parent = self.root / ".plus4-unofficial"
        if not verify:
            parent.mkdir(mode=0o700, exist_ok=True)
        agent.private_dir(parent)
        tree = parent / label
        with self.verified_zip(label) as (archive, names):
            if verify or os.path.lexists(tree):
                agent.verify_tree(tree, archive, names)
                return
            with tempfile.TemporaryDirectory(dir=parent) as tmp:
                candidate = Path(tmp) / "tree"
                candidate.mkdir(mode=0o700)
                for name in sorted(names):
                    target = candidate / name
                    for folder in reversed(Path(name).parents):
                        (candidate / folder).mkdir(mode=0o700, exist_ok=True)
                    with target.open("xb") as out, archive.open(name) as src:
                        shutil.copyfileobj(src, out)
                    target.chmod(agent.mode(name))
                    if name.startswith("host/klipper/klippy/"):
                        stamp = 946684802 if name == agent.HELPER else 946684800
                        os.utime(target, (stamp, stamp))
                    sync(target)
                agent.verify_tree(candidate, archive, names)
                for folder, _, _ in os.walk(candidate, topdown=False):
                    sync(folder)
                check(not os.path.lexists(tree), "Concurrent host installation")
                candidate.rename(tree)
                sync(parent)
                sync(self.root)

    def prepare(self, label, bundle, digest, *, initial=False):
        version(label)
        with self.locked():
            if initial:
                check(not os.path.lexists(self.path), "Store already initialised")
            else:
                row = self.inventory()["system"]
                self.stage(row["version"], verify=True)
            self.save(label, bundle, digest)
            if initial:
                self.stage(label)
                self.publish(label, label, None)
            else:
                self.publish(row["version"], label, row["rollback_version"])

    @contextmanager
    def install(self, unit, expected):
        with self.locked():
            check(
                unit
                in (
                    "plus4-update-system.service",
                    "plus4-update-full.service",
                    "plus4-recover-system.service",
                ),
                "Unknown host operation",
            )
            check(self.inventory() == expected, "Update selection changed")
            row = expected["system"]
            recover = unit == "plus4-recover-system.service"
            target = version(row["rollback_version" if recover else "remote_version"])
            self.stage(row["version"], verify=True)
            self.stage(target)
            check(self.inventory() == expected, "Update selection changed")
            self.publish(target, row["remote_version"], row["version"])
            yield


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "offer"))
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    store = Store(args.store)
    store.prepare(args.version, args.bundle, args.sha256, initial=args.action == "init")
    print(json.dumps(store.inventory()))
