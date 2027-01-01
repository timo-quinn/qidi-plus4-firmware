"""Read-only local file browser for the commissioned 2.1.3 panel."""

import json
import os
import re
import tempfile
import time
from pathlib import Path

CATALOG = "panel-library.json"
LIMIT = 3 * 1024**2


def publish(work, instance, library):
    with library.connect() as db:
        db.execute("BEGIN")
        jobs = [name for (name,) in db.execute("SELECT name FROM jobs ORDER BY name")]
        folders = [name for (name,) in db.execute("SELECT name FROM folders ORDER BY name")]
    data = json.dumps([instance, time.monotonic(), jobs, folders], ensure_ascii=False).encode()
    if len(data) > LIMIT:
        raise ValueError("Oversized panel library")
    with tempfile.TemporaryDirectory(dir=work) as directory:
        path = Path(directory) / "catalog"
        path.write_bytes(data)
        path.chmod(0o600)
        path.replace(work / CATALOG)


def read(work, status):
    if (
        status.get("webhooks", {}).get("state") != "ready"
        or status.get("print_stats", {}).get("state") not in ("standby", "complete", "cancelled")
        or status.get("pause_resume", {}).get("is_paused") is not False
        or status.get("virtual_sdcard", {}).get("is_active") is not False
        or status.get("plus4_panel", {}).get("job") != 0
    ):
        return None
    try:
        path = work / CATALOG
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size > LIMIT:
                return None
            instance, stamp, jobs, folders = json.loads(source.read(LIMIT + 1))
        if (
            not instance
            or instance != status["plus4_handover"]["instance"]
            or not 0 <= time.monotonic() - stamp < 8
            or not all(
                isinstance(items, list)
                and len(items) <= 256
                and all(isinstance(n, str) for n in items)
                for items in (jobs, folders)
            )
        ):
            return None
        return jobs, folders
    except (KeyError, OSError, ValueError, TypeError, RecursionError):
        return None


def label(value):
    return re.sub(r"[^a-zA-Z0-9 ._+()/-]", "_", value)[:40]


class Browser:
    def __init__(self):
        self.folder = ""
        self.index = 0
        self.rows = None

    def entries(self, catalog):
        jobs, folders = catalog
        dirs = set()
        files = []
        for name in jobs + folders:
            if name.startswith(self.folder):
                child, slash, _ = name[len(self.folder) :].partition("/")
                if slash or name in folders:
                    dirs.add(child)
                else:
                    files.append(child)
        return [(name, True) for name in sorted(dirs)] + [(name, False) for name in files]

    def render(self, catalog, widget):
        rows = self.entries(catalog)
        if self.folder and not rows and self.folder[:-1] not in catalog[1]:
            self.folder = ""
            self.index = 0
            rows = self.entries(catalog)
        if widget is not None and rows == self.rows:
            if widget == 6:
                self.folder = ""
                self.index = 0
            elif widget == 8:
                self.folder = self.folder[:-1].rpartition("/")[0]
                if self.folder:
                    self.folder += "/"
                self.index = 0
            elif widget in (9, 10):
                self.index += 1 if widget == 10 else -1
            elif 0 <= widget < 6 and self.index * 6 + widget < len(rows):
                name, folder = rows[self.index * 6 + widget]
                if folder:
                    self.folder += name + "/"
                    self.index = 0
        self.rows = self.entries(catalog)
        self.index = max(0, min(self.index, (len(self.rows) - 1) // 6))
        lines = ["vis q1,0", f't6.txt="/{label(self.folder)}"']
        shown = self.rows[self.index * 6 :][:6]
        for row in range(6):
            if row < len(shown):
                name, folder = shown[row]
                normal, pressed = (18, 19) if folder else (15, 16)
            else:
                name, normal, pressed = "", 13, 13
            lines.extend(
                (f't{row}.txt="{label(name)}"', f"b{row}.picc={normal}", f"b{row}.picc2={pressed}")
            )
        for button, enabled in (
            (8, bool(self.folder)),
            (9, self.index > 0),
            (10, (self.index + 1) * 6 < len(self.rows)),
        ):
            normal, pressed = (15, 16) if enabled else (18, 18)
            lines.extend((f"b{button}.picc={normal}", f"b{button}.picc2={pressed}"))
        return lines


def browse(session, port, status, deadline, stop, report, catalog, opening):
    from unofficial.screen import actions, bench
    from unofficial.screen.protocol import END, PAGE_QUERY

    def write(frame):
        if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
            raise ValueError("Interrupted library refresh")
        if port.write(frame) != len(frame):
            raise OSError("Short library refresh")

    if opening:
        session.browser = Browser()
        write(b"page 4" + END)
    write(PAGE_QUERY)
    if port.read(5) != b"\x66\x04" + END:
        raise ValueError("Unconfirmed library page")
    if not catalog or report.get("widget") == 33:
        # Reuse the home page's paired idle-to-print checks before leaving the browser.
        destination = actions.follow_job(session.confirmed, 3, status) or 3
        page, count = bench._refresh(
            port,
            session.panel,
            status,
            deadline=deadline,
            stop=stop,
            seen=session.seen,
            session=session,
            navigate=destination,
        )
        session.browser = None
    else:
        lines = session.browser.render(catalog, report.get("widget"))
        for line in lines:
            write(line.encode("ascii") + END)
        page, count = 4, len(lines)
        session.page = 4
    session.confirmed = status["plus4_panel"]
    report.update(page=page, properties=count)
    return report


def refresh(session, port, work, stop, sample):
    from unofficial.screen.protocol import END

    touches = []
    while port.in_waiting:
        if len(touches) >= 2:
            raise ValueError("Ambiguous file selection")
        packet = port.read(7)
        if (
            len(packet) != 7
            or packet[:2] != b"\x65\x04"
            or packet[2] not in (*range(11), 33)
            or packet[3] not in (0, 1)
            or packet[4:] != END
        ):
            raise ValueError("Unexpected file browser event")
        touches.append(packet[2:4])
    previous = session.stamp
    session.stamp, status, deadline = sample(previous)
    catalog = read(work, status)
    report = {
        "events": ["touch"] * len(touches),
        "action": None,
        "sleeping": False,
        "box": None,
        "initialized": False,
    }
    if (
        touches
        and touches[0][1] == 1
        and (len(touches) == 1 or touches[1] == bytes([touches[0][0], 0]))
        and session.confirmed == status.get("plus4_panel")
        and 0 < session.stamp - previous <= 2
    ):
        report["widget"] = touches[0][0]
    return browse(session, port, status, deadline, stop, report, catalog, False)
