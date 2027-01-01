"""Timed observations and rendering against a synthetic printer and JPEG feed."""

import json
import os
import shutil
import subprocess
import zipfile
from types import SimpleNamespace

import pytest

from unofficial.handover import timelapse
from unofficial.handover.job_library import Failure

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private POSIX storage")


def sample(state="printing", name="tmp123.gcode", layer=1, frame=0):
    return {
        "webhooks": {"state": "ready"},
        "plus4_handover": {"instance": "a" * 32, "timelapse": {"filename": name, "frame": frame}},
        "print_stats": {"filename": name, "state": state, "info": {"current_layer": layer}},
    }


def fixture(path, image=b"test frame"):
    path.mkdir(mode=0o700, exist_ok=True)
    return timelapse.Recorder(path, SimpleNamespace(frame=lambda after: (after + 1, image)))


def test_capture_is_bound_to_current_print_and_fresh_marker(tmp_path):
    root = tmp_path / "photos"
    with fixture(root) as recorder:

        def check(value):
            recorder.observe(value, lambda: value)

        check(sample("standby"))
        assert recorder.info()["framecount"] == 0
        check(sample())
        check(sample())
        check(sample("paused", layer=2))
        check(sample(layer=2))
        assert recorder.info()["framecount"] == 2
        check(sample(layer=2, frame=1))
        check(sample(layer=2, frame=2))
        assert recorder.info()["framecount"] == 3
        recorder.observe(sample(layer=3, frame=3), lambda: sample("cancelled"))
        assert recorder.info()["framecount"] == 3
        check(sample("cancelled"))
        assert not recorder.files()
    with fixture(root) as recorder:
        assert recorder.info()["framecount"] == 3
        recorder.observe(sample("cancelled"), lambda: sample("cancelled"))
        new = sample(name="tmp999.gcode", frame=1)
        recorder.observe(new, lambda: new)
        assert recorder.info()["framecount"] == 1
        with pytest.raises(Failure):
            recorder.export("render")


def test_time_mode_and_refusal_of_unsafe_options(tmp_path):
    with fixture(tmp_path / "photos") as recorder:
        for bad in (
            {"parkhead": True},
            {"extraoutputparams": "foo"},
            {"output_framerate": 0},
            {"mode": "other"},
            {"enabled": "yes"},
        ):
            with pytest.raises(ValueError):
                recorder.configure(bad)
        recorder.configure({"mode": "hyperlapse", "hyperlapse_cycle": 5})
        for tick in (1, 2, 6, 7):
            recorder.observe(sample(), lambda: sample(), now=tick)
        assert recorder.info()["framecount"] == 2
        recorder.configure({"enabled": False})
        recorder.observe(sample(), lambda: sample(), now=20)
        assert recorder.info()["framecount"] == 2
    with fixture(tmp_path / "photos") as reopened:
        assert not reopened.settings["enabled"]


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Needs FFmpeg"
)
def test_real_mp4_and_zip_are_published_only_after_completion(tmp_path):
    data = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-f",
            "mjpeg",
            "pipe:1",
        ],
        timeout=10,
    )
    root = tmp_path / "photos"
    with fixture(root, data) as recorder:
        recorder.configure({"output_framerate": 5, "saveframes": True})
        for layer in range(1, 6):
            value = sample(layer=layer, frame=layer)
            recorder.observe(value, lambda value=value: value)
        assert recorder.files() == []
        recorder.observe(sample("complete"), lambda: sample("complete"))
        recorder.worker.join(15)
        assert not recorder.worker.is_alive() and not recorder.info()["error"]
        movie, archive = sorted(root / entry["path"] for entry in recorder.files())
        assert movie.suffix == ".mp4" and archive.suffix == ".zip"
        with zipfile.ZipFile(archive) as z:
            assert len(z.namelist()) == 5
        probe = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(movie)], timeout=10
        )
        [video] = json.loads(probe)["streams"]
        assert (video["codec_name"], video["nb_frames"], video["avg_frame_rate"]) == (
            "h264",
            "5",
            "5/1",
        )
        assert recorder.path("timelapse", movie.name) == movie
        with pytest.raises(Failure):
            recorder.path("timelapse", "../file")


def test_recording_drops_a_frame_if_layer_changes_during_capture(tmp_path):
    with fixture(tmp_path / "photos") as recorder:
        recorder.observe(sample(frame=1), lambda: sample(frame=2, layer=2))
        assert recorder.info()["framecount"] == 0
        value = sample(frame=2, layer=2)
        recorder.observe(value, lambda: value)
        assert recorder.info()["framecount"] == 1
        recorder.observe(value, lambda: value)
        assert recorder.info()["framecount"] == 1


def test_power_loss_during_publication_ignores_unfinished_movie(tmp_path):
    root = tmp_path / "photos"
    with fixture(root) as recorder:
        value = sample(frame=1)
        recorder.observe(value, lambda: value)
        incomplete = root / ".incomplete-recovery"
        incomplete.mkdir()
        (incomplete / "video.mp4").write_bytes(b"partial")
    with fixture(root) as recorder:
        recorder.observe(value, lambda: value)
        assert recorder.info()["framecount"] == 1 and not recorder.files()
