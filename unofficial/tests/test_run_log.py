"""Native print events outlive a disappearing HTTP bridge and SD selection."""

import json
import os
import threading
from types import SimpleNamespace

import pytest

from unofficial.handover import job_history, run_log, slicer

PROFILE = "1" * 64
FIRST = "a" * 32
SECOND = "b" * 32
SOURCE = "tmpabcde123.gcode"


class Stats:
    def __init__(self):
        self.filename = SOURCE
        self.print_start_time = None
        self.state = "standby"
        self.total_duration = 0
        self.calls = []

    def note_start(self):
        self.calls.append("start")
        self.print_start_time = 8
        self.state = "printing"

    def _note_finish(self, state, error_message=""):
        self.calls.append((state, error_message))
        if self.print_start_time is None:
            return
        self.state = state
        self.total_duration = 15
        self.print_start_time = None

    def get_status(self, now):
        return {
            "filename": self.filename,
            "state": self.state,
            "total_duration": 15,
            "print_duration": 9,
            "filament_used": 17.5,
            "message": "private",
        }


@pytest.fixture
def printer():
    stats = Stats()
    events = {}
    objects = {"print_stats": stats}
    p = SimpleNamespace(
        lookup_object=objects.__getitem__,
        add_object=objects.__setitem__,
        get_reactor=lambda: SimpleNamespace(monotonic=lambda: 23),
        register_event_handler=events.__setitem__,
    )
    return p, stats, events, objects


def report(log, instance=FIRST, stamp=30):
    return {
        "eventtime": stamp,
        "status": {
            "plus4_handover": {"instance": instance},
            "webhooks": {"state": "ready"},
            "print_stats": {"state": "standby", "filename": ""},
            "plus4_run_log": log.get_status(stamp),
        },
    }


def history(tmp_path, instance=FIRST):
    return job_history.History(slicer.Library(tmp_path), instance)


@pytest.mark.parametrize(
    "state,outcome", [("complete", "completed"), ("error", "error"), ("cancelled", "cancelled")]
)
def test_between_samples_and_late_reconnect(printer, tmp_path, state, outcome):
    p, stats, _, objects = printer
    log = run_log.install(p, FIRST)
    assert objects["plus4_run_log"] is log
    h = history(tmp_path)
    h.stage(SOURCE, {"filename": "original.gcode", "uuid": "c" * 32})
    stats._note_finish("cancelled")
    h.observe(report(log))
    assert not h.jobs({})["jobs"]
    stats.note_start()
    stats.note_start()
    stats._note_finish(state, "do not export")
    assert stats.calls == [("cancelled", ""), "start", "start", (state, "do not export")]
    assert "do not export" not in json.dumps(log.get_status(30))
    stats.filename = "tmpother123.gcode"
    stats.note_start()
    stats._note_finish("complete")
    h.observe(report(log, stamp=60))
    h.observe(report(log, stamp=61))
    other, first = h.jobs({})["jobs"]
    assert first["filename"] == "original.gcode" and first["status"] == outcome
    assert other["filename"] == stats.filename and other["status"] == "completed"
    assert first["print_duration"] == 9 and first["filament_used"] == 17.5
    assert first["end_time"] - first["start_time"] == 15
    assert h.totals()["job_totals"]["total_jobs"] == 2
    h.delete({"uid": first["job_id"]})
    h.observe(report(log, stamp=62))
    assert h.jobs({})["jobs"] == [other]


def test_end_during_shutdown_is_not_completion(printer, tmp_path):
    p, stats, events, _ = printer
    log = run_log.install(p, FIRST)
    stats.note_start()
    events["klippy:shutdown"]()
    stats._note_finish("cancelled")
    h = history(tmp_path)
    h.observe(report(log))
    assert h.jobs({})["jobs"][0]["status"] == "klippy_shutdown"


@pytest.mark.skipif(os.name != "posix", reason="service-owned state")
def test_reboot_preserves_result_and_original_revision(printer, tmp_path):
    p, stats, events, _ = printer
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    root = tmp_path / "library"
    root.mkdir(mode=0o700)
    log = run_log.install(p, FIRST, PROFILE, state)
    h = history(root)
    h.stage(SOURCE, {"filename": "label.gcode", "uuid": "d" * 32})
    stats.note_start()
    data = report(log)
    data["status"]["print_stats"] = dict(stats.get_status(23), total_duration=10)
    h.observe(data)
    stats._note_finish("complete")
    stats.filename = "tmpother123.gcode"
    stats.note_start()
    events["klippy:disconnect"]()
    raw = (state / (PROFILE + ".runs")).read_bytes()
    assert b"private" not in raw and b"label.gcode" not in raw
    restored = run_log.RunLog(SECOND, PROFILE, state)
    after = history(root, SECOND)
    after.observe(report(restored, SECOND))
    lost, finished = after.jobs({})["jobs"]
    assert lost["status"] == "interrupted" and lost["end_time"] is None
    assert finished["status"] == "completed" and finished["filename"] == "label.gcode"
    assert after.totals()["job_totals"]["total_jobs"] == 2
    after.delete({"all": "true"})
    again = history(root, SECOND)
    again.observe(report(restored, SECOND))
    assert not again.jobs({})["jobs"]
    assert again.totals()["job_totals"]["total_jobs"] == 2
    restored.close()


@pytest.mark.skipif(os.name != "posix", reason="service-owned state")
def test_storage_failure_does_not_block_klippy_or_drop_live_result(printer, tmp_path, monkeypatch):
    p, stats, events, _ = printer
    tmp_path.chmod(0o700)
    started = threading.Event()
    release = threading.Event()
    reactor = threading.get_ident()

    def stalled(*args):
        assert threading.get_ident() != reactor
        started.set()
        release.wait(3)
        raise OSError("disk full")

    monkeypatch.setattr(run_log.RunLog, "write", stalled)
    log = run_log.install(p, FIRST, PROFILE, tmp_path)
    stats.note_start()
    assert started.wait(2)
    stats._note_finish("error", "private")
    assert log.get_status(23)["recent"][-1][2] == "error"
    release.set()
    events["klippy:disconnect"]()
    assert log.get_status(23)["storage"] == "fault"


def test_rolling_window_uses_only_staged_sources():
    log = run_log.RunLog(FIRST)
    for bad in ("", None, "secret.gcode", "tmp1234567.gcode", "folder/tmp12345678.gcode"):
        log.start(bad)
    assert not log.recent
    for index in range(run_log.LIMIT + 1):
        source = f"tmp{index:08d}.gcode"
        log.start(source)
        log.finish(
            {"filename": source, "total_duration": 25, "print_duration": 32, "filament_used": -5},
            "completed",
        )
    log.start("tmp00000001.gcode")
    values = list(run_log.decode(log.get_status(0)["recent"]))
    assert len(values) == run_log.LIMIT
    assert values[0].source == "tmp00000001.gcode"
    assert (
        values[-1].outcome == "completed" and values[-1].duration == 25 and values[-1].filament == 0
    )


@pytest.mark.skipif(os.name != "posix", reason="service-owned state")
@pytest.mark.parametrize(
    "cause", ["invalid", "mode", "link", "oversize", "duplicates", "wrong_profile"]
)
def test_invalid_storage_never_rewrites_old_log(tmp_path, cause):
    tmp_path.chmod(0o700)
    path = tmp_path / (PROFILE + ".runs")
    row = [FIRST, SOURCE, "completed", 100, 8, 6, 42]
    path.write_text(json.dumps([row]))
    path.chmod(0o600)
    if cause == "invalid":
        path.write_text(json.dumps([[FIRST, "/etc/passwd", "completed", 100, 8, 6, 42]]))
    elif cause == "mode":
        path.chmod(0o644)
    elif cause == "link":
        path.rename(tmp_path / "other")
        path.symlink_to(tmp_path / "other")
    elif cause == "oversize":
        path.write_bytes(b" " * run_log.MAX_BYTES + b"[]")
    elif cause == "duplicates":
        path.write_text(json.dumps([row, row]))
    before = path.read_bytes()
    log = run_log.RunLog(SECOND, "../" if cause == "wrong_profile" else PROFILE, tmp_path)
    assert log.storage == "fault" and not log.recent
    log.start(SOURCE)
    log.close()
    assert path.read_bytes() == before


def test_early_history_notifications_and_out_of_order_refresh(tmp_path):
    notices = []
    events = SimpleNamespace(publish=lambda name, detail: notices.append((name, detail)))
    h = job_history.History(slicer.Library(tmp_path), FIRST, events)
    log = run_log.RunLog(FIRST)
    log.start(SOURCE)
    stale = report(log, stamp=12)
    log.finish(
        {"filename": SOURCE, "total_duration": 17, "print_duration": 15, "filament_used": 42},
        "completed",
    )
    h.observe(report(log))
    h.observe(stale)
    h.observe(report(log))
    assert len(notices) == 1 and notices[0][0] == "notify_history_changed"
    assert notices[0][1]["action"] == "finished" and notices[0][1]["job"]["status"] == "completed"
    assert h.jobs({})["jobs"][0] == notices[0][1]["job"]


def test_native_file_size_history_and_legacy_records(printer, tmp_path):
    p, stats, _, objects = printer
    objects["virtual_sdcard"] = SimpleNamespace(file_size=12345)
    log = run_log.install(p, FIRST)
    stats.note_start()
    objects["virtual_sdcard"].file_size = 0
    stats._note_finish("complete")
    h = history(tmp_path)
    h.observe(report(log))
    assert h.jobs({})["jobs"][0]["metadata"] == {"size": 12345}
    legacy = [FIRST, SOURCE, "completed", 200, 20, 14, 28]
    assert next(run_log.decode([legacy])).size is None
    for bad in [-1, True, 1.5, "123", 2**63]:
        with pytest.raises(ValueError):
            list(run_log.decode([[*legacy, bad]]))


@pytest.mark.parametrize(
    "path,size,expected",
    [
        ("/private/" + SOURCE, 1500, 1500),
        ("/private/other.gcode", 1535, None),
        (None, 0, None),
        ("/private/" + SOURCE, True, None),
    ],
)
def test_local_history_size_uses_only_the_selected_file(tmp_path, path, size, expected):
    h = history(tmp_path)
    data = report(run_log.RunLog(FIRST))
    data["status"]["print_stats"] = dict(Stats().get_status(0), state="complete")
    data["status"]["virtual_sdcard"] = {"file_size": size, "file_path": path}
    h.observe(data)
    [row] = h.jobs({})["jobs"]
    assert row["metadata"] == {"size": expected}
    assert h.selection(SOURCE) == {}
    assert "/private" not in json.dumps(row)
