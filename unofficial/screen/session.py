"""Event-aware status sessions on an isolated panel or a local JSONL transcript."""

from __future__ import annotations

import math

from . import bench
from .protocol import END, PAGE_QUERY, check_versions, decode


class _Session:
    def __init__(self, panel, host_ui):
        check_versions(panel, host_ui)
        self.panel = panel
        self.page = None
        self.sleeping = False
        self.seen = {}
        self.stamp = -1

    def _events(self, port, events, prefix=b""):
        # The short prefix can be the start of a touch in place of a page reply.
        # Read only complete allow-listed notifications. Never drain unknown input.
        until = bench.monotonic() + 0.75
        while prefix or port.in_waiting:
            if len(events) >= 8 or bench.monotonic() >= until:
                raise ValueError("Excessive panel traffic")
            data = prefix or port.read(1)
            size = {0x65: 7, 0x86: 4, 0x87: 4, 0x88: 4}.get(data[0]) if data else None
            if size is None:
                raise ValueError("Unsupported session event")
            data, prefix = data[:size], data[size:]
            if len(data) < size:
                data += port.read(size - len(data))
            if len(data) != size or not data.endswith(END):
                raise ValueError("Invalid session event")
            event = decode(data[:-3])
            kind = event["kind"]
            if kind == "touch":
                if (
                    self.page != event["page"]
                    or event["type_id"] not in (0, 1)
                    or event["intent"] is None
                ):
                    raise ValueError("Touch outside the confirmed page or widget map")
            else:
                self.sleeping = kind == "sleep"
                self.page = None
            events.append(kind)

    def cycle(self, port, sample, *, stop=None):
        events = []
        self._events(port, events)
        page, count = None, 0
        if not self.sleeping:
            self.stamp, status, deadline = sample(self.stamp)
            try:
                page, count = bench._refresh(
                    port, self.panel, status, deadline=deadline, stop=stop, seen=self.seen
                )
                self.page = page
            except bench._Traffic as exc:
                if exc.page is not None:
                    self.page = exc.page
                self._events(port, events, exc.prefix)
                # Never finish an interrupted batch or reuse its snapshot.
        return {"events": events, "sleeping": self.sleeping, "page": page, "properties": count}


def watch(panel, *, host_ui, write_status=False, interval=1.0, stop=None):
    """Count complete status refreshes. A touch never selects a page or sends a command."""
    session = _Session(panel, host_ui)

    def update(port, stop):
        def sample(previous):
            stamp, status = bench._sample(port, previous)
            return stamp, status, stamp + bench._MAX_AGE

        report = session.cycle(port, sample, stop=stop)
        return report["page"] is not None

    return bench._watch(panel, host_ui, write_status, interval, stop, update)


class _Transcript:
    """Supply the recorded reply only after the simulated host queries the page."""

    def __init__(self, record):
        if not isinstance(record, dict) or record.keys() - {
            "events_hex",
            "reply_hex",
            "now",
            "result",
        }:
            raise ValueError("Expected a session cycle")
        self.record = record
        self.pending = bytes.fromhex(record.get("events_hex", ""))
        self.reply = bytes.fromhex(record.get("reply_hex", ""))

    @property
    def in_waiting(self):
        return len(self.pending)

    def read(self, size):
        part, self.pending = self.pending[:size], self.pending[size:]
        return part

    def write(self, frame):
        if frame == PAGE_QUERY:
            self.pending, self.reply = self.reply, b""
        return len(frame)

    def sample(self, previous):
        result = self.record.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("status"), dict):
            raise TypeError("Expected a Moonraker query result")
        stamp, now = result.get("eventtime"), self.record.get("now")
        if any(type(t) not in (float, int) or not 0 <= t < math.inf for t in (stamp, now)):
            raise ValueError("Expected two monotonic timestamps")
        bench._check_sample_time(stamp, previous, now, now)
        return stamp, result["status"], None


def replay(records, panel, *, host_ui):
    """Rehearse status refreshes without serial, clock delays or HTTP requests."""
    session = _Session(panel, host_ui)
    for record in records:
        port = _Transcript(record)
        report = session.cycle(port, port.sample)
        if port.reply or port.in_waiting:
            raise ValueError("Unexpected bytes in session cycle")
        yield report
