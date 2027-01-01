"""Moonraker internal announcements for the current local service session."""

import re
import secrets
import threading
import time

if __package__:
    from . import run_log
    from .job_library import Failure
else:
    import run_log
    from job_library import Failure


MESSAGES = {
    "interrupted": (
        "Print interrupted",
        "Inspect the printer and part before starting another job. Check power-loss status locally if recovery is enabled.",
    ),
    "box": (
        "Box service stopped",
        "Inspect the filament path and check the controller fault before continuing.",
    ),
    "climate": (
        "Box sensor unavailable",
        "Check Box 1 temperature and humidity readings and both heater probes before using the Box.",
    ),
    "storage": (
        "Print history unavailable",
        "Check persistent storage and the print service before relying on recovery records.",
    ),
}


def active(status):
    service = status["plus4_handover"]
    colour = service.get("colour") or {}
    feed = service.get("feed") or {}
    if colour.get("phase") == "fault" or feed.get("phase") == "fault":
        yield "box", colour.get("fault_id")
    environment = service.get("box_environment")
    if environment:
        sensors = environment.get("sensors", {})
        faults = tuple(
            (k, sensors.get(k))
            for k in ("air", "a", "b")
            if sensors.get(k) not in ("pending", "ok")
        )
        if faults:
            yield "climate", faults
    log = status.get("plus4_run_log") or {}
    if log.get("storage") == "fault":
        yield "storage", None
    recent = log.get("recent")
    if isinstance(recent, list) and recent:
        try:
            latest = next(run_log.decode(recent[-1:]))
        except ValueError:
            return
        if latest.outcome == "interrupted":
            yield "interrupted", latest[:2]


def entry(kind):
    title, description = MESSAGES[kind]
    return {
        "entry_id": "plus4/" + secrets.token_hex(12),
        "url": "",
        "title": title,
        "description": description,
        "priority": "high",
        "date": time.time(),
        "dismissed": False,
        "date_dismissed": None,
        "dismiss_wake": None,
        "source": "internal",
        "feed": "plus4",
    }


class Announcements:
    """Only active local incidents. A dismissal never acknowledges a printer fault."""

    def __init__(self, events):
        self.events = events
        self.current = {}
        self.lock = threading.RLock()
        self.stamp = -1

    def entries(self, include=True):
        with self.lock:
            rows = [
                dict(row) for _, row in self.current.values() if include or not row["dismissed"]
            ]
            return sorted(rows, key=lambda r: r["date"], reverse=True)

    def observe(self, report):
        with self.lock:
            if report["eventtime"] < self.stamp:
                return False
            self.stamp = report["eventtime"]
            updated = {}
            for kind, identity in active(report["status"]):
                old = self.current.get(kind)
                updated[kind] = old if old and old[0] == identity else (identity, entry(kind))
            if updated == self.current:
                return False
            self.current = updated
            self.events.publish("notify_announcement_update", {"entries": self.entries()})
            return True

    def studio_changes(self, previous):
        # Reconcile our own codes on connection, including stale errors
        # that cleared while the desktop was offline. Dismissals are local to Fluidd.
        with self.lock:
            current = {kind: row["entry_id"] for kind, (_, row) in self.current.items()}
        for kind, (title, description) in MESSAGES.items():
            incident = current.get(kind)
            if kind in previous and previous[kind] == incident:
                continue
            previous[kind] = incident
            yield {
                "event": "update" if incident else "remove",
                "results": {
                    "error_code": "PLUS4-" + kind.upper(),
                    "error_message": title,
                    "error_type": 1,
                    "error_weight": 1,
                    "error_popup": False,
                    # The desktop reader uses this spelling.
                    "prossess_message": description,
                },
            }

    def wake(self, now):
        with self.lock:
            for _, row in self.current.values():
                if row["dismiss_wake"] is not None and row["dismiss_wake"] <= now:
                    row.update(dismissed=False, date_dismissed=None, dismiss_wake=None)
                    self.events.publish("notify_announcement_wake", {"entry_id": row["entry_id"]})

    def dismiss(self, params):
        key = params.get("entry_id")
        if not isinstance(key, str) or not key or set(params) - {"entry_id", "wake_time"}:
            raise Failure(400, "Expected an announcement ID and optional delay")
        delay = None
        if "wake_time" in params:
            value = params["wake_time"]
            if type(value) not in (str, int) or not re.fullmatch("[1-9][0-9]{0,8}", str(value)):
                raise Failure(400, "Expected positive seconds")
            delay = int(value)
        with self.lock:
            for _, row in self.current.values():
                if row["entry_id"] != key:
                    continue
                result = {"entry_id": key}
                if not row["dismissed"]:
                    now = time.time()
                    row.update(
                        dismissed=True,
                        date_dismissed=now,
                        dismiss_wake=now + delay if delay else None,
                    )
                    self.events.publish("notify_announcement_dismissed", result)
                return result
        raise Failure(404, "Unknown announcement")
