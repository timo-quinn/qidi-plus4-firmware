"""Moonraker internal announcements for the current local service session."""

import contextlib
import http.client
import json
import re
import secrets
import ssl
import threading
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

if __package__:
    from . import incidents, run_log
    from .job_library import Failure
else:
    import incidents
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
    "preparation": (
        "Printer preparation stopped",
        "Check the bed, probe and printer state before retrying.",
    ),
    "panel": (
        "Touchscreen disconnected",
        "Check the printer locally. The print may still be running.",
    ),
    "print": (
        "Print failed",
        "Inspect the part and check the local Klipper log before retrying.",
    ),
}


def active(status):
    service = status["plus4_handover"]
    for fault in incidents.faults(service, status.get("print_stats", {})):
        yield fault.kind, fault
    if service.get("panel") == "fault":
        yield "panel", service.get("instance")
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


def entry(kind, identity):
    title, description = MESSAGES[kind]
    if isinstance(identity, incidents.Fault):
        description = identity.label + ". " + description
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


def feed_entries(name, data):
    """Public plain-text RSS. Keep remote entries outside the incident namespace."""
    if len(data) > 65536:
        raise ValueError
    xml = data.decode("utf8")
    if "<!DOCTYPE" in xml.upper() or "\0" in xml:
        raise ValueError
    root = ElementTree.fromstring(xml)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise ValueError
    rows = {}
    for item in channel.findall("item"):
        key = item.findtext("guid", "")
        title = item.findtext("title", "")
        text = item.findtext("description", "")
        link = item.findtext("link", "")
        url = urlsplit(link)
        if (
            not key.startswith(name + "/")
            or len(key) > 192
            or key in rows
            or not title
            or any(c in key + title + text + link + item.findtext("category", "") for c in "<>\x00")
            or (
                link
                and (
                    url.scheme != "https"
                    or not url.hostname
                    or url.username is not None
                    or not re.fullmatch(r'[^\s"\x27\\]+', link)
                )
            )
        ):
            raise ValueError
        rows[key] = {
            "entry_id": key,
            "title": title,
            "description": text,
            "url": link,
            "priority": item.findtext("category", "normal"),
            "date": parsedate_to_datetime(item.findtext("pubDate", "")).timestamp(),
            "dismissed": False,
            "date_dismissed": None,
            "dismiss_wake": None,
            "source": "moonlight",
            "feed": name,
        }
    if len(rows) > 32 or len(json.dumps(rows)) > 12000:
        raise ValueError
    return rows


def feed_name(name):
    if not isinstance(name, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,48}", name):
        raise ValueError("Invalid announcement feed")
    return name.lower()


class Feeds:
    """Only fetch explicit requests from one configured origin. Cache by origin."""

    def __init__(self, library, origin, ca):
        self.library = library
        self.origin = origin
        self.tls = ssl.create_default_context(cafile=str(ca) if ca else None)
        self.lock = threading.Lock()
        self.saved = {}
        with library.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS announcement_feeds (origin TEXT,name TEXT,data BLOB,PRIMARY KEY(origin,name))"
            )
            for name, data in db.execute(
                "SELECT name,data FROM announcement_feeds WHERE origin=?", (origin.geturl(),)
            ):
                self.saved[feed_name(name)] = feed_entries(name, data)

    def download(self, name):
        try:
            with contextlib.closing(
                http.client.HTTPSConnection(
                    self.origin.hostname, self.origin.port, timeout=3, context=self.tls
                )
            ) as conn:
                conn.request("GET", "/assets/" + name + ".xml")
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise ValueError
                    data = response.read(65537)
                    if response.length:
                        raise ValueError
            return data, feed_entries(name, data)
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            OverflowError,
            ElementTree.ParseError,
        ):
            raise Failure(502, "Announcement feed unavailable") from None

    def change(self, names, remove=False):
        updates = {} if remove else {n: self.download(n) for n in names}
        with self.library.connect() as db:
            for name in names:
                args = (self.origin.geturl(), name)
                if remove:
                    db.execute("DELETE FROM announcement_feeds WHERE origin=? AND name=?", args)
                else:
                    db.execute(
                        "INSERT OR REPLACE INTO announcement_feeds VALUES(?,?,?)",
                        args + (updates[name][0],),
                    )
        for name in names:
            if remove:
                self.saved.pop(name)
            else:
                self.saved[name] = updates[name][1]


class Announcements:
    """A dismissal never acknowledges a printer fault."""

    def __init__(self, events):
        self.events = events
        self.current = {}
        self.remote = None
        self.external = {}
        self.lock = threading.RLock()
        self.stamp = -1

    def configure(self, library, origin, ca):
        self.remote = Feeds(library, origin, ca)
        self.sync()

    def feeds(self):
        with self.lock:
            return ["plus4", *sorted(self.external)]

    def sync(self):
        with self.lock:
            incoming = {}
            for name, rows in self.remote.saved.items():
                old = self.external.get(name, {})
                incoming[name] = {}
                for key, row in rows.items():
                    copy = dict(row)
                    if key in old:
                        for field in ("dismissed", "date_dismissed", "dismiss_wake"):
                            copy[field] = old[key][field]
                    incoming[name][key] = copy
            if self.external == incoming:
                return False
            self.external = incoming
            self.events.publish("notify_announcement_update", {"entries": self.entries()})
            return True

    def change(self, method, params):
        if not self.remote:
            raise Failure(403, "Remote announcement feeds disabled")
        if not self.remote.lock.acquire(False):
            raise Failure(409, "Announcement refresh in progress")
        try:
            if method == "refresh":
                if any(name not in self.remote.saved for name in params):
                    raise Failure(404, "Unknown announcement feed")
                self.remote.change(params)
                return self.sync()
            if set(params) != {"name"}:
                raise ValueError
            name = feed_name(params["name"])
            if method == "POST":
                if name in self.feeds():
                    return {"feed": name, "action": "skipped"}
                if len(self.remote.saved) >= 4:
                    raise Failure(409, "Announcement feed limit reached")
                action = "added"
            else:
                if name not in self.remote.saved:
                    raise Failure(404, "Unknown removable feed")
                action = "removed"
            self.remote.change([name], method == "DELETE")
            self.sync()
            return {"feed": name, "action": action}
        finally:
            self.remote.lock.release()

    def rows(self):
        for _, row in self.current.values():
            yield row
        for feed in self.external.values():
            yield from feed.values()

    def entries(self, include=True):
        with self.lock:
            rows = [dict(row) for row in self.rows() if include or not row["dismissed"]]
            return sorted(rows, key=lambda r: r["date"], reverse=True)

    def observe(self, report):
        with self.lock:
            if report["eventtime"] < self.stamp:
                return False
            self.stamp = report["eventtime"]
            updated = {}
            for kind, identity in active(report["status"]):
                old = self.current.get(kind)
                updated[kind] = (
                    old if old and old[0] == identity else (identity, entry(kind, identity))
                )
            if updated == self.current:
                return False
            self.current = updated
            self.events.publish("notify_announcement_update", {"entries": self.entries()})
            return True

    def studio_changes(self, previous):
        # Reconcile our own codes on connection, including stale errors
        # that cleared while the desktop was offline. Dismissals are local to Fluidd.
        with self.lock:
            current = {kind: row for kind, (_, row) in self.current.items()}
        for kind, (title, description) in MESSAGES.items():
            row = current.get(kind)
            incident = row["entry_id"] if row else None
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
                    "prossess_message": row["description"] if row else description,
                },
            }

    def wake(self, now):
        with self.lock:
            for row in self.rows():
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
            for row in self.rows():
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
