"""Index trusted jobs from a folder or an explicitly configured Linux USB mount."""

import contextlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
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
READ_ONLY = {"ro", "nosuid", "nodev", "noexec"}


def fstab():
    path = Path("/etc/fstab")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise ValueError("Expected a protected system mount table")
    return path.read_text(encoding="utf8")


def partition(table, target):
    """Accept one fixed user-mountable USB partition with no path escapes."""
    rows = [line.partition("#")[0].split() for line in table.splitlines()]
    matches = [row for row in rows if len(row) > 1 and row[1] == str(target)]
    if len(matches) != 1 or len(matches[0]) != 6:
        raise ValueError("Expected one dedicated USB mount entry")
    source, _, kind, options, dump, fsck = matches[0]
    flags = set(options.split(","))
    fixed = READ_ONLY | {"noauto", "user"}
    if not (
        re.fullmatch(r"/dev/disk/by-id/usb-[a-zA-Z0-9._+:-]+-part[1-9][0-9]*", source)
        and sum(1 for row in rows if row and row[0] == source) == 1
        and kind in {"vfat", "exfat", "ext4"}
        and dump == fsck == "0"
        and fixed <= flags
        and (
            flags - fixed == {"noload"}
            if kind == "ext4"
            else all(
                re.fullmatch(r"(?:uid|gid|[udf]mask)=[0-9]+", option) for option in flags - fixed
            )
        )
    ):
        raise ValueError("Expected a read-only USB partition in fstab")
    return Path(source), kind


def device_number(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISBLK(info.st_mode) or not path.is_symlink():
        raise OSError("Expected a USB block device link")
    return f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"


def mount_table():
    return Path("/proc/self/mountinfo").read_text(encoding="utf8", errors="replace")


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii").splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise OSError("Missing mount identity")


def mount_command(action, target):
    if action not in ("mount", "umount") or os.geteuid() == 0:
        raise OSError("Expected an unprivileged service account")
    subprocess.run(
        ["/usr/bin/" + action, "--", str(target)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )


class Volume:
    """Own only an observed successful mount. A new insertion gets a new ticket."""

    def __init__(self, target):
        self.target = target
        self.device, self.kind = partition(fstab(), target)
        self.state = "absent"
        self.current = None
        self.token = None
        self.attempted = False
        self.failed_release = False

    def inspect(self, number):
        rows = [line.split() for line in mount_table().splitlines()]
        matches = [row for row in rows if len(row) > 4 and row[4] == str(self.target)]
        if not matches:
            if any(len(row) > 2 and row[2] == number for row in rows):
                raise ValueError("USB partition mounted elsewhere")
            return None
        (row,) = matches
        separator = row.index("-")
        if (
            separator < 6
            or len(row) < separator + 4
            or row[2] != number
            or row[3] != "/"
            or row[separator + 1] != self.kind
            or not READ_ONLY <= set(row[5].split(","))
            or sum(1 for entry in rows if len(entry) > 2 and entry[2] == number) != 1
        ):
            raise ValueError("Unexpected USB mount")
        return int(row[0]), number

    def check_config(self):
        if partition(fstab(), self.target) != (self.device, self.kind):
            raise ValueError("USB mount configuration changed")

    def poll(self):
        try:
            self.check_config()
            number = device_number(self.device)
            if not number:
                if self.token and self.inspect(self.current[1]) == self.current:
                    if self.failed_release:
                        self.state = "fault"
                        return False
                    self.eject(self.token)
                self.current = self.token = None
                self.attempted = False
                self.state = "absent"
                return False
            record = self.inspect(number)
            if not record:
                self.current = self.token = None
                if self.attempted:
                    if self.state != "ejected":
                        self.state = "fault"
                    return False
                self.attempted = True
                mount_command("mount", self.target)
                record = self.inspect(number)
                if not record or device_number(self.device) != number:
                    raise ValueError("USB mount not confirmed")
                self.token = secrets.token_hex(16)
                self.failed_release = False
            elif record != self.current:
                self.token = None
                self.attempted = True
            self.current = record
            self.state = "mounted"
            return True
        except (OSError, ValueError, subprocess.SubprocessError, Failure):
            self.state = "fault"
            return False

    def verify(self, fd):
        if (
            self.state != "mounted"
            or not self.current
            or mount_id(fd) != self.current[0]
            or device_number(self.device) != self.current[1]
        ):
            raise OSError("USB mount changed")
        try:
            if self.inspect(self.current[1]) != self.current:
                raise ValueError
        except ValueError:
            raise OSError("USB mount changed") from None

    def eject(self, token):
        if not token or self.token != token or not self.current:
            raise Failure(409, "Select a current bridge-owned USB mount")
        try:
            self.check_config()
            if self.inspect(self.current[1]) != self.current:
                raise ValueError("Mount changed")
            mount_command("umount", self.target)
            if self.inspect(self.current[1]) is not None:
                raise ValueError("Still mounted")
        except (ValueError, OSError, subprocess.SubprocessError):
            self.state = "fault"
            self.failed_release = True
            raise Failure(409, "USB unmount not confirmed") from None
        self.state = "ejected"
        self.token = self.current = None

    def close(self):
        if self.token and not self.failed_release:
            with contextlib.suppress(Failure):
                self.eject(self.token)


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
    def __init__(self, root, server, mount=None):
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
        self.volume = None
        self.lock = threading.Lock()
        if mount is not None:
            if (
                not server.control
                or not mount.is_absolute()
                or mount == Path("/")
                or mount.resolve() != mount
                or not mount.is_dir()
                or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(mount))
                or (mount != root and mount not in root.parents)
                or any(
                    p is not None and (p.resolve() == mount or mount in p.resolve().parents)
                    for p in (server.work, server.library.root, server.panel_diagnostics)
                )
            ):
                raise ValueError("Choose a dedicated USB mount containing the job directory")
            self.volume = Volume(mount)
        cache = Path(server.inbox.name) / "usb"
        cache.mkdir(mode=0o700)
        self.library = Library(cache)
        self.library.folder("gcodes/USB", True)
        self.rejected = {}
        self.versions = {}
        self.online = False
        self.skipped = 0

    def file_key(self, info):
        # Bind even an identical directory entry to the mount that supplied it.
        # A poll can observe a new mount before the old SQLite rows are cleared.
        return identity(info) + (self.volume.current if self.volume else None,)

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
                            result["/".join(path)] = self.file_key(info)
                    except (OSError, Failure):
                        self.skipped += 1

        with directory(self.root) as fd:
            if self.volume:
                self.volume.verify(fd)
            walk(fd, ["USB"], os.fstat(fd).st_dev)
        return result

    def open_file(self, name, expected):
        parts = name.split("/")
        validate_parts(parts)
        if not reserved(name) or len(parts) < 2:
            raise ValueError("Expected a media job")
        with directory(self.root.joinpath(*parts[1:-1])) as parent:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if (
                info.st_nlink != 1
                or not stat.S_ISREG(info.st_mode)
                or self.file_key(info) != expected
            ):
                raise ValueError("Media changed")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        source = os.fdopen(fd, "rb")
        try:
            if self.volume:
                self.volume.verify(fd)
            if self.file_key(os.fstat(fd)) != expected:
                raise ValueError("Media changed")
        except (ValueError, OSError):
            source.close()
            raise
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
                if self.volume:
                    self.volume.verify(source.fileno())
                if source.read(1) or self.file_key(os.fstat(source.fileno())) != expected:
                    raise ValueError("Media changed during import")
            return self.server.prepare_upload(self.library, name, path)[1]

    def refresh(self, stop=None):
        with self.lock:
            self._refresh(stop)

    def _refresh(self, stop=None, *, detached=False):
        self.skipped = 0
        ready = not detached and (not self.volume or self.volume.poll())
        try:
            entries = self.entries() if ready else {}
            self.online = ready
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
            if self.library.stored_size() >= MAX_CACHE:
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
            rows = [
                ("", details),
                *db.execute("SELECT plate,details FROM plates WHERE job=?", (revision,)),
            ]
            records = []
            for plate, raw in rows:
                images = list(
                    db.execute(
                        "SELECT width,height,image FROM all_previews WHERE job=? AND plate=? ORDER BY path",
                        (revision, plate),
                    )
                )
                records.append((plate, json.loads(raw), images))
        self.verify(name, revision)
        with contextlib.ExitStack() as stack:
            prepared = []
            for plate, fields, images in records:
                path = stack.enter_context(
                    self.library.select(name, mode, revision, plate=plate or None)
                )
                prepared.append((path, (fields, images)))
            self.verify(name, revision)
            primary, metadata = prepared[0]
            target.publish(dest, primary, mode, metadata, prepared[1:])
        return {"action": "create_file", "item": dict(self.server.item(dest), root="gcodes")}

    def request(self, method, path, params):
        if not self.volume:
            raise Failure(403, "Managed USB disabled")
        if not self.lock.acquire(blocking=False):
            raise Failure(409, "USB scan in progress")
        try:
            if method == "POST" and path == "/machine/usb/eject" and set(params) == {"token"}:
                try:
                    self.volume.eject(params["token"])
                finally:
                    if self.volume.state in ("fault", "ejected"):
                        self._refresh(detached=True)
            elif method == "POST" and path == "/machine/usb/mount" and not params:
                self.volume.attempted = False
                self._refresh()
                if self.volume.state != "mounted":
                    raise Failure(409, "USB mount not confirmed")
            elif method != "GET" or path != "/machine/usb/status" or params:
                raise Failure(400, "Invalid USB request")
            return {"state": self.volume.state, "online": self.online, "token": self.volume.token}
        finally:
            self.lock.release()

    def monitor(self, stop):
        while not stop.is_set():
            try:
                self.refresh(stop)
            except (OSError, sqlite3.Error, Failure):
                self.online = False
            if stop.wait(3):
                return
