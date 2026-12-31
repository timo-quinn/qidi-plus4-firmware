"""Event-aware status sessions on an isolated panel or a local JSONL transcript."""

from __future__ import annotations

import math

from . import actions, bench
from .protocol import END, PAGE_QUERY, check_versions, decode, startup_plan
from .status import OBJECTS, PANEL_OBJECTS, render


class _Session:
    def __init__(self, panel, host_ui, controls=False, initialize=False):
        check_versions(panel, host_ui)
        if controls and panel != "2.1.3":
            raise ValueError("Controls require the 2.1.3 profile")
        self.controls = controls
        if initialize and panel != "2.1.3":
            raise ValueError("Panel initialization requires the 2.1.3 profile")
        self.boot = startup_plan(panel, host_ui=host_ui) if initialize else ()
        self.awaiting_home = False
        self.confirmed = None
        self.last_action = -10.0
        self.cancel_until = None
        self.panel = panel
        self.page = None
        self.box = self.box_count = None
        self.sleeping = False
        self.seen = {}
        self.stamp = -1

    def confirm(self, page, status):
        """Only send climate readings for an explicitly selected, still-online Box."""
        if self.awaiting_home:
            if page != 3:
                raise ValueError("Expected the home page after panel initialization")
            self.awaiting_home = False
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
            sizes = {0x65: 7, 0x86: 4, 0x87: 4, 0x88: 4}
            if self.controls:
                sizes[0x71] = 8
            size = sizes.get(data[0]) if data else None
            if size is None:
                raise ValueError("Unsupported session event")
            data, prefix = data[:size], data[size:]
            if len(data) < size:
                data += port.read(size - len(data))
            if len(data) != size or not data.endswith(END):
                raise ValueError("Invalid session event")
            event = decode(data[:-3])
            kind = event["kind"]
            if kind == "setting":
                if self.page != event["page"] or event["intent"] is None:
                    raise ValueError("Unexpected panel setting")
            elif kind == "touch":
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
            events.append(event)

    def _initialize(self, port, status, deadline, stop):
        # A ready notification is the only trigger. Never force a page on
        # reconnect, wake, or while a file is active or paused.
        def obj(name):
            data = status.get(name)
            return data if isinstance(data, dict) else {}

        if (
            obj("webhooks").get("state") != "ready"
            or obj("print_stats").get("state") not in ("standby", "complete", "cancelled")
            or obj("pause_resume").get("is_paused") is not False
            or obj("virtual_sdcard").get("is_active") is not False
            or len(render(status, 3, panel=self.panel)) != 3
        ):
            raise ValueError("Panel initialization requires a ready, idle operations profile")
        self.seen.clear()
        self.awaiting_home = True
        for frame in self.boot:
            if (
                port.in_waiting
                or (stop and stop.is_set())
                or (deadline is not None and bench.monotonic() >= deadline)
            ):
                raise ValueError("Interrupted panel initialization")
            if port.write(frame) != len(frame):
                raise OSError("Incomplete panel initialization")

    def cycle(self, port, sample, *, stop=None, dispatch=None):
        events = []
        self._events(port, events)
        previous, self.confirmed = self.confirmed, None
        cancel_until, self.cancel_until = self.cancel_until, None
        old_stamp = self.stamp
        action = None
        page, count = None, 0
        initialized = False
        if self.boot and any(event["kind"] == "ready" for event in events):
            if len(events) != 1 or self.awaiting_home:
                raise ValueError("Ambiguous panel startup")
            initialized = True
        if not self.sleeping:
            self.stamp, status, deadline = sample(self.stamp)
            if initialized:
                self._initialize(port, status, deadline, stop)
            fresh = self.stamp - old_stamp <= 2
            follow = None
            if self.controls and fresh and not events:
                follow = actions.follow_job(previous, self.page, status)
            try:
                page, count = bench._refresh(
                    port,
                    self.panel,
                    status,
                    deadline=deadline,
                    stop=stop,
                    seen=self.seen,
                    session=self,
                    follow=follow,
                )
                if self.controls and (count or page == 53):
                    self.confirmed = status.get("plus4_panel")
                    dialog = (
                        page == 53
                        and fresh
                        and cancel_until is not None
                        and self.stamp <= cancel_until
                        and previous == self.confirmed
                    )
                    event = actions.proposal(
                        events, page, previous, status, self.stamp, dialog=dialog
                    )
                    if dialog and not events:
                        self.cancel_until = cancel_until
                    if event and fresh and event["action"] in ("cancel.dialog", "navigate"):
                        destination = 53 if event["action"] == "cancel.dialog" else event["value"]
                        if page != destination:
                            page, count = bench._refresh(
                                port,
                                self.panel,
                                status,
                                deadline=deadline,
                                stop=stop,
                                seen=self.seen,
                                session=self,
                                navigate=destination,
                            )
                        if destination == 53:
                            self.cancel_until = self.stamp + 10
                    elif (
                        event
                        and fresh
                        and (
                            event["action"] in ("pause", "cancel")
                            or self.stamp - self.last_action >= 2
                        )
                    ):
                        if (
                            port.in_waiting
                            or (stop and stop.is_set())
                            or (deadline and bench.monotonic() >= deadline)
                        ):
                            raise ValueError("Interrupted panel action")
                        self.last_action = self.stamp
                        action = event["action"]
                        if dispatch:
                            dispatch(event)
            except bench._Traffic as exc:
                self.confirmed = None
                if initialized:
                    raise ValueError("Interrupted panel initialization") from exc
                self._events(port, events, exc.prefix)
                # An event while querying or writing can race a page change.
                # Require another deliberate selection before any climate writes.
                self.box = None
        return {
            "events": [event["kind"] for event in events],
            **({"initialized": initialized} if self.boot else {}),
            **({"action": action} if self.controls else {}),
            "sleeping": self.sleeping,
            "page": page,
            "properties": count,
            "box": self.box if page == 135 else None,
        }


def watch(
    panel,
    *,
    host_ui,
    write_status=False,
    interval=1.0,
    stop=None,
    controls_socket=None,
    initialize=False,
):
    """Status-only by default. A dedicated local Klipper socket opts into controls."""
    session = _Session(panel, host_ui, controls_socket is not None, initialize)
    objects = OBJECTS if panel == "2.1.3" else PANEL_OBJECTS
    if controls_socket is not None:
        if not controls_socket.is_absolute() or interval > 1.5:
            raise ValueError("Controls require an absolute socket path and a 1–1.5 s interval")
        objects = (*objects, "plus4_panel", "output_pin caselight")

    def update(port, stop):
        def sample(previous):
            stamp, status = bench._sample(port, previous, objects)
            return stamp, status, stamp + bench._MAX_AGE

        def dispatch(event):
            bench._check_owner(port.fileno())
            if port.in_waiting or stop.is_set():
                raise ValueError("Interrupted panel action")
            actions.send(controls_socket, event)

        report = session.cycle(
            port, sample, stop=stop, dispatch=dispatch if controls_socket else None
        )
        return bool(report["properties"])

    return bench._watch(panel, host_ui, write_status, interval, stop, update)


class _Transcript:
    """Supply the recorded reply only after the simulated host queries the page."""

    def __init__(self, record):
        if not isinstance(record, dict) or record.keys() - {
            "events_hex",
            "reply_hex",
            "navigation_hex",
            "now",
            "result",
        }:
            raise ValueError("Expected a session cycle")
        self.record = record
        self.pending = bytes.fromhex(record.get("events_hex", ""))
        self.reply = bytes.fromhex(record.get("reply_hex", ""))
        self.navigation = bytes.fromhex(record.get("navigation_hex", ""))

    @property
    def in_waiting(self):
        return len(self.pending)

    def read(self, size):
        part, self.pending = self.pending[:size], self.pending[size:]
        return part

    def write(self, frame):
        if frame == PAGE_QUERY:
            self.pending, self.reply, self.navigation = self.reply, self.navigation, b""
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


def replay(records, panel, *, host_ui, controls=False, initialize=False):
    """Rehearse status refreshes without serial, clock delays or HTTP requests."""
    session = _Session(panel, host_ui, controls, initialize)
    for record in records:
        port = _Transcript(record)
        report = session.cycle(port, port.sample)
        if port.reply or port.navigation or port.in_waiting:
            raise ValueError("Unexpected bytes in session cycle")
        yield report
