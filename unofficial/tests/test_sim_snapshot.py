"""Timing of the synthetic Klippy status capture."""

from types import SimpleNamespace

import pytest

from unofficial import sim_snapshot


class Clock:
    def __init__(self):
        self.now = 10.0

    def pause(self, wake):
        self.now = wake + 0.01
        return wake

    def monotonic(self):
        return self.now


def test_snapshot_samples_after_native_tool_pause():
    reactor = Clock()
    tools = SimpleNamespace(
        pending="T1", _pause_mode=lambda now: "settling" if now < 10.55 else "paused"
    )
    now = sim_snapshot.snapshot_time(reactor, 0.35, tools)
    assert now == reactor.now
    assert 10.90 <= now < 11.05


def test_snapshot_does_not_wait_out_a_broken_pause():
    reactor = Clock()
    tools = SimpleNamespace(pending="T1", _pause_mode=lambda now: "busy")
    assert sim_snapshot.snapshot_time(reactor, 0.35, tools) == pytest.approx(10.36)


def test_unsettled_pause_fails_within_deadline():
    reactor = Clock()
    tools = SimpleNamespace(pending="T1", _pause_mode=lambda now: "settling")
    with pytest.raises(RuntimeError, match="settle"):
        sim_snapshot.snapshot_time(reactor, 0.35, tools)
    assert reactor.now <= 15.5
