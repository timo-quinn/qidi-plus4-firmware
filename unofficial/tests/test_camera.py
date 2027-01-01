"""Offline camera source tests. The optional encoder test uses synthetic colour bars."""

import os
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from unofficial.handover import camera


def test_fragmented_mjpeg_and_bad_lengths():
    data = b"--plus4\r\nContent-type: image/jpeg\r\nContent-length: 5\r\n\r\nabcdx\r\n"
    assert list(camera.mpjpeg(bytes([b]) for b in data * 2)) == [b"abcdx"] * 2
    with pytest.raises(ValueError):
        list(camera.mpjpeg([data.replace(b"5", b"99999999")]))
    with pytest.raises(ValueError):
        list(camera.mpjpeg([b"x" * 513]))


def test_only_fixed_sources_and_no_redirects(monkeypatch):
    for bad in ("https://invalid.test", "/tmp/video", "/dev/video0 extra", "/dev/video-1"):
        with pytest.raises(ValueError):
            camera.configured(bad)
    requests = []

    def connect(host, port, timeout):
        assert (host, port) == ("127.0.0.1", 8080)
        return SimpleNamespace(
            request=lambda *args: requests.append(args),
            close=lambda: None,
            getresponse=lambda: SimpleNamespace(status=302),
        )

    monkeypatch.setattr(camera.http.client, "HTTPConnection", connect)
    with pytest.raises(ValueError):
        next(camera.snapshots(threading.Event()))
    assert requests == [("GET", "/?action=snapshot")]


def test_expiring_tickets(monkeypatch):
    stamp = 0
    monkeypatch.setattr(camera, "time", SimpleNamespace(monotonic=lambda: stamp))
    tokens = camera.Tickets()
    token = tokens.issue()
    stamp = 5
    assert not tokens.consume(token)
    fresh = tokens.issue()
    assert tokens.consume(fresh) and not tokens.consume(fresh)


@pytest.mark.skipif(os.name != "posix" or not shutil.which("ffmpeg"), reason="Needs Linux FFmpeg")
def test_real_mjpeg_frames(tmp_path):
    source = tmp_path / "sample.mjpg"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=10",
            "-frames:v",
            "5",
            "-threads",
            "1",
            "-f",
            "mjpeg",
            str(source),
        ],
        check=True,
        timeout=10,
    )
    images = list(camera.capture(threading.Event(), ["-f", "mjpeg", "-i", str(source)]))
    assert len(images) == 5 and len(set(images)) == 5
    for image in images:
        assert image.startswith(b"\xff\xd8\xff") and image.endswith(b"\xff\xd9")
