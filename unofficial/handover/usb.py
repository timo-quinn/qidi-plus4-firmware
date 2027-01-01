"""Index an operator-selected folder of trusted jobs on already mounted Linux media."""

import contextlib
import json
import os
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
import zlib
from collections import Counter
from pathlib import Path

if __package__:
    from . import run_log
    from .job_library import MAX_JOB, RESERVE, Failure, Library, validate_parts
else:
    import run_log
    from job_library import MAX_JOB, RESERVE, Failure, Library, validate_parts


MAX_CACHE = 512 * 1024**2


def reserved(name):
    return isinstance(name, str) and (name == "USB" or name.startswith("USB/"))


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextlib.contextmanager
def directory(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def mounted(fd):
    # Refuse to write to the underlying host directory if media is absent.
    return os.fstat(fd).st_dev != os.stat("..", dir_fd=fd).st_dev


def diagnostics(server):
    status = server.snapshot(history=True)["status"]
    state = status["print_stats"]["state"]
    if state not in ("standby", "complete", "cancelled") or status["webhooks"]["state"] != "ready":
        raise ValueError("Printer is no longer idle")
    log = status.get("plus4_run_log") or {}
    seen = Counter(row.outcome for row in run_log.decode(log.get("recent", [])))
    temps = {}
    for name in (
        "extruder",
        "heater_bed",
        "heater_generic chamber",
        "temperature_sensor chamber_probe",
    ):
        value = status.get(name, {}).get("temperature")
        if type(value) in (int, float) and -100 <= value <= 1000:
            temps[name] = value
    stats = server.host.stats(server.events.count())
    # Project only fixed keys and numeric values. No raw logs or filenames.
    return {
        "format": "plus4-diagnostics-v1",
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "uptime_s": stats["system_uptime"],
        "print_state": state,
        "temperatures": temps,
        "outcomes": dict(seen),
        "storage_ready": log.get("storage") == "ready",
        "mqtt": ("online" if server.broker.online else "offline") if server.broker else "disabled",
        "recording_enabled": bool(server.recorder and server.recorder.settings["enabled"]),
        "box_online": status.get("plus4_box box1", {}).get("online") is True,
        "active_notices": [e["title"] for e in server.announcements.entries()],
        "network_counters": list(stats.get("network", {}).values()),
    }


def write_diagnostics(fd, content):
    name = "plus4-" + secrets.token_hex(12) + ".json"
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(out, "wb") as f:
        f.write(json.dumps(content, allow_nan=False, indent=2).encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())
    os.fsync(fd)


def export_diagnostics(server):
    path = server.panel_diagnostics
    with directory(path) as root:
        if not mounted(root):
            raise ValueError("Missing diagnostic mount")
        content = diagnostics(server)
        try:
            os.mkdir("QD_Log", 0o700, dir_fd=root)
        except FileExistsError:
            pass
        fd = os.open("QD_Log", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            if os.fstat(fd).st_dev != os.fstat(root).st_dev:
                raise ValueError("Unexpected log mount")
            write_diagnostics(fd, content)
            os.fsync(root)
            with directory(path) as current:
                if not os.path.samestat(os.fstat(root), os.fstat(current)) or not mounted(current):
                    raise ValueError("Diagnostic mount changed")
        finally:
            os.close(fd)


class Media:
    def __init__(self, root, server):
        if (
            os.name != "posix"
            or not root.is_absolute()
            or root == Path("/")
            or root.resolve() != root
            or server.work.resolve() == root
            or root in server.work.resolve().parents
        ):
            raise ValueError("Choose an absolute dedicated USB job directory")
        if root.exists() and not root.is_dir():
            raise ValueError("USB source must be a directory")
        if any(
            item["dirname"] == "USB" for item in server.library.directory("gcodes", False)["dirs"]
        ):
            raise ValueError("Move the local USB folder before enabling media access")
        self.root = root
        self.server = server
        cache = Path(server.inbox.name) / "usb"
        cache.mkdir(mode=0o700)
        self.library = Library(cache)
        self.library.folder("gcodes/USB", True)
        self.rejected = {}
        self.versions = {}
        self.online = False
        self.skipped = 0

    def entries(self):
        result = {}
        remaining = 4096

        def walk(fd, parts, device):
            nonlocal remaining
            with os.scandir(fd) as listing:
                for item in listing:
                    remaining -= 1
                    if remaining < 0 or len(result) >= 256:
                        self.skipped += 1
                        return
                    path = parts + [item.name]
                    if item.name.startswith("."):
                        continue
                    try:
                        validate_parts(path)
                        info = item.stat(follow_symlinks=False)
                        if info.st_dev != device:
                            continue
                        if stat.S_ISDIR(info.st_mode) and len(path) < 16:
                            sub = os.open(
                                item.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                            )
                            try:
                                if os.fstat(sub).st_dev == device:
                                    walk(sub, path, device)
                            finally:
                                os.close(sub)
                        elif (
                            stat.S_ISREG(info.st_mode)
                            and info.st_nlink == 1
                            and 0 < info.st_size <= MAX_JOB
                            and item.name.lower().endswith((".gcode", ".3mf"))
                        ):
                            result["/".join(path)] = identity(info)
                    except (OSError, Failure):
                        self.skipped += 1

        with directory(self.root) as fd:
            walk(fd, ["USB"], os.fstat(fd).st_dev)
        return result

    def open_file(self, name, expected):
        parts = name.split("/")
        validate_parts(parts)
        if not reserved(name) or len(parts) < 2:
            raise ValueError("Expected a media job")
        with directory(self.root.joinpath(*parts[1:-1])) as parent:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode) or identity(info) != expected:
                raise ValueError("Media changed")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        source = os.fdopen(fd, "rb")
        if identity(os.fstat(fd)) != expected:
            source.close()
            raise ValueError("Media changed")
        return source

    def verify(self, name, revision):
        entry = self.versions.get(name)
        if entry and entry[0] == revision:
            try:
                with self.open_file(name, entry[1]):
                    return
            except (OSError, ValueError):
                pass
        raise Failure(409, "USB job changed or media removed")

    def index(self, name, expected):
        size = expected[2]
        if shutil.disk_usage(self.library.root).free < size * 2 + RESERVE:
            raise Failure(507, "Insufficient media cache space")
        with tempfile.TemporaryDirectory(dir=self.library.root) as tmp:
            path = Path(tmp) / "selected.gcode"
            with self.open_file(name, expected) as source, path.open("xb") as target:
                left = size
                while left:
                    chunk = source.read(min(left, 256 * 1024))
                    if not chunk:
                        raise ValueError("Incomplete media job")
                    target.write(chunk)
                    left -= len(chunk)
                if source.read(1) or identity(os.fstat(source.fileno())) != expected:
                    raise ValueError("Media changed during import")
            details = None
            if name.lower().endswith(".3mf"):
                plate = path.with_name("plate.gcode")
                details = self.server.extract_plate(path, "1", plate, details=True)
                path = plate
            return self.server.prepare_upload(self.library, name, path, details=details)[1]

    def refresh(self, stop=None):
        self.skipped = 0
        try:
            entries = self.entries()
            self.online = True
        except OSError:
            entries = {}
            self.online = False
        for name, (_, key) in list(self.versions.items()):
            if entries.get(name) != key:
                self.library.delete(name)
                del self.versions[name]
                self.server.events.publish(
                    "notify_filelist_changed",
                    {
                        "action": "delete_file",
                        "item": {
                            "root": "gcodes",
                            "path": name,
                            "modified": 0,
                            "size": 0,
                            "permissions": "",
                        },
                    },
                )
        self.rejected = {
            name: key for name, key in self.rejected.items() if entries.get(name) == key
        }
        for name, key in entries.items():
            if name in self.rejected:
                self.skipped += 1
                continue
            if self.server.closing.is_set() or (stop is not None and stop.is_set()):
                return
            if name in self.versions:
                continue
            if sum(item["size"] for item in self.library.items(False).values()) >= MAX_CACHE:
                self.skipped += 1
                continue
            try:
                revision = self.index(name, key)
                self.versions[name] = (revision, key)
                item = self.library.items(False)[name]
                self.server.events.publish(
                    "notify_filelist_changed",
                    {"action": "create_file", "item": dict(item, root="gcodes")},
                )
            except (ValueError, zipfile.BadZipFile, zlib.error, EOFError):
                self.rejected[name] = key
                self.skipped += 1
            except Failure as exc:
                if exc.status == 400:
                    self.rejected[name] = key
                self.skipped += 1
            except (OSError, RuntimeError):
                self.skipped += 1

    def directory(self, path, extended):
        if not self.online:
            raise Failure(404, "Media unavailable")
        return self.library.directory(path, False, extended)

    def copy(self, name, dest):
        target = self.server.library
        if not dest:
            dest = name.rsplit("/", 1)[-1]
        self.server.writable(dest)
        if not dest.lower().endswith((".3mf", ".gcode")) or dest.lower().endswith(
            ".3mf"
        ) != name.lower().endswith(".3mf"):
            raise Failure(400, "Expected a matching job suffix")
        if dest in target.items(True):
            raise Failure(409, "Destination exists")
        with self.library.connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT id,mode,details FROM jobs WHERE name=?", (name,)).fetchone()
            if not row:
                raise Failure(404, "Unknown USB job")
            revision, mode, details = row
            images = list(
                db.execute(
                    "SELECT width,height,image FROM previews WHERE job=? ORDER BY path", (revision,)
                )
            )
        self.verify(name, revision)
        with self.library.select(name, mode, revision) as path:
            target.publish(dest, path, mode, (json.loads(details), images))
        return {"action": "create_file", "item": dict(self.server.item(dest), root="gcodes")}

    def monitor(self, stop):
        while not stop.is_set():
            try:
                self.refresh(stop)
            except (OSError, sqlite3.Error, Failure):
                self.online = False
            if stop.wait(3):
                return
