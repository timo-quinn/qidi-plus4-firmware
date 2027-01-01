"""Optional, isolated print-state delivery to one Apprise JSON HTTPS receiver."""

import contextlib
import http.client
import json
import queue
import re
import ssl
import sys
import time
from pathlib import Path

if __package__:
    from . import cloud, mqtt_report
else:
    import cloud
    import mqtt_report

EVENTS = ("started", "paused", "resumed", "complete", "cancelled", "error")


def transition(previous, current):
    state = current.get("state")
    if not previous or previous.get("state") == state:
        return None
    if state == "printing":
        before = previous.get("total_duration")
        after = current.get("total_duration")
        if (
            previous.get("state") == "paused"
            and previous.get("filename") == current.get("filename")
            and type(before) in (int, float)
            and type(after) in (int, float)
            and before < after
        ):
            return "resumed"
        return "started"
    return state if state in ("paused", "complete", "error", "cancelled") else None


class Notifier:
    def __init__(self, path, initial):
        config = mqtt_report.private_json(path)
        if not isinstance(config, dict) or not {"url", "events"} <= config.keys() <= {
            "url",
            "events",
            "ca",
        }:
            raise ValueError("Expected a private notifier URL and events")
        url = config["url"]
        events = config["events"]
        ca = config.get("ca")
        if (
            not isinstance(url, str)
            or not url.startswith("jsons://")
            or len(url) > 1024
            or not isinstance(events, list)
            or not events
            or events != ["*"]
            and (not all(e in EVENTS for e in events) or len(set(events)) != len(events))
            or ca is not None
            and (not isinstance(ca, str) or not Path(ca).is_absolute())
        ):
            raise ValueError("Invalid notifier profile")
        host, _, target = url[8:].partition("/")
        self.origin = cloud.origin("https://" + host)
        if target and not all(
            re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", s) for s in target.split("/")
        ):
            raise ValueError("Invalid notifier endpoint")
        self.target = "/" + target
        self.tls = ssl.create_default_context(cafile=ca)
        self.events = events
        self.pending = queue.Queue(maxsize=8)
        self.stats = {}
        self.stamp = -1
        self.observe(initial)

    def public(self):
        return {
            "name": "plus4",
            "url": "jsons://redacted",
            "title": "Plus4",
            "body": None,
            "body_format": "text",
            "events": self.events.copy(),
            "attach": None,
        }

    def observe(self, sample):
        if sample["eventtime"] < self.stamp:
            return
        current = sample["status"].get("print_stats")
        if not isinstance(current, dict) or current.get("state") not in (
            "standby",
            "printing",
            "paused",
            "complete",
            "cancelled",
            "error",
        ):
            return
        event = transition(self.stats, current)
        self.stats = {key: current.get(key) for key in ("state", "filename", "total_duration")}
        self.stamp = sample["eventtime"]
        if event and ("*" in self.events or event in self.events):
            with contextlib.suppress(queue.Full):
                self.pending.put_nowait((time.monotonic(), event))

    def run(self, stop):
        while not stop.is_set():
            try:
                stamp, event = self.pending.get(timeout=0.2)
            except queue.Empty:
                continue
            if stop.is_set() or time.monotonic() - stamp > 30:
                continue
            try:
                self.post(event)
            except (OSError, http.client.HTTPException, ValueError):
                print("Print notification unavailable", file=sys.stderr)

    def post(self, event):
        payload = {"version": "1.0", "title": "Plus4", "message": event, "type": "info"}
        with contextlib.closing(
            http.client.HTTPSConnection(
                self.origin.hostname, self.origin.port, context=self.tls, timeout=5
            )
        ) as connection:
            connection.request(
                "POST",
                self.target,
                json.dumps(payload).encode(),
                {"Content-Type": "application/json"},
            )
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise ValueError("Notification declined")
