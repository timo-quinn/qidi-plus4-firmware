"""2.1.3 More preferences and short, non-blocking job notices."""

import json
import re
from pathlib import Path

if __package__:
    from . import panel_images, printctl
else:
    import panel_images
    import printctl


def valid(view):
    return view is None or (
        isinstance(view, dict)
        and set(view) == {"route", "serial", "sound", "icons", "pla", "abs"}
        and isinstance(view["route"], str)
        and re.fullmatch("tmp[a-z0-9_]{8}", view["route"])
        and type(view["serial"]) is int
        and view["serial"] >= 0
        and all(type(view[key]) is bool for key in ("pla", "abs", "sound"))
        and (view["icons"] is None or type(view["icons"]) is bool)
    )


def properties(view):
    # Stock widget 11 changes picture refresh, rendered on b9.
    for button, enabled in (
        (7, view["sound"]),
        (9, view["icons"]),
        (10, view["pla"] or view["abs"]),
    ):
        if enabled is not None:
            yield f"b{button}.picc={108 if enabled else 107}"
            yield f"b{button}.picc2={110 if enabled else 109}"
        yield f"vis b{button},{int(enabled is not None)}"
    # No startup wizard or factory restore on this page.
    yield "vis b6,0"
    yield "vis b8,0"


def notice_type(metadata):
    material = re.split("[,;]", metadata.get("filament_type") or "", 1)[0].strip()
    material = (material or metadata.get("filament_name", "")).lower()
    if "pla" in material or "petg" in material:
        return 6
    if "abs" in material:
        return 7
    return None


def printing(status, source):
    return (
        status["webhooks"].get("state") == "ready"
        and status["plus4_handover"].get("panel") == "connected"
        and status["print_stats"].get("filename") == source
        and status["print_stats"].get("state") == "printing"
        and status["virtual_sdcard"].get("is_active") is True
        and status["pause_resume"].get("is_paused") is False
        and status.get("plus4_job", {}).get("checked") is True
        and status.get("plus4_job", {}).get("ok") is True
    )


def lookup(work, browser, status):
    """Only the exact locally submitted panel request and frozen SD file."""
    if not browser.request or not browser.more_view or browser.more_view["route"] != browser.route:
        return None
    try:
        record = json.loads(panel_images.read(work / browser.route / "material-notice", 512))
        if not isinstance(record, list) or len(record) != 5:
            return None
        request, panel, source, page, instance = record
        if (
            request == browser.request
            and panel == status["plus4_panel"]["instance"]
            and instance == status["plus4_handover"]["instance"]
            and type(page) is int
            and page in (6, 7)
            and isinstance(source, str)
            and re.fullmatch(r"tmp[a-z0-9_]{8}\.gcode", source)
            and printing(status, source)
        ):
            return page, source
    except (ValueError, OSError, TypeError, KeyError):
        pass
    return None


class Controller:
    def __init__(self, server, icons, chime):
        self.server = server
        self.route = Path(server.inbox.name)
        self.icons = icons
        self.chime = chime
        self.observed = None
        self.pending = None
        with server.library.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS panel_options (
                id INTEGER PRIMARY KEY CHECK(id=1), serial INTEGER NOT NULL,
                pla INTEGER NOT NULL, abs INTEGER NOT NULL, icons INTEGER NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO panel_options VALUES(1,0,1,1,1)")

    def observe(self, sample):
        # Only the system Python bridge links SQLite. Klippy imports the
        # display helpers in this module with its smaller ARM64 runtime.
        import sqlite3

        if not self.chime:
            return
        previous, self.observed = self.observed, None
        status = sample["status"]
        stats = status.get("print_stats", {})
        name = stats.get("filename")
        if (
            status.get("webhooks", {}).get("state") != "ready"
            or status.get("plus4_handover", {}).get("panel") != "connected"
            or not isinstance(name, str)
            or not re.fullmatch(r"tmp[a-z0-9_]{8}\.gcode", name)
        ):
            return
        if stats.get("state") in ("printing", "paused"):
            self.observed = name
        elif name == previous and stats.get("state") in ("complete", "cancelled"):
            try:
                if not self.snapshot()["sound"]:
                    return
                printctl.request(
                    self.server.work,
                    "plus4/chime",
                    filename=name,
                    instance=self.server.instance,
                    sample=sample["eventtime"],
                    timeout=2,
                )
            except (RuntimeError, ValueError, OSError, sqlite3.Error):
                pass  # Never retry an uncertain output or interrupt local supervision.

    def snapshot(self, db=None):
        if db is None:
            with self.server.library.connect() as conn:
                return self.snapshot(conn)
        serial, pla, abs_enabled, icons, sound = db.execute(
            """SELECT serial,pla,abs,icons,
                coalesce((SELECT value FROM client_config WHERE name='general.sound'),'1')
                FROM panel_options WHERE id=1"""
        ).fetchone()
        return {
            "route": self.route.name,
            "serial": serial,
            "pla": bool(pla),
            "abs": bool(abs_enabled),
            "icons": bool(icons) if self.icons else None,
            "sound": sound == "1",
        }

    def toggle(self, widget, expected):
        with self.server.library.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            view = self.snapshot(db)
            if not valid(expected) or view != expected or type(widget) is not int:
                raise ValueError("Stale panel preference")
            if widget == 7:
                db.execute(
                    "INSERT OR REPLACE INTO client_config VALUES('general.sound',?)",
                    ("0" if view["sound"] else "1",),
                )
            elif widget == 10:
                enable = int(not (view["pla"] or view["abs"]))
                db.execute("UPDATE panel_options SET pla=?, abs=?", (enable, enable))
            elif widget == 11 and self.icons:
                db.execute("UPDATE panel_options SET icons=1-icons")
            else:
                raise ValueError("Unsupported panel preference")
            db.execute("UPDATE panel_options SET serial=serial+1")

    def stage(self, request, panel, source, metadata):
        self.pending = None
        page = notice_type(metadata)
        if not page:
            return
        view = self.snapshot()
        if not view["pla" if page == 6 else "abs"]:
            return
        data = [request, panel, source, page, self.server.instance]
        panel_images.replace(self.route / "material-notice", json.dumps(data).encode())
        self.pending = request, panel, source, page, view["serial"]

    def suppress(self, reference, panel, job, stamp):
        if not self.pending or type(job) is not int or job <= 0:
            raise ValueError
        request, owner, source, page, serial = self.pending
        if reference != request or panel != owner:
            raise ValueError
        sample = self.server.read_status(
            {
                "plus4_handover": ["instance", "panel"],
                "plus4_panel": None,
                "webhooks": ["state"],
                "print_stats": ["filename", "state"],
                "virtual_sdcard": ["is_active"],
                "pause_resume": ["is_paused"],
                "plus4_job": ["checked", "ok"],
            }
        )
        status = sample["status"]
        if (
            not 0 <= sample["eventtime"] - stamp < 2
            or not printing(status, source)
            or status["plus4_panel"] != {"profile": "2.1.3", "instance": panel, "job": job}
        ):
            raise ValueError
        with self.server.library.connect() as db:
            column = "pla" if page == 6 else "abs"
            if (
                db.execute(
                    f"UPDATE panel_options SET {column}=0,serial=serial+1 WHERE serial=?", (serial,)
                ).rowcount
                != 1
            ):
                raise ValueError
        self.pending = None
