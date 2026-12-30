"""Event-aware status sessions on an isolated panel or a local JSONL transcript."""

from __future__ import annotations

import math

from . import bench
from .protocol import END, PAGE_QUERY, check_versions, decode
from .status import OBJECTS, PANEL_OBJECTS


class _Session:
    def __init__(self, panel, host_ui):
        check_versions(panel, host_ui)
        self.panel = panel
        self.page = None
        self.box = self.box_count = None
        self.sleeping = False
        self.seen = {}
        self.stamp = -1

    def confirm(self, page, status):
        """Only send climate readings for an explicitly selected, still-online Box."""
        self.page = page
        if page != 135:
            self.box = self.box_count = None
            return None
        # The stock tab index is bounded by the Box count. Sparse or mixed
        # layouts do not establish a one-to-one mapping from tabs to devices.
        if (
            "box_extras" in status
            or "multi_color_controller" in status
            or any(f"aht20_f heater_box{i}" in status for i in range(1, 5))
        ):
            raise ValueError("Climate sessions require the independent Box host")
        count = 0
        for number in range(1, 5):
            name = f"plus4_box box{number}"
            if name in status:
                box = status[name]
                if (
                    number != count + 1
                    or not isinstance(box, dict)
                    or box.get("online") is not True
                ):
                    raise ValueError("Expected consecutive online Boxes")
                count += 1
        if not count or self.box_count not in (None, count):
            raise ValueError("No matching stable Box layout")
        self.box_count = count
        if self.box is not None:
            sensor = status.get(f"aht10 box{self.box}")
            if self.box > count or not isinstance(sensor, dict):
                raise ValueError("No sensor for the selected Box")
            # Pinned Klipper aht10.py initializes and resets both fields to zero.
            if sensor.get("humidity") == sensor.get("temperature") == 0:
                raise ValueError("Box climate sensor has no confirmed sample")
        return self.box

    def _events(self, port, events, prefix=b""):
        # The short prefix can be the start of a touch in place of a page reply.
        # Read only complete allow-listed notifications. Never drain unknown input.
        until = bench.monotonic() + 0.75
        touched = None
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
                if self.page == 135:
                    # The 2.1.3 host maps the widget directly to a zero-based
                    # Box index. It does not branch on the edge for these tabs.
                    if touched not in (None, event["widget"]):
                        raise ValueError("Conflicting Box touches")
                    touched = event["widget"]
                    self.box = touched + 1 if event["intent"].startswith("box.select.") else None
            else:
                self.sleeping = kind == "sleep"
                self.page = None
                self.box = self.box_count = None
            events.append(kind)

    def cycle(self, port, sample, *, stop=None):
        events = []
        self._events(port, events)
        page, count = None, 0
        if not self.sleeping:
            self.stamp, status, deadline = sample(self.stamp)
            try:
                page, count = bench._refresh(
                    port,
                    self.panel,
                    status,
                    deadline=deadline,
                    stop=stop,
                    seen=self.seen,
                    session=self,
                )
            except bench._Traffic as exc:
                self._events(port, events, exc.prefix)
                # An event while querying or writing can race a page change.
                # Require another deliberate selection before any climate writes.
                self.box = None
        return {
            "events": events,
            "sleeping": self.sleeping,
            "page": page,
            "properties": count,
            "box": self.box if page == 135 else None,
        }


def watch(panel, *, host_ui, write_status=False, interval=1.0, stop=None):
    """Count complete status refreshes. A touch never selects a page or sends a command."""
    session = _Session(panel, host_ui)
    objects = OBJECTS if panel == "2.1.3" else PANEL_OBJECTS

    def update(port, stop):
        def sample(previous):
            stamp, status = bench._sample(port, previous, objects)
            return stamp, status, stamp + bench._MAX_AGE

        report = session.cycle(port, sample, stop=stop)
        return bool(report["properties"])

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
