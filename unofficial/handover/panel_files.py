"""Local job browser and preview for the commissioned 2.1.3 panel."""

import json
import os
import re
import socket
import tempfile
import time
import uuid
from pathlib import Path
from typing import NamedTuple

if __package__:
    from . import panel_images
else:
    import panel_images

CATALOG = "panel-library.json"
LIMIT = 4 * 1024**2


class Catalog(NamedTuple):
    jobs: dict
    folders: list
    route: str
    recording: object
    response: list
    usb: object
    pictures: str = ""
    materials: object = None
    levelling: bool = False


def publish(
    work,
    instance,
    library,
    route="",
    recording=None,
    response=None,
    media=None,
    pictures="",
    materials=None,
    levelling=False,
):
    with library.connect() as db:
        db.execute("BEGIN")
        jobs = {
            name: [revision, json.loads(details).get("estimated_time")]
            for name, revision, details in db.execute(
                "SELECT name,id,details FROM jobs ORDER BY name"
            )
        }
        folders = [name for (name,) in db.execute("SELECT name FROM folders ORDER BY name")]
    online = media.online if media else None
    if online:
        with media.library.connect() as db:
            jobs.update(
                {
                    name: [revision, json.loads(details).get("estimated_time")]
                    for name, revision, details in db.execute(
                        "SELECT name,id,details FROM jobs ORDER BY name"
                    )
                }
            )
    data = json.dumps(
        [
            instance,
            time.monotonic(),
            Catalog(
                jobs,
                folders,
                route,
                recording,
                response or [],
                online,
                pictures,
                materials,
                levelling,
            ),
        ],
        ensure_ascii=False,
    ).encode()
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
            instance, stamp, record = json.loads(source.read(LIMIT + 1))
            catalog = Catalog(*record)
            jobs, folders = catalog.jobs, catalog.folders
        if (
            not instance
            or instance != status["plus4_handover"]["instance"]
            or not 0 <= time.monotonic() - stamp < 8
            or not isinstance(jobs, dict)
            or not isinstance(folders, list)
            or len(jobs) > 512
            or catalog.usb is not None
            and type(catalog.usb) is not bool
            or len(folders) > 256
            or not all(isinstance(n, str) for n in folders)
            or not all(
                isinstance(value, list)
                and len(value) == 2
                and re.fullmatch("[a-f0-9]{32}", value[0])
                and (value[1] is None or type(value[1]) is int and 0 < value[1] < 100000000)
                for value in jobs.values()
            )
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.pictures)
            or type(catalog.levelling) is not bool
            or not isinstance(catalog.response, list)
            or catalog.recording is not None
            and type(catalog.recording) is not bool
        ):
            return None
        return catalog
    except (KeyError, OSError, ValueError, TypeError, RecursionError):
        return None


def label(value):
    return re.sub(r"[^a-zA-Z0-9 ._+()/-]", "_", value)[:40]


class Browser:
    def __init__(self):
        self.root = ""
        self.folder = ""
        self.index = 0
        self.rows = None
        self.selection = None
        self.request = None
        self.notice = None
        self.until = 0
        self.route = None
        self.transfer = None
        self.pictures = ""
        self.level = False
        self.levelling = False

    def available(self, catalog):
        name, revision = self.selection
        return (
            catalog.jobs.get(name, [None])[0] == revision
            and self.route == catalog.route
            and self.pictures == catalog.pictures
            and self.levelling is catalog.levelling
        )

    def preview(self, catalog, preparation=None):
        name, _ = self.selection
        seconds = catalog.jobs[name][1]
        estimate = f"{seconds // 3600}h{seconds // 60 % 60}m" if seconds else ""
        if self.request and catalog.response[:1] == [self.request] and len(catalog.response) == 2:
            # Never render arbitrary data from a response as a serial command.
            if catalog.response[1] == "updated":
                self.request = self.notice = None
            elif catalog.response[1] == "declined":
                self.notice = "Check setup"
            elif catalog.response[1] == "accepted":
                self.notice = "Starting"
            elif catalog.response[1] == "preparing" and self.level:
                self.notice = "Preparing"
                if preparation and preparation.get("phase") in ("running", "dispatching"):
                    self.notice = {
                        "home": "Homing",
                        "tram": "Tramming",
                        "home-z": "Homing Z",
                        "mesh": "Probing",
                        "entry": "Approach",
                        "feed": "Feeding",
                        "start": "Starting",
                    }.get(preparation.get("step"), "Preparing")
        note = self.notice
        if not self.route or label(name) != name:
            note = "Read only"
        elif not note and time.monotonic() >= self.until:
            note = "Reselect"
        elif not note and self.level:
            note = "Level"
        timing = " / ".join(v for v in (estimate, note) if v) or "-"
        self.display_recording = catalog.recording
        normal, pressed = (25, 22) if catalog.recording else (24, 23)
        return [
            f't1.txt="{label(name)}"',
            f't2.txt="{timing}"',
            f"b3.picc={normal}",
            f"b3.picc2={pressed}",
            "b2.picc=25" if self.level else "b2.picc=24",
            "b2.picc2=22" if self.level else "b2.picc2=23",
        ]

    def submit(self, work, catalog, widget, panel, stamp):
        name, revision = self.selection
        if (
            self.request
            or not self.route
            or label(name) != name
            or time.monotonic() >= self.until
            or self.display_recording is not catalog.recording
            or widget not in (1, 2, 3)
            or (widget == 3 and catalog.recording is None)
        ):
            return
        if widget == 2:
            if self.levelling:
                self.level = not self.level
            return
        self.request = uuid.uuid4().hex
        self.notice = "Check status"
        data = [
            self.request,
            stamp,
            panel["instance"],
            name,
            revision,
            "record" if widget == 3 else "level-start" if self.level else "start",
            catalog.recording,
        ]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
                channel.setblocking(False)
                channel.sendto(json.dumps(data).encode(), str(work / self.route / "panel.sock"))
                self.notice = "Requested"
        except OSError:
            pass  # Never retry a print request, even on a lost reply.

    def entries(self, catalog):
        jobs, folders = catalog.jobs, catalog.folders
        dirs = set()
        files = []
        for name in [*jobs, *folders]:
            if not self.root and catalog.usb is not None and name.startswith("USB/"):
                continue
            if self.root and not catalog.usb:
                continue
            if name.startswith(self.folder):
                child, slash, _ = name[len(self.folder) :].partition("/")
                if slash or name in folders:
                    dirs.add(child)
                else:
                    files.append((child, jobs[name][0]))
        return [(name, None) for name in sorted(dirs)] + files

    def render(self, catalog, widget):
        rows = self.entries(catalog)
        if self.folder != self.root and not rows and self.folder[:-1] not in catalog.folders:
            self.folder = self.root
            self.index = 0
            rows = self.entries(catalog)
        if widget is not None and rows == self.rows:
            if widget in (6, 7):
                self.root = "USB/" if widget == 7 else ""
                self.folder = self.root
                self.index = 0
            elif widget == 8 and self.folder != self.root:
                self.folder = self.folder[:-1].rpartition("/")[0]
                if self.folder:
                    self.folder += "/"
                self.index = 0
            elif widget in (9, 10):
                self.index += 1 if widget == 10 else -1
            elif 0 <= widget < 6 and self.index * 6 + widget < len(rows):
                name, revision = rows[self.index * 6 + widget]
                if revision:
                    self.selection = (self.folder + name, revision)
                    self.route = catalog.route
                    self.pictures = catalog.pictures
                    self.levelling = catalog.levelling
                    self.level = False
                    self.until = time.monotonic() + 60
                    self.notice = self.request = None
                    return self.preview(catalog)
                else:
                    self.folder += name + "/"
                    self.index = 0
        self.rows = self.entries(catalog)
        self.index = max(0, min(self.index, (len(self.rows) - 1) // 6))
        path = "NO USB" if self.root and not catalog.usb else "/" + label(self.folder)
        lines = ["vis q1,0", f't6.txt="{path}"']
        normal, pressed = (18, 17) if self.root else (15, 16)
        for tab in (6, 7):
            lines.extend((f"b{tab}.picc={normal}", f"b{tab}.picc2={pressed}"))
        shown = self.rows[self.index * 6 :][:6]
        for row in range(6):
            if row < len(shown):
                name, revision = shown[row]
                normal, pressed = (15, 16) if revision else (18, 19)
            else:
                name, normal, pressed = "", 13, 13
            lines.extend(
                (f't{row}.txt="{label(name)}"', f"b{row}.picc={normal}", f"b{row}.picc2={pressed}")
            )
        for button, enabled in (
            (8, self.folder != self.root),
            (9, self.index > 0),
            (10, (self.index + 1) * 6 < len(self.rows)),
        ):
            normal, pressed = (15, 16) if enabled else (18, 18)
            lines.extend((f"b{button}.picc={normal}", f"b{button}.picc2={pressed}"))
        return lines


def box_available(status):
    box = status.get("plus4_box box1", {})
    return (
        not any(
            name in status
            for name in (
                "box_extras",
                "multi_color_controller",
                "plus4_box box2",
                "plus4_box box3",
                "plus4_box box4",
            )
        )
        and box.get("online") is True
        and isinstance(box.get("present"), list)
        and isinstance(box.get("lane_changes"), list)
        and len(box["present"]) == len(box["lane_changes"]) == 4
        and all(type(bit) is bool for bit in box["present"])
        and all(type(n) is int and n >= 0 for n in box["lane_changes"])
    )


def box_lines(status, materials):
    """Page 114. Only the four verified Box fields, excluding the external spool."""
    box = status["plus4_box box1"]
    lines = []
    for lane, field in enumerate(("t5", "t6", "t13", "t14")):
        label = "?"
        background, foreground = 16904, 65535
        value = materials.get(str(lane)) if isinstance(materials, dict) else None
        if (
            box["present"][lane]
            and isinstance(value, list)
            and len(value) == 3
            and type(value[0]) is int
            and value[0] == box["lane_changes"][lane]
            and isinstance(value[1], str)
            and re.fullmatch("[A-Za-z0-9][A-Za-z0-9 .+_/-]{0,15}", value[1])
            and isinstance(value[2], str)
            and re.fullmatch("#[0-9a-fA-F]{6}", value[2])
        ):
            label = value[1]
            r, g, b = bytes.fromhex(value[2][1:])
            background = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            foreground = 0 if 299 * r + 587 * g + 114 * b >= 128000 else 65535
        lines.extend(
            (
                f"{field}.bco={background}",
                f"{field}.pco={foreground}",
                f'{field}.txt="{label}"',
                f"vis {field},{int(box['present'][lane])}",
            )
        )
    return lines


def browse(
    session, port, status, deadline, stop, report, catalog, opening, work=None, *, box_page=False
):
    from unofficial.screen import actions, bench
    from unofficial.screen.protocol import END, PAGE_QUERY

    def write(frame):
        if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
            raise ValueError("Interrupted library refresh")
        if port.write(frame) != len(frame):
            raise OSError("Short library refresh")

    if opening:
        session.browser = Browser()
        write((b"page 114" if box_page else b"page 4") + END)

    def confirm(page):
        write(PAGE_QUERY)
        if port.read(5) != bytes([102, page]) + END:
            raise ValueError("Unconfirmed library page")

    source = 114 if box_page else 5 if session.browser.selection else 4
    confirm(source)
    if (
        not catalog
        or report.get("widget") == 33
        or box_page
        and (report.get("widget") == 1 or not box_available(status))
    ):
        # Reuse the home page's paired idle-to-print checks before leaving the browser.
        destination = actions.follow_job(session.confirmed, 3, status) or (
            35 if box_page and catalog and report.get("widget") == 1 else 3
        )
        # A runout can pause the SD worker before the first printing sample.
        panel = status["plus4_panel"]
        if (
            session.confirmed
            and session.confirmed["instance"] == panel["instance"]
            and session.confirmed["job"] == 0
            and panel["job"] > 0
            and status["print_stats"]["state"] == "paused"
            and status["virtual_sdcard"]["is_active"] is False
            and status["pause_resume"]["is_paused"] is True
            and status.get("plus4_job", {}).get("checked") is True
            and status["plus4_job"].get("ok") is True
        ):
            destination = 17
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
    elif box_page:
        lines = box_lines(status, catalog.materials)
        for line in lines:
            write(line.encode("ascii") + END)
        session.page = page = 114
        count = len(lines)
    else:
        browser = session.browser
        widget = report.get("widget")
        if source == 5:
            if widget in (0, 35) or not browser.available(catalog):
                browser.selection = None
                lines = browser.render(catalog, None)
            else:
                if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
                    raise ValueError("Interrupted file selection")
                if not browser.request and (widget == 4 or widget == 2 and not browser.levelling):
                    # A disabled option must never silently select another start path.
                    browser.notice = "Fixed profile"
                    browser.until = 0
                browser.submit(work, catalog, widget, status["plus4_panel"], session.stamp)
                lines = browser.preview(catalog, status["plus4_handover"].get("preparation"))
        else:
            lines = browser.render(catalog, widget)
        page = 5 if browser.selection else 4
        if source != page:
            write(f"page {page}".encode("ascii") + END)
            confirm(page)
        for line in lines:
            write(line.encode("ascii") + END)
        count = len(lines)
        if page == 5 and source != page:
            browser.transfer = None
            if catalog.pictures:
                write(b"vis cp0,0" + END)
                write(b"cp0.close()" + END)
                count += 2
                browser.transfer = panel_images.Transfer(
                    work / catalog.pictures, browser.selection[1]
                )
        elif page == 5 and browser.transfer and not browser.request and not report["events"]:

            def emit(command):
                # Let pending touches take precedence over the next image fragment.
                if port.in_waiting or stop.is_set() or bench.monotonic() + 0.25 >= deadline:
                    return False
                frame = command + END
                if port.write(frame) != len(frame):
                    raise OSError("Short panel preview write")
                return True

            count += browser.transfer.send(emit)
            report["picture_pending"] = bool(browser.transfer.image)
        session.page = page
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
        # A release can arrive on the next poll after the confirmed page change.
        if (
            session.page == 114
            and packet == bytes([101, 35, 13, 0]) + END
            and not touches
            and not port.in_waiting
        ):
            break
        if (
            len(packet) != 7
            or packet[:2] != bytes([101, session.page])
            or (
                session.page != 114
                and packet[2]
                not in ((0, 1, 2, 3, 4, 33, 35) if session.page == 5 else (*range(11), 33))
            )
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
    return browse(
        session,
        port,
        status,
        deadline,
        stop,
        report,
        catalog,
        False,
        work,
        box_page=session.page == 114,
    )
