"""Paired 2.1.3 page-four replay. The library cannot command the printer."""

import threading
from types import SimpleNamespace

import pytest

from unofficial.handover import accessories, printctl, slicer
from unofficial.screen.protocol import END
from unofficial.screen.session import _Transcript


@pytest.fixture
def replay(tmp_path, monkeypatch):
    status = {
        "webhooks": {"state": "ready"},
        "plus4_panel": {"profile": "2.1.3", "instance": "c" * 32, "job": 0},
        "plus4_handover": {"instance": "a" * 32, "colour": None},
        "extruder": {"temperature": 22},
        "heater_bed": {"temperature": 23},
        "temperature_sensor chamber_probe": {"temperature": 24},
        "print_stats": {"state": "standby"},
        "virtual_sdcard": {"is_active": False},
        "pause_resume": {"is_paused": False},
    }
    clock = [10]

    def read(work, method, **args):
        assert method == "objects/query"
        return {"status": status, "eventtime": clock[0]}

    monkeypatch.setattr(printctl, "request", read)
    monkeypatch.setattr(
        accessories,
        "time",
        SimpleNamespace(
            clock_gettime=lambda c: clock[0], CLOCK_MONOTONIC_RAW=14, monotonic=lambda: 10**10
        ),
    )
    session = accessories.panel_session()

    def tick(page, widget=None, nav=None):
        clock[0] += 1
        frames = []

        class Display(_Transcript):
            def write(self, frame):
                frames.append(frame[:-3])
                assert frame.endswith(END)
                return super().write(frame)

        port = Display(
            {
                "reply_hex": (bytes([102, page]) + END).hex(),
                "events_hex": (bytes([101, page, widget, 1]) + END).hex()
                if widget is not None
                else "",
                "navigation_hex": (bytes([102, nav]) + END).hex() if nav else "",
            }
        )
        report = accessories.cycle(session, port, tmp_path, threading.Event())
        assert report["action"] is None
        return report["page"], frames

    with slicer.Server(tmp_path, "a" * 64, port=0, panel_files=True) as server:
        job = tmp_path / "fixture"
        job.write_bytes(b"M0\n")
        for label in ['jobs/a"bad.gcode'] + [f"sample{i}.gcode" for i in range(7)]:
            server.library.publish(label, job, "test", ({}, []))
        server.refresh_panel()
        assert tick(3)[0] == 3
        yield tick, server, status


def test_files_page_browse_and_no_print(replay):
    tick, _, _ = replay
    page, frames = tick(3, 35, 4)
    assert page == 4 and b"page 4" in frames and b't0.txt="jobs"' in frames
    assert b"b8.picc=18" in frames and b"b9.picc=18" in frames and b"b10.picc=15" in frames
    assert b"b0.picc=18" in frames and b"b1.picc=15" in frames
    assert b't0.txt="sample5.gcode"' in tick(4, 10)[1]
    assert b't0.txt="jobs"' in tick(4, 9)[1]
    _, inside = tick(4, 0)
    assert b't0.txt="a_bad.gcode"' in inside and b't1.txt=""' in inside
    assert all(frame.count(b'"') in (0, 2) for frame in inside)
    assert tick(4, 0)[0] == 4
    assert b't0.txt="jobs"' in tick(4, 8)[1]
    assert tick(4, 33, 3)[0] == 3


def test_no_stale_rows_or_unconfirmed_page_writes(replay):
    tick, server, status = replay
    tick(3, 35, 4)
    server.library.folder("gcodes/aaa", True)
    server.refresh_panel()
    assert b't0.txt="aaa"' in tick(4, 0)[1]
    status["plus4_handover"]["instance"] = "b" * 32
    assert tick(4, 0, 3)[0] == 3
    assert tick(3, 35)[0] == 3


def test_page_change_requires_fresh_confirmation(replay):
    tick, _, _ = replay
    with pytest.raises(ValueError):
        tick(3, 35, 17)


def test_new_checked_job_while_browsing_goes_to_status(replay):
    tick, _, status = replay
    tick(3, 35, 4)
    status.update(
        plus4_panel=dict(status["plus4_panel"], job=7), plus4_job={"checked": True, "ok": True}
    )
    status["print_stats"].update(state="printing", filename="work.gcode")
    status["virtual_sdcard"].update(is_active=True, progress=0.02)
    status["extruder"]["target"] = 205
    status["heater_bed"]["target"] = 55
    page, frames = tick(4, 0, 17)
    assert page == 17 and b"page 17" in frames and b"b0.picc=15" not in frames


def test_stale_catalog_does_not_open_page(replay, monkeypatch):
    from unofficial.handover import panel_files

    tick, _, _ = replay
    monkeypatch.setattr(panel_files, "time", SimpleNamespace(monotonic=lambda: 10**10))
    assert tick(3, 35)[0] == 3


def test_panel_interrupt_before_first_row(replay):
    tick, _, _ = replay
    tick(3, 35, 4)
    with pytest.raises(ValueError, match="Unexpected file browser event"):
        tick(4, 128)
