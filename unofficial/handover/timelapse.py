"""Attended Plus4 timelapse recorder. No printer commands or external URLs."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path

if __package__:
    from . import run_log
    from .job_library import Failure
else:
    import run_log
    from job_library import Failure

RESERVE = 256 * 1024**2
MAX_IMAGES = 6000
DEFAULTS = {
    "enabled": True,
    "mode": "layermacro",
    "hyperlapse_cycle": 30,
    "autorender": True,
    "output_framerate": 30,
    "variable_fps": False,
    "targetlength": 10,
    "variable_fps_min": 5,
    "variable_fps_max": 60,
    "duplicatelastframe": 5,
    "rotation": 0,
    "flip_x": False,
    "flip_y": False,
    "previewimage": True,
    "constant_rate_factor": 23,
    "saveframes": False,
}
MOVIE = re.compile(r"[0-9a-f]{32}\.(?:mp4|zip|jpg)")
FRAME = re.compile(r"[0-9a-f]{32}/[0-9]{6}\.jpg")


def atomic(path, data):
    with tempfile.TemporaryDirectory(prefix=".incomplete-", dir=path.parent) as tmp:
        source = Path(tmp) / "data"
        source.write_bytes(data)
        source.replace(path)


def checked(values, current=None):
    result = (current or DEFAULTS).copy()
    for name, value in values.items():
        if name not in DEFAULTS:
            raise ValueError("Unsupported setting")
        if type(DEFAULTS[name]) is bool:
            if value in ("true", "false", "True", "False"):
                value = value.lower() == "true"
            if type(value) is not bool:
                raise ValueError("Expected a switch")
        elif name == "mode":
            if value not in ("layermacro", "hyperlapse"):
                raise ValueError("Expected layer or timed capture")
        else:
            if isinstance(value, str) and value.isascii() and value.isdecimal():
                value = int(value)
            limits = {
                "hyperlapse_cycle": (1, 3600),
                "output_framerate": (1, 60),
                "targetlength": (1, 3600),
                "duplicatelastframe": (0, 300),
                "variable_fps_min": (1, 60),
                "variable_fps_max": (1, 60),
                "rotation": (0, 270),
                "constant_rate_factor": (1, 51),
            }
            low, high = limits[name]
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid encoding or capture parameter")
        result[name] = value
    if result["variable_fps_min"] > result["variable_fps_max"] or result["rotation"] % 90:
        raise ValueError("Invalid frame rate range or rotation")
    return result


def rate(settings, frames):
    if not settings["variable_fps"]:
        return settings["output_framerate"]
    return max(
        settings["variable_fps_min"],
        min(settings["variable_fps_max"], frames // settings["targetlength"]),
    )


def orientation(settings):
    # Match the 2.1.3 renderer's precedence for combined camera settings.
    angle = settings["rotation"]
    if angle:
        return {
            90: ["transpose=clock_flip" if settings["flip_y"] else "transpose=clock"],
            180: ["hflip", "vflip"],
            270: ["transpose=cclock"],
        }[angle]
    return [op for axis, op in (("flip_x", "hflip"), ("flip_y", "vflip")) if settings[axis]]


def key(status):
    return recording_id(status["plus4_handover"]["instance"], status["print_stats"]["filename"])


def recording_id(instance, name):
    if not name or not instance:
        return None
    return hashlib.sha256((instance + "\0" + name).encode()).hexdigest()[:32]


def markers(status):
    stats = status["print_stats"]
    signal = status["plus4_handover"].get("timelapse", {})
    marker = signal.get("frame", 0) if signal.get("filename") == stats["filename"] else 0
    layer = (stats.get("info") or {}).get("current_layer") or 0
    return marker, layer


class Recorder:
    def __init__(self, root, camera, notify=None):
        if not camera or os.name != "posix":
            raise ValueError("Timelapse needs a configured camera on Linux")
        import fcntl

        if (
            not root.is_absolute()
            or root.resolve() != root
            or not root.is_dir()
            or root.stat().st_uid != os.geteuid()
            or root.stat().st_mode & 0o077
        ):
            raise ValueError("Use a dedicated private timelapse directory")
        self.root = root
        self.camera = camera
        self.notify = notify or (lambda detail: None)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.error = None
        self.last_capture = None
        self.stamp = 0
        self.active = False
        self.settings = DEFAULTS.copy()
        self.data = {"name": None, "count": 0, "marker": 0, "layer": 0, "ended": False}
        self.fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for item in root.iterdir():
                if item.is_symlink() or not (
                    (item.name in ("settings.json", "latest.json") or MOVIE.fullmatch(item.name))
                    and item.is_file()
                    or re.fullmatch(r"[0-9a-f]{32}|\.incomplete-[a-z0-9_]+", item.name)
                    and item.is_dir()
                ):
                    raise ValueError("Expected a dedicated timelapse directory")
            if (root / "settings.json").exists():
                self.settings = checked(json.loads((root / "settings.json").read_bytes()))
            if (root / "latest.json").exists():
                data = json.loads((root / "latest.json").read_bytes())
                if (
                    set(data) != set(self.data)
                    or not re.fullmatch("[0-9a-f]{32}", data["name"])
                    or any(
                        type(data[k]) is not int or data[k] < 0
                        for k in ("count", "layer", "marker")
                    )
                    or not (root / data["name"]).is_dir()
                    or data["count"] > MAX_IMAGES
                    or type(data["ended"]) is not bool
                ):
                    raise ValueError("Invalid recording index")
                self.data = data
                self.active = not data["ended"]
        except Exception:
            os.close(self.fd)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stop.set()
        if self.worker:
            self.worker.join()
        os.close(self.fd)

    def configure(self, values):
        with self.lock:
            settings = checked(values, self.settings)
            atomic(self.root / "settings.json", json.dumps(settings).encode())
            self.settings = settings
            return settings

    def info(self):
        with self.lock:
            name, count = self.data["name"], self.data["count"]
            return {
                "framecount": count,
                "lastframefile": f"{name}/{count:06d}.jpg" if count else "",
                "rendering": bool(self.worker and self.worker.is_alive()),
                "error": self.error,
            }

    def _save(self, data):
        atomic(self.root / "latest.json", json.dumps(data).encode())
        self.data = data

    def observe(self, status, refresh, *, now=None):
        """Only the monitor thread calls this. Never hold a lock waiting for the camera."""
        stats = status["print_stats"]
        state = stats["state"]
        now = time.monotonic() if now is None else now
        name = key(status)
        with self.lock:
            if self.stop.is_set():
                return
            if self.active and (name != self.data["name"] or state not in ("printing", "paused")):
                # A bridge outage may hide the final SD state or a clear.
                # Never infer success from an idle or replacement printer.
                if name == self.data["name"]:
                    completed = state == "complete"
                else:
                    rows = list(run_log.decode(status.get("plus4_run_log", {}).get("recent", [])))
                    completed = any(
                        row.outcome == "completed"
                        and recording_id(row.instance, row.source) == self.data["name"]
                        for row in rows
                    )
                self._save(dict(self.data, ended=True))
                self.active = False
                if (
                    completed
                    and self.data["count"]
                    and self.settings["enabled"]
                    and self.settings["autorender"]
                ):
                    self.export("render")
            if (
                not name
                or state != "printing"
                or status["webhooks"]["state"] != "ready"
                or not self.settings["enabled"]
            ):
                return
            if name != self.data["name"]:
                directory = self.root / name
                directory.mkdir(mode=0o700, exist_ok=True)
                if directory.is_symlink() or any(directory.iterdir()):
                    raise ValueError("Recording already exists")
                self._save({"name": name, "count": 0, "marker": 0, "layer": 0, "ended": False})
                self.active = True
                self.last_capture = None
                self.error = None
            data = self.data
            if data["ended"]:
                return
            marker, layer = markers(status)
            if self.settings["mode"] == "hyperlapse":
                if (
                    self.last_capture is not None
                    and now - self.last_capture < self.settings["hyperlapse_cycle"]
                ):
                    return
            elif marker:
                if marker <= data["marker"]:
                    return
                if data["marker"] == 0 and layer and layer == data["layer"]:
                    # The layer counter arrived one poll before its first marker.
                    self._save(dict(data, marker=marker))
                    return
            elif layer <= data["layer"]:
                return
            if (
                data["count"] >= MAX_IMAGES
                or shutil.disk_usage(self.root).free < RESERVE + 4 * 1024**2
            ):
                self.error = "Capture limit or insufficient storage"
                return
            settings = self.settings
        try:
            stamp, image = self.camera.frame(self.stamp)
        except (Failure, OSError, ValueError, RuntimeError):
            self.notify({"action": "newframe", "status": "error"})
            raise
        current = refresh()
        with self.lock:
            if (
                settings is not self.settings
                or self.stop.is_set()
                or key(current) != name
                or current["print_stats"]["state"] != "printing"
                or current["webhooks"]["state"] != "ready"
                or (settings["mode"] == "layermacro" and markers(current) != (marker, layer))
            ):
                return
            number = data["count"] + 1
            atomic(self.root / name / f"{number:06d}.jpg", image)
            self._save(dict(data, count=number, layer=layer, marker=marker))
            self.last_capture = now
            self.stamp = stamp
            self.error = None
            self.notify(
                {
                    "action": "newframe",
                    "status": "success",
                    "frame": str(number),
                    "framefile": self.info()["lastframefile"],
                }
            )

    @staticmethod
    def root_info(root, writable):
        permissions = "rw" if writable and root == "timelapse" else "r"
        return {"name": root, "path": "/" + root, "permissions": permissions}

    def _folders(self):
        for path in sorted(self.root.iterdir()):
            if re.fullmatch("[0-9a-f]{32}", path.name) and path.is_dir() and not path.is_symlink():
                yield path

    def files(self, root="timelapse", writable=True, folder=None):
        if root == "timelapse":
            paths = self.root.iterdir()
            pattern = MOVIE
        else:
            folders = [folder] if folder else self._folders()
            paths = (path for directory in folders for path in directory.iterdir())
            pattern = FRAME
        permissions = self.root_info(root, writable)["permissions"]
        result = []
        for path in sorted(paths):
            name = path.relative_to(self.root).as_posix()
            if pattern.fullmatch(name) and not path.is_symlink() and path.is_file():
                stat = path.stat()
                result.append(
                    {
                        "path": name,
                        "size": stat.st_size,
                        "modified": stat.st_mtime,
                        "permissions": permissions,
                    }
                )
        return result

    def directory(self, path, writable):
        root, slash, label = path.partition("/")
        dirs = []
        if root == "timelapse_frames" and not slash:
            dirs = [
                {"dirname": d.name, "modified": d.stat().st_mtime, "size": 0, "permissions": "r"}
                for d in self._folders()
            ]
            files = []
        else:
            folder = None
            if slash:
                if root != "timelapse_frames" or not re.fullmatch("[0-9a-f]{32}", label):
                    raise Failure(404, "Unknown directory")
                folder = self.root / label
                if folder.is_symlink() or not folder.is_dir():
                    raise Failure(404, "Unknown directory")
            files = self.files(root, writable, folder)
            for entry in files:
                entry["filename"] = Path(entry.pop("path")).name
        return {
            "dirs": dirs,
            "files": files,
            "disk_usage": shutil.disk_usage(self.root)._asdict(),
            "root_info": self.root_info(root, writable),
        }

    def path(self, root, name):
        pattern = {"timelapse": MOVIE, "timelapse_frames": FRAME}.get(root)
        if not pattern or not pattern.fullmatch(name):
            raise Failure(404, "Unknown recording")
        path = self.root / name
        if not path.is_file() or path.resolve() != path:
            raise Failure(404, "Unknown recording")
        return path

    def export(self, action):
        with self.lock:
            if (
                self.active
                or not self.data["count"]
                or self.info()["rendering"]
                or self.stop.is_set()
            ):
                raise Failure(409, "Need a finished recording and idle encoder")
            name = self.data["name"]
            count = self.data["count"]
            self.error = None
            self.worker = threading.Thread(
                target=self._export,
                args=(name, count, action, self.settings),
                name="plus4-render",
                daemon=True,
            )
            self.worker.start()
        return "ok"

    def _export(self, name, count, action, settings):
        result = {"action": action}
        try:
            inputs = [
                self.path("timelapse_frames", f"{name}/{i:06d}.jpg") for i in range(1, count + 1)
            ]
            if shutil.disk_usage(self.root).free < RESERVE + sum(p.stat().st_size for p in inputs):
                raise ValueError("Insufficient space")
            with tempfile.TemporaryDirectory(prefix=".incomplete-", dir=self.root) as tmp:
                if action == "render":
                    self._render(name, count, settings, tmp, result)
                if action == "saveframes" or settings["saveframes"]:
                    archive = Path(tmp) / (name + ".zip")
                    with zipfile.ZipFile(archive, "x") as stream:
                        for source in inputs:
                            if self.stop.is_set() or shutil.disk_usage(self.root).free < RESERVE:
                                raise ValueError("Stopped")
                            stream.write(source, source.name)
                    archive.replace(self.root / archive.name)
                    result["zipfile"] = archive.name
            self.notify(dict(result, status="success"))
        except (Failure, OSError, ValueError, zipfile.LargeZipFile):
            with self.lock:
                self.error = "Export failed. Check FFmpeg, storage and saved frames."
                self.notify(dict(result, status="error", msg=self.error))

    def _render(self, name, count, settings, tmp, result):
        output = Path(tmp) / (name + ".mp4")
        extra = settings["duplicatelastframe"]
        frames = count + extra
        fps = rate(settings, frames)
        result["framecount"] = str(frames)
        self.notify(
            dict(
                result,
                status="started",
                settings={
                    "framerate": fps,
                    "crf": settings["constant_rate_factor"],
                    "pixelformat": "yuv420p",
                },
            )
        )
        transforms = orientation(settings)
        filters = [f"trim=end_frame={count}", *transforms]
        if extra:
            filters.append(f"tpad=stop_mode=clone:stop={extra}")
        command = [
            "nice",
            "-n",
            "15",
            "ffmpeg",
            "-nostdin",
            "-progress",
            "pipe:1",
            "-v",
            "error",
            "-xerror",
            "-threads",
            "1",
            "-framerate",
            str(fps),
            "-start_number",
            "1",
            "-i",
            "%06d.jpg",
            "-vf",
            ",".join(filters),
            "-frames:v",
            str(frames),
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            str(settings["constant_rate_factor"]),
            "-movflags",
            "+faststart",
            str(output),
        ]
        if settings["previewimage"]:
            preview = Path(tmp) / (name + ".jpg")
            command.extend(
                [
                    "-map",
                    "0:v:0",
                    "-vf",
                    ",".join([f"trim=start_frame={count - 1}", *transforms]),
                    "-frames:v",
                    "1",
                    "-threads",
                    "1",
                    "-c:v",
                    "mjpeg",
                    "-update",
                    "1",
                    str(preview),
                ]
            )
        self._encode(command, self.root / name, frames, output)
        if settings["previewimage"]:
            if not preview.stat().st_size:
                raise ValueError("Missing movie preview")
            preview.replace(self.root / preview.name)
            result["previewimage"] = preview.name
        output.replace(self.root / output.name)
        result.update(filename=output.name, msg="Movie ready")

    def _encode(self, command, folder, frames, output):
        with subprocess.Popen(
            command, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as proc:
            deadline = time.monotonic() + 3600
            progress = 0
            try:
                # Never wait for encoder output before checking stop and disk space.
                os.set_blocking(proc.stdout.fileno(), False)
                while True:
                    running = proc.poll() is None
                    stats = proc.stdout.read(65536) or b""
                    for value in re.findall(rb"(?m)^frame= *([0-9]{1,8})\r?$", stats):
                        percent = min(100, 100 * int(value) // frames)
                        if percent > progress:
                            self.notify(
                                {"action": "render", "status": "running", "progress": percent}
                            )
                            progress = percent
                    if not running:
                        break
                    if (
                        self.stop.wait(0.25)
                        or time.monotonic() > deadline
                        or shutil.disk_usage(self.root).free < RESERVE
                    ):
                        raise ValueError("Stopped")
                if proc.returncode or not output.stat().st_size:
                    raise ValueError("Encoding failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
