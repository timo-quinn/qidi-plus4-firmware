"""Read a local Plus4 MJPEG source on demand, independently of Klippy."""

import base64
import http.client
import os
import re
import secrets
import select
import subprocess
import threading
import time

if __package__:
    from .job_library import Failure
else:
    from job_library import Failure

MAX_FRAME = 4 * 1024 * 1024
FPS = 10
INFO = {
    "name": "Plus4",
    "location": "printer",
    "service": "mjpegstreamer",
    "enabled": True,
    "icon": "mdiWebcam",
    "target_fps": FPS,
    "target_fps_idle": 2,
    "stream_url": "/webcam/?action=stream",
    "snapshot_url": "/webcam/?action=snapshot",
    "flip_horizontal": False,
    "flip_vertical": False,
    "rotation": 0,
    "aspect_ratio": "16:9",
    "extra_data": {},
    "source": "config",
    "uid": "d7dafc6b-d11c-4562-a272-4fe4da905ec1",
}


class Tickets:
    """Short-lived credentials for clients that cannot set an image header."""

    def __init__(self):
        self.lock = threading.Lock()
        self.live = {}

    def issue(self):
        with self.lock:
            now = time.monotonic()
            self.live = {k: v for k, v in self.live.items() if v > now}
            if len(self.live) >= 32:
                raise Failure(429, "Too many outstanding tickets")
            token = base64.b32encode(secrets.token_bytes(20)).decode()
            self.live[token] = now + 5
            return token

    def consume(self, key):
        with self.lock:
            return self.live.pop(key, -1) > time.monotonic()


def snapshots(stop):
    """Fixed loopback mjpg-streamer endpoint. Never follow redirects."""
    while not stop.is_set():
        client = http.client.HTTPConnection("127.0.0.1", 8080, timeout=2)
        try:
            client.request("GET", "/?action=snapshot")
            response = client.getresponse()
            if response.status != 200 or response.headers.get_content_type() != "image/jpeg":
                raise ValueError("No JPEG from local camera")
            yield response.read(MAX_FRAME + 1)
        finally:
            client.close()
        stop.wait(1 / FPS)


def mpjpeg(blocks):
    """Split FFmpeg's length-delimited stdout without scanning JPEG payloads."""
    buffer = bytearray()
    length = None
    for block in blocks:
        buffer.extend(block)
        while buffer:
            if length is None:
                end = buffer.find(b"\r\n\r\n")
                if end < 0:
                    if len(buffer) > 512:
                        raise ValueError("Oversized frame header")
                    break
                header = bytes(buffer[:end]).lstrip(b"\r\n")
                match = re.fullmatch(
                    rb"--plus4\r\nContent-type: image/jpeg\r\nContent-length: ([0-9]{1,8})",
                    header,
                    re.IGNORECASE,
                )
                if not match or not 0 < int(match[1]) <= MAX_FRAME:
                    raise ValueError("Invalid frame header")
                length = int(match[1])
                del buffer[: end + 4]
            if len(buffer) < length:
                break
            yield bytes(buffer[:length])
            del buffer[:length]
            length = None


def capture(stop, inputs):
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        *inputs,
        "-an",
        "-c:v",
        "copy",
        "-f",
        "mpjpeg",
        "-boundary_tag",
        "plus4",
        "pipe:1",
    ]
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as child:

        def blocks():
            deadline = time.monotonic() + 4
            while not stop.is_set():
                if select.select([child.stdout], [], [], 0.2)[0]:
                    data = os.read(child.stdout.fileno(), 65536)
                    if not data:
                        break
                    deadline = time.monotonic() + 4
                    yield data
                if time.monotonic() > deadline:
                    raise TimeoutError("Camera stalled")

        try:
            yield from mpjpeg(blocks())
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    child.kill()


def configured(source):
    if source is None:
        return None
    if source == "mjpeg":
        return Camera(snapshots)
    if not re.fullmatch(r"/dev/video[0-9]{1,3}", source):
        raise ValueError("Choose mjpeg or a local /dev/videoN device")
    return Camera(
        lambda stop: capture(stop, ["-f", "v4l2", "-input_format", "mjpeg", "-i", source])
    )


class Camera:
    def __init__(self, feed):
        self.feed = feed
        self.stop = threading.Event()
        self.lock = threading.Condition()
        self.worker = None
        self.demand = 0
        self.stamp = 0
        self.image = None
        self.streams = threading.BoundedSemaphore(2)

    def close(self):
        self.stop.set()
        with self.lock:
            self.lock.notify_all()
            worker = self.worker
        if worker:
            worker.join(timeout=5)

    def _read(self):
        try:
            for image in self.feed(self.stop):
                if not (
                    16 <= len(image) <= MAX_FRAME
                    and image.startswith(b"\xff\xd8\xff")
                    and image.endswith(b"\xff\xd9")
                ):
                    raise ValueError("Invalid camera frame")
                with self.lock:
                    now = time.monotonic()
                    if self.stop.is_set() or now - self.demand > 3:
                        break
                    if now - self.stamp >= 1 / FPS:
                        self.image = image
                        self.stamp = now
                        self.lock.notify_all()
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            with self.lock:
                self.worker = None
                self.image = None
                self.lock.notify_all()

    def frame(self, after=0):
        with self.lock:
            self.demand = time.monotonic()
            if self.stop.is_set():
                raise Failure(503, "Camera closed")
            if self.worker is None:
                self.worker = threading.Thread(target=self._read, daemon=True, name="plus4-camera")
                self.worker.start()
            self.lock.wait_for(
                lambda: (
                    self.stop.is_set()
                    or self.worker is None
                    or self.stamp > after
                    and time.monotonic() - self.stamp < 0.5
                ),
                timeout=4,
            )
            if (
                self.stop.is_set()
                or not self.image
                or self.stamp <= after
                or time.monotonic() - self.stamp >= 0.5
            ):
                raise Failure(503, "No fresh camera frame")
            return self.stamp, self.image

    def describe(self, params, test=False):
        if params not in ({"uid": INFO["uid"]}, {"name": INFO["name"]}):
            raise Failure(404, "Unknown camera")
        if not test:
            return {"webcam": INFO}
        try:
            self.frame()
            ok = True
        except Failure:
            ok = False
        result = {k: INFO[k] for k in ("name", "stream_url", "snapshot_url")}
        return dict(result, snapshot_reachable=ok)

    def serve(self, handler, params):
        if params not in ({"action": "stream"}, {"action": "snapshot"}):
            raise Failure(400, "Expected snapshot or stream")
        if not self.streams.acquire(False):
            raise Failure(503, "Camera busy")
        try:
            stamp, image = self.frame()
            stream = params["action"] == "stream"
            handler.send_response(200)
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.send_header("X-Content-Type-Options", "nosniff")
            if stream:
                handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=plus4")
            else:
                handler.send_header("Content-Type", "image/jpeg")
                handler.send_header("Content-Length", str(len(image)))
            handler.end_headers()
            try:
                if not stream:
                    handler.wfile.write(image)
                    return
                check = stamp + 2
                while not handler.server.closing.is_set():
                    handler.wfile.write(
                        b"--plus4\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                        % len(image)
                    )
                    handler.wfile.write(image)
                    handler.wfile.write(b"\r\n")
                    stamp, image = self.frame(stamp)
                    if stamp >= check:
                        handler.server.snapshot()
                        check = stamp + 2
            except (OSError, Failure, ValueError, KeyError, RuntimeError):
                # Do not send a second HTTP response once video is streaming.
                return
        finally:
            self.streams.release()
