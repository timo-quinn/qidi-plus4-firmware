"""Local job browser and preview for the commissioned 2.1.3 panel."""

import hashlib
import ipaddress
import itertools
import json
import math
import os
import re
import socket
import tempfile
import time
import uuid
from pathlib import Path
from typing import NamedTuple

if __package__:
    from . import panel_accounts, panel_images, panel_more, panel_mqtt, panel_wifi, printing
else:
    import panel_accounts
    import panel_images
    import panel_more
    import panel_mqtt
    import panel_wifi
    import printing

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
    box_route: str = ""
    reload_route: str = ""
    diagnostics_route: str = ""
    network: object = None
    manual_route: str = ""
    adjust_route: str = ""
    adjust_bed: int = 0
    wifi_route: str = ""
    wifi: object = None
    icons: bool = False
    tool_lists: object = None
    pairing: object = None
    network_test: object = None
    more: object = None
    mqtt: object = None
    restart_route: str = ""
    plates: object = None
    accounts: object = None
    updates: object = None

    @property
    def system_route(self):
        return self.diagnostics_route or self.restart_route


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
    box_route="",
    reload_route="",
    diagnostics_route="",
    network=None,
    manual_route="",
    adjust_route="",
    adjust_bed=0,
    wifi_route="",
    wifi=None,
    icons=False,
    job_mapping=False,
    pairing=None,
    network_test=None,
    more=None,
    mqtt=None,
    restart_route="",
    accounts=None,
    updates=None,
):
    tool_lists = {} if job_mapping else None

    plates = {}
    jobs = {}

    def describe(key, fields):
        if job_mapping and fields.get("box_tools"):
            tool_lists[key] = [
                fields["box_tools"],
                fields.get("filament_type", ""),
                fields.get("filament_colour", ""),
            ]
        return fields.get("estimated_time")

    def collect(db):
        db.execute("BEGIN")
        others = {}
        for revision, index, details in db.execute("SELECT job,plate,details FROM plates"):
            others.setdefault(revision, {})[index] = describe(
                panel_images.plate_key(revision, index), json.loads(details)
            )
        for name, revision, details in db.execute("SELECT name,id,details FROM jobs ORDER BY name"):
            fields = json.loads(details)
            if revision in others:
                index = fields["plateindex"]
                estimates = others[revision]
                seconds = estimates[index] = describe(
                    panel_images.plate_key(revision, index), fields
                )
                plates[revision] = dict(sorted(estimates.items(), key=lambda item: int(item[0])))
            else:
                seconds = describe(revision, fields)
            jobs[name] = [revision, seconds]

    with library.connect() as db:
        collect(db)
        folders = [name for (name,) in db.execute("SELECT name FROM folders ORDER BY name")]
    online = media.online if media else None
    if online:
        with media.library.connect() as db:
            collect(db)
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
                box_route,
                reload_route,
                diagnostics_route,
                network,
                manual_route,
                adjust_route,
                adjust_bed,
                wifi_route,
                wifi,
                icons,
                tool_lists,
                pairing,
                network_test,
                more,
                mqtt,
                restart_route,
                plates,
                accounts,
                updates,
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


def valid_estimate(seconds):
    return seconds is None or type(seconds) is int and 0 < seconds < 100000000


def valid_keys(catalog):
    keys = {row[0] for row in catalog.jobs.values()}
    if catalog.plates is not None:
        if not isinstance(catalog.plates, dict):
            return False
        for revision, estimates in catalog.plates.items():
            if (
                revision not in keys
                or not isinstance(estimates, dict)
                or not 2 <= len(estimates) <= 36
            ):
                return False
            previous = 0
            keys.remove(revision)
            for index, seconds in estimates.items():
                if (
                    not re.fullmatch("[1-9][0-9]{0,3}", index)
                    or int(index) <= previous
                    or not valid_estimate(seconds)
                ):
                    return False
                previous = int(index)
                keys.add(panel_images.plate_key(revision, index))
    return (
        catalog.tool_lists is None
        or isinstance(catalog.tool_lists, dict)
        and catalog.tool_lists.keys() <= keys
    )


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
                and valid_estimate(value[1])
                for value in jobs.values()
            )
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.pictures)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.box_route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.reload_route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.diagnostics_route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.restart_route)
            or catalog.restart_route
            and catalog.restart_route != catalog.system_route
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.manual_route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.adjust_route)
            or not re.fullmatch(r"(?:tmp[a-z0-9_]{8})?", catalog.wifi_route)
            or catalog.wifi_route
            and not (catalog.network and "wlan0" in catalog.network)
            or not panel_wifi.valid(catalog.wifi)
            or type(catalog.icons) is not bool
            or not panel_more.valid(catalog.more)
            or not PanelUpdate.valid(catalog.updates)
            or not panel_accounts.valid(catalog.accounts)
            or catalog.accounts is not None
            and not catalog.network
            or not panel_mqtt.valid(catalog.mqtt)
            or catalog.mqtt is not None
            and (not catalog.network or catalog.pairing)
            or catalog.network_test is not None
            and not (
                catalog.network
                and isinstance(catalog.network_test, list)
                and len(catalog.network_test) == 5
                and re.fullmatch(r"tmp[a-z0-9_]{8}", catalog.network_test[0])
                and isinstance(catalog.network_test[1], list)
                and 1 <= len(catalog.network_test[1]) <= 2
                and set(catalog.network_test[1]) <= set(catalog.network)
                and re.fullmatch(r"(?:[a-f0-9]{32})?", catalog.network_test[2])
                and all(
                    v is None or type(v) is int and -1 <= v <= 30000
                    for v in catalog.network_test[3:]
                )
            )
            or catalog.pairing is not None
            and not (
                catalog.network
                and isinstance(catalog.pairing, list)
                and len(catalog.pairing) == 4
                and re.fullmatch("[a-zA-Z0-9 ._-]{0,24}", catalog.pairing[3])
                and re.fullmatch(r"tmp[a-z0-9_]{8}", catalog.pairing[0])
                and re.fullmatch(r"(?:[a-f0-9]{32})?", catalog.pairing[1])
                and catalog.pairing[2]
                in (
                    "idle",
                    "opening",
                    "scan",
                    "used",
                    "confirming",
                    "paired",
                    "revoked",
                    "expired",
                    "failed",
                    "cancelled",
                )
            )
            or not valid_keys(catalog)
            or catalog.tool_lists is not None
            and (
                not catalog.route
                or not all(
                    isinstance(entry, list)
                    and len(entry) == 3
                    and isinstance(entry[0], list)
                    and 1 <= len(entry[0]) <= 16
                    and all(type(i) is int and 0 <= i <= 15 for i in entry[0])
                    and entry[0] == sorted(set(entry[0]))
                    and all(isinstance(s, str) and len(s) <= 256 for s in entry[1:])
                    for entry in catalog.tool_lists.values()
                )
            )
            or (catalog.icons and not catalog.pictures)
            or type(catalog.adjust_bed) is not int
            or catalog.adjust_bed
            and not (catalog.adjust_route and printing.levelling_temperature(catalog.adjust_bed))
            or catalog.network is not None
            and (
                not isinstance(catalog.network, dict)
                or not set(catalog.network) <= {"eth0", "wlan0"}
                or any(
                    ip is not None
                    and (not isinstance(ip, str) or str(ipaddress.IPv4Address(ip)) != ip)
                    for ip in catalog.network.values()
                )
            )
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
        self.archive = None
        self.mapping = None
        self.request = None
        self.pair_route = None
        self.pair_id = None
        self.pair_button = None
        self.test_button = None
        self.test_id = None
        self.more_view = None
        self.more_pending = None
        self.advisory = None
        self.notice = None
        self.until = 0
        self.route = None
        self.bed_limit = 0
        self.transfer = None
        self.pictures = ""
        self.level = False
        self.levelling = False
        self.box = BoxSelection()
        self.settings = BoxSettings()
        self.wifi = panel_wifi.View()
        self.mqtt = panel_mqtt.View()
        self.accounts = panel_accounts.View()
        self.restart_pending = None
        self.update = PanelUpdate()
        self.icons = panel_images.Icons()

    def select(self, catalog, name, revision):
        self.selection = (name, revision)
        self.mapping = None
        self.tool_entry = (
            None if catalog.tool_lists is None else catalog.tool_lists.get(revision, [])
        )
        self.route = catalog.route
        self.more_view = catalog.more
        self.pictures = catalog.pictures
        self.levelling = catalog.levelling
        self.level = False
        self.until = time.monotonic() + 60
        self.notice = self.request = None
        self.icons = panel_images.Icons()

    def available(self, catalog):
        name, revision = self.selection
        identity, index = panel_images.split_key(revision)
        indices = (catalog.plates or {}).get(identity, {})
        return (
            catalog.jobs.get(name, [None])[0] == identity
            and (index in indices if index else not indices)
            and self.route == catalog.route
            and self.pictures == catalog.pictures
            and self.levelling is catalog.levelling
            and self.tool_entry
            == (None if catalog.tool_lists is None else catalog.tool_lists.get(revision, []))
        )

    def preview(self, catalog, preparation=None):
        name, key = self.selection
        revision, index = panel_images.split_key(key)
        seconds = catalog.plates[revision][index] if index else catalog.jobs[name][1]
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
        timing = " / ".join(v for v in (f"P{index}" if index else "", estimate, note) if v) or "-"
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

    def submit(self, work, catalog, widget, panel, stamp, assignment=None):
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
            assignment if assignment is not None else catalog.recording,
        ]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
                channel.setblocking(False)
                channel.sendto(json.dumps(data).encode(), str(work / self.route / "panel.sock"))
                self.notice = "Requested"
        except OSError:
            pass  # Never retry a print request, even on a lost reply.

    def open_job(self, catalog, name, revision):
        if revision in (catalog.plates or {}):
            self.archive = (name, revision, self.index)
            self.index = 0
        else:
            self.select(catalog, name, revision)

    def entries(self, catalog):
        jobs, folders = catalog.jobs, catalog.folders
        if self.archive:
            name, revision, parent = self.archive
            if (
                jobs.get(name, [None])[0] == revision
                and revision in (catalog.plates or {})
                and (not self.root or catalog.usb)
            ):
                return [
                    (f"Plate {index}", panel_images.plate_key(revision, index))
                    for index in catalog.plates[revision]
                ]
            self.archive = None
            self.index = parent
            self.rows = None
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
                self.archive = None
                self.root = "USB/" if widget == 7 else ""
                self.folder = self.root
                self.index = 0
            elif widget == 8 and self.archive:
                self.index = self.archive[2]
                self.archive = None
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
                    self.open_job(
                        catalog, self.archive[0] if self.archive else self.folder + name, revision
                    )
                    if self.selection:
                        return self.preview(catalog)
                else:
                    self.folder += name + "/"
                    self.index = 0
        self.rows = self.entries(catalog)
        self.index = max(0, min(self.index, (len(self.rows) - 1) // 6))
        path = (
            "NO USB"
            if self.root and not catalog.usb
            else "/" + label(self.archive[0] if self.archive else self.folder)
        )
        lines = ["vis q1,0", f't6.txt="{path}"']
        normal, pressed = (18, 17) if self.root else (15, 16)
        for tab in (6, 7):
            lines.extend((f"b{tab}.picc={normal}", f"b{tab}.picc2={pressed}"))
        shown = self.rows[self.index * 6 :][:6]
        if catalog.icons and self.icons.visible and self.icons.view == (catalog.pictures, shown):
            # Keep the overlay visible between polls of an unchanged list.
            lines.pop(0)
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
            (8, self.archive or self.folder != self.root),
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


def external_profile(status):
    service = status["plus4_handover"]
    return "slot" in service and service["slot"] is None and service.get("colour") is None


def material_page(status):
    if box_available(status):
        return 114
    switch = status.get("filament_switch_sensor filament", {})
    if (
        external_profile(status)
        and status["plus4_handover"].get("uart_only") is True
        and switch.get("enabled") is True
        and type(switch.get("filament_detected")) is bool
        and not any(
            name.startswith("plus4_box ")
            or name in ("box_extras", "multi_color_controller", "plus4_box_guard")
            for name in status
        )
    ):
        return 113
    return None


BOX_PROGRESS = {
    "box_start": "Start",
    "box_insert_wait": "Wait",
    "box_insert": "Insert",
    "box_insert_back": "Park",
    "box_insert_settle": "Wait",
    "box_eject": "Eject",
    "box_eject_settle": "Wait",
    "box_feed": "Feed",
    "box_settle": "Wait",
    "box_heat": "Heat",
    "box_purge": "Purge",
    "box_cut": "Cut",
    "box_withdraw": "Out",
    "box_clear": "Clear",
    "box_return": "Back",
    "box_done": "Wait",
}


class BoxSettings:
    """Page 133 renders only confirmed, commissioned preferences."""

    def __init__(self):
        self.view = self.pending = None
        self.until = 0

    def update(self, status, catalog, report, stamp):
        service = status["plus4_handover"]
        colour = service.get("colour") or {}
        enabled = colour.get("auto_reload") if colour.get("automatic") is True else None
        tags = service.get("reader_settings") or {}
        options = {
            4: ("panel-tag-insert", tags.get("insert"), catalog.box_route),
            5: ("panel-tag-boot", tags.get("boot"), catalog.box_route),
            6: ("panel-reload", enabled, catalog.reload_route),
        }
        lines = []
        previous, self.view = self.view, {}
        for widget, (action, value, route) in options.items():
            button = f"b{widget - 1}"
            if type(value) is not bool:
                lines.append(f"vis {button},0")
                continue
            image = 403 if value else 402
            lines.extend([f"{button}.picc={image}", f"{button}.picc2={image}", f"vis {button},1"])
            if (
                route
                and service.get("panel") == "connected"
                and (service.get("colour") is None or colour.get("phase") in ("idle", "ended"))
                and status["virtual_sdcard"].get("file_path") is None
            ):
                self.view[widget] = (route, status["plus4_panel"]["instance"], action, value)
        if self.pending:
            if catalog.response[:1] == [self.pending] or stamp >= self.until:
                self.pending = None
            return lines, None
        selected = self.view.get(report.get("widget"))
        if selected and previous == self.view and not report.get("discard"):
            self.pending = uuid.uuid4().hex
            self.until = stamp + 5
            return lines, [self.pending, stamp, *selected[1:]]
        return lines, None


def send_box(work, route, message):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.setblocking(False)
            channel.sendto(json.dumps(message).encode(), str(work / route / "panel.sock"))
    except OSError:
        pass  # Lost acknowledgements never trigger automatic retries.


class BoxSnapshot(NamedTuple):
    route: str
    panel: str
    evidence: dict
    materials: object
    eject_slots: tuple
    readers: object
    standalone: bool


class BoxSelection:
    """Accept a second press only against the exact view the operator selected."""

    def __init__(self):
        self.view = self.selected = self.request = None
        self.until = 0

    def snapshot(self, status, catalog):
        service = status["plus4_handover"]
        guard = status.get("plus4_box_guard", {})
        colour = service.get("colour") or {}
        box = status["plus4_box box1"]
        loaded = guard.get("slot")
        tool = status.get("toolhead", {}).get("print_time")
        if (
            not catalog.box_route
            or service.get("panel") != "connected"
            or (
                colour.get("standalone") is not True
                and not printing.valid_readers(service.get("reader_map"))
            )
            or (service.get("colour") is not None and colour.get("phase") not in ("idle", "ended"))
            or (service.get("feed") or {}).get("phase") not in (None, "idle")
            or status["virtual_sdcard"].get("file_path") is not None
            or type(tool) not in (int, float)
            or not 0 <= tool < float("inf")
            or guard.get("latched") is not False
            or "slot" not in guard
            or loaded not in (None, "slot0", "slot1", "slot2", "slot3")
            or guard.get("state") != ("armed" if loaded else "disarmed")
            or any(
                type(box.get(k)) is not int or box[k] < 0 for k in ("path_changes", "motion_edges")
            )
        ):
            return None
        return BoxSnapshot(
            catalog.box_route,
            status["plus4_panel"]["instance"],
            printing.box_evidence(box, tool, loaded),
            catalog.materials,
            tuple(colour.get("eject_slots", ())),
            service.get("reader_map"),
            colour.get("standalone") is True,
        )

    def update(self, status, catalog, report, stamp):
        view = self.snapshot(status, catalog)
        previous, self.view = self.view, view
        widget = report.get("widget")
        # Status remains visible on a read-only panel. Only snapshot() can
        # authorise a selection, and it refuses every active or faulted phase.
        colour = status["plus4_handover"].get("colour") or {}
        phase = colour.get("phase")
        slot = colour.get("operation_slot")
        lanes = ("slot0", "slot1", "slot2", "slot3")
        if phase == "fault" and colour.get("fault_phase") in BOX_PROGRESS:
            self.selected = self.request = None
            failed = colour.get("fault_slot")
            return (lanes.index(failed) if failed in lanes else None, "Check")
        if phase in BOX_PROGRESS and slot in lanes:
            self.selected = self.request = None
            return (lanes.index(slot), BOX_PROGRESS[phase])
        if self.request:
            lane, request = self.request
            if catalog.response[:1] == [request] and len(catalog.response) == 2:
                self.request = None
                return (lane, "Sent" if catalog.response[1] == "accepted" else "Check")
            if stamp < self.until:
                return (lane, "Wait")
            self.request = None
            return (lane, "Check")
        if not view or view != previous or report.get("discard"):
            self.selected = None
            return None
        if stamp >= self.until:
            self.selected = None
        evidence = view.evidence
        if widget is not None:
            lane, self.selected = self.selected, None
            if 11 <= widget <= 14 and evidence["present"][widget - 11]:
                self.selected = widget - 11
                self.until = stamp + 10
            elif widget in (2, 3, 4, 71, 72, 73, 74) and lane is not None:
                slot = f"slot{lane}"
                if widget >= 71:
                    allowed = printing.valid_readers(view.readers) and evidence["loaded"] is None
                elif not view.standalone:
                    allowed = False
                elif widget == 2:
                    allowed = slot in view.eject_slots and evidence["loaded"] in (None, slot)
                else:
                    allowed = (widget == 4) == (slot == evidence["loaded"])
                if allowed:
                    self.request = (lane, uuid.uuid4().hex)
                    self.until = stamp + 5
                    return (lane, "Wait")
        if self.selected is not None:
            return (self.selected, f"Sel {self.selected + 1}")
        return None

    def message(self, stamp, widget):
        panel, evidence = self.view.panel, self.view.evidence
        lane, request = self.request
        action = (
            "panel-box-tag"
            if widget in (71, 72, 73, 74)
            else {2: "panel-box-eject", 3: "panel-box-load", 4: "panel-box-unload"}[widget]
        )
        return [request, stamp, panel, action, f"slot{lane}", evidence]


def material_style(value, revision):
    if (
        isinstance(value, list)
        and len(value) == 3
        and type(value[0]) is type(revision)
        and value[0] == revision
        and isinstance(value[1], str)
        and re.fullmatch("[A-Za-z0-9][A-Za-z0-9 .+_/-]{0,15}", value[1])
        and isinstance(value[2], str)
        and re.fullmatch("#[0-9a-fA-F]{6}", value[2])
    ):
        r, g, b = bytes.fromhex(value[2][1:])
        background = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
        foreground = 0 if 299 * r + 587 * g + 114 * b >= 128000 else 65535
        return value[1], background, foreground
    return "?", 16904, 65535


def mapping_evidence(status, materials):
    service = status.get("plus4_handover", {})
    box = status.get("plus4_box box1", {})
    lanes = service.get("lanes")
    present = box.get("present")
    changes = box.get("lane_changes")
    if not (
        service.get("panel") == "connected"
        and (service.get("colour") or {}).get("automatic") is True
        and isinstance(lanes, list)
        and 2 <= len(lanes) <= 4
        and all(type(n) is int and 0 <= n <= 3 for n in lanes)
        and len(lanes) == len(set(lanes))
        and isinstance(present, list)
        and len(present) == 4
        and all(type(v) is bool for v in present)
        and isinstance(changes, list)
        and len(changes) == 4
        and all(
            type(v) is int and v >= 0
            for v in [*changes, box.get("motion_edges"), box.get("path_changes")]
        )
    ):
        return None
    data = [
        status["plus4_panel"]["instance"],
        lanes,
        present,
        changes,
        box["path_changes"],
        box["motion_edges"],
        materials,
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def file_colours(tools, types, colours):
    names = [name.strip() for name in types.split(";")]
    values = [value.strip() for value in colours.split(";")]
    if len(names) != len(values) or not max(tools) < len(names) <= 16:
        return {}
    result = {}
    for tool in tools:
        style = material_style([0, names[tool], values[tool]], 0)
        if style[0] == "?":
            return {}
        result[tool] = (style, bytes.fromhex(values[tool][1:]))
    return result


def closest_lanes(targets, available):
    # At most 4! permutations. Minimise total RGB distance across distinct
    # same-material lanes. A tied or incomplete solution needs manual input.
    ranked = []
    for order in itertools.permutations(available, len(targets)):
        distances = []
        for (style, rgb), lane in zip(targets.values(), order):
            material, actual = available[lane]
            if material != style[0]:
                break
            distances.append(math.sqrt(sum((a - b) ** 2 for a, b in zip(rgb, actual))))
        else:
            ranked.append((math.fsum(distances), order))
    ranked.sort()
    if not ranked or len(ranked) > 1 and math.isclose(ranked[0][0], ranked[1][0]):
        return {}
    return dict(zip(targets, ranked[0][1]))


class MappingPage:
    """2.1.3 page 121. A lane already in use exchanges places with the selected tool."""

    LANE_IDS = ("1A", "1B", "1C", "1D")

    def __init__(self, entry, status, catalog):
        tools, types, colours = entry
        self.targets = file_colours(tools, types, colours)
        self.evidence = mapping_evidence(status, catalog.materials)
        lanes = status["plus4_handover"].get("lanes") or []
        self.tools = tools
        self.selected = None
        self.picks = [-1] * (max(tools) + 1)
        self.labels = {}
        self.shown = {}
        if not self.evidence:
            return
        box = status["plus4_box box1"]
        available = {}
        for i, lane in enumerate(lanes):
            if box["present"][lane]:
                if i in tools and not self.targets:
                    self.picks[i] = lane
                value = (
                    catalog.materials.get(str(lane))
                    if isinstance(catalog.materials, dict)
                    else None
                )
                self.labels[lane] = material_style(value, box["lane_changes"][lane])
                if self.labels[lane][0] != "?":
                    available[lane] = (self.labels[lane][0], bytes.fromhex(value[2][1:]))
        if self.targets:
            for tool, lane in closest_lanes(self.targets, available).items():
                self.picks[tool] = lane

    def ready(self):
        return self.selected is None and all(self.picks[i] in self.labels for i in self.tools)

    def press(self, widget):
        if 11 <= widget <= 26 and widget - 11 in self.tools:
            self.selected = widget - 11
        elif 7 <= widget <= 10 and self.selected is not None and widget - 7 in self.labels:
            lane = widget - 7
            if lane in self.picks:
                self.picks[self.picks.index(lane)] = self.picks[self.selected]
            self.picks[self.selected] = lane
            self.selected = None
        else:
            return False
        return True

    def lines(self):
        # Update changed fields only. Do not turn any label into a command.
        values = {}
        for i in range(16):
            used = i in self.tools
            for field in (f"b{10 + i}", f"t{6 + i}", f"t{22 + i}"):
                values["vis " + field + ","] = int(used)
            if used:
                lane = self.picks[i]
                values[f"tsw b{10 + i},"] = 1
                name, bg, fg = self.targets[i][0] if self.targets else (f"T{i}", 65535, 0)
                if self.selected == i:
                    name, bg, fg = f"T{i}", 65504, 0
                values[f"t{6 + i}.txt="] = f'"{name}"'
                values[f"t{6 + i}.bco="] = bg
                values[f"t{6 + i}.pco="] = fg
                values[f"t{22 + i}.txt="] = f'"{self.LANE_IDS[lane]}"' if lane >= 0 else '"?"'
                _, bg, fg = self.labels.get(lane, ("?", 16904, 65535))
                values[f"t{22 + i}.bco="] = bg
                values[f"t{22 + i}.pco="] = fg
        for lane, lane_id in enumerate(self.LANE_IDS):
            label, bg, _ = self.labels.get(lane, ("-", 48631, 65535))
            active = self.selected is not None and self.picks[self.selected] == lane
            values[f"tsw b{2 + lane},"] = 0
            values[f"tsw b{6 + lane},"] = int(self.selected is not None and lane in self.labels)
            values[f"b{6 + lane}.txt="] = f'"{label}"'
            values[f"b{6 + lane}.pco="] = 65503 if lane in self.labels else 38066
            values[f"b{6 + lane}.picc="] = 400 if active else 397
            values[f"b{6 + lane}.picc2="] = 400 if active else 398
            values[f"t{2 + lane}.txt="] = f'"{lane_id}"'
            values[f"j{lane}.bco="] = bg
            values[f"j{lane}.pco="] = bg
            values[f"vis j{lane},"] = 1
        values["tsw b1,"] = int(self.ready())
        lines = [f"{k}{v}" for k, v in values.items() if self.shown.get(k) != v]
        self.shown = values
        return lines


def external_lines(session, status, materials):
    switch = status.get("filament_switch_sensor filament", {})
    box = status.get("plus4_box box1")
    guard = status.get("plus4_box_guard")
    clear = (box is None or box.get("path_occupied") is False) and (
        not guard
        or guard.get("state") == "disarmed"
        and guard.get("latched") is False
        and guard.get("slot") is None
    )
    detected = switch.get("filament_detected") if switch.get("enabled") is True and clear else None
    value = materials.get("16") if isinstance(materials, dict) else None
    revision = value[0] if isinstance(value, list) and value else None
    label, background, foreground = "?", 16904, 65535
    if isinstance(revision, str) and re.fullmatch("[0-9a-f]{32}", revision):
        if detected is not True:
            # The bridge can lag a panel sample. A return to present must
            # wait for a new assignment, even across a page change.
            session.lost_external = revision
        elif revision != getattr(session, "lost_external", None):
            label, background, foreground = material_style(value, revision)
    if detected is False:
        label = "Empty"
    return [f"t1.bco={background}", f"t1.pco={foreground}", f't1.txt="{label}"', "vis t1,1"]


def box_lines(status, materials, notice=None):
    """Page 114. The four Box fields are independent of the external spool."""
    box = status["plus4_box box1"]
    lines = []
    for lane, field in enumerate(("t5", "t6", "t13", "t14")):
        value = (
            materials.get(str(lane))
            if box["present"][lane] and isinstance(materials, dict)
            else None
        )
        label, background, foreground = material_style(value, box["lane_changes"][lane])
        visible = box["present"][lane]
        if notice and notice[0] in (None, lane):
            label = notice[1]
            if label == "Check":
                background, foreground = 63488, 65535
                # A lost spool must not hide its own fault.
                visible = visible or notice[0] == lane
        lines.extend(
            (
                f"{field}.bco={background}",
                f"{field}.pco={foreground}",
                f'{field}.txt="{label}"',
                f"vis {field},{int(visible)}",
            )
        )
    return lines


SETTINGS_TABS = {0: 21, 1: 62, 2: 29, 3: 31, 4: 32, 5: 33}
SETTINGS_PAGES = (
    *SETTINGS_TABS.values(),
    28,
    51,
    52,
    66,
    105,
    106,
    107,
    *panel_wifi.PAGES,
    *panel_mqtt.PAGES,
    *panel_accounts.PAGES,
)
ADJUST_PAGES = (95, 14, 15, 16, 61)


# Origin, widget and confirmed destination of a delayed release.
NAV_RELEASES = {
    (5, 1, 121),
    (121, 1, 4),
    (121, 2, 5),
    (3, 35, 4),
    (3, 3, 5),
    (3, 36, 95),
    (35, 36, 95),
    (58, 36, 95),
    (95, 1, 14),
    (14, 3, 15),
    (14, 6, 95),
    (61, 3, 95),
    (14, 3, 95),
    (14, 3, 61),
    (35, 35, 4),
    (35, 37, 29),
    (35, 37, 32),
    (58, 35, 4),
    (58, 37, 29),
    (58, 37, 32),
    (3, 1, 62),
    (62, 1, 88),
    (62, 20, 88),
    (88, 6, 62),
    (88, 8, 89),
    (89, 15, 62),
    (89, 12, 90),
    *((89, key, 91) for key in range(6)),
    *((89, key, 93) for key in range(6, 12)),
    *((form, key, 92) for form in (90, 91) for key in (8, 9)),
    (90, 6, 89),
    (91, 6, 89),
    (92, 0, 90),
    (92, 1, 91),
    (93, 1, 89),
    (62, 8, 22),
    (62, 20, 28),
    (62, 20, 105),
    (62, 21, 63),
    (63, 9, 62),
    *((63, key, 108) for key in range(10, 15)),
    *((src, 0, dest) for src in (109, 110) for dest in (62, 63)),
    (62, 22, 106),
    (106, 9, 62),
    (105, 8, 107),
    (105, 9, 62),
    (107, 1, 105),
    (107, 0, 105),
    (28, 9, 62),
    (22, 10, 62),
    (23, 0, 22),
    (27, 0, 22),
    (22, 17, 111),
    (111, 1, 22),
    *((22, key, 23) for key in range(11, 16)),
    (3, 37, 29),
    (3, 37, 32),
    (3, 37, 33),
    (35, 37, 33),
    (58, 37, 33),
    (29, 6, 51),
    (29, 6, 52),
    (32, 6, 66),
    (66, 7, 32),
    (35, 13, 113),
    (35, 13, 114),
    (114, 20, 133),
    (133, 2, 114),
} | {
    (source, key, target)
    for source in (*SETTINGS_TABS.values(), 63, 66, 88, 90, 91, 105, 106)
    for key, target in (*SETTINGS_TABS.items(), (35, 4))
    if source != target
}


def stop_pairing(browser, stamp):
    return [uuid.uuid4().hex, stamp, browser.panel, "pair-stop", browser.pair_id]


def leave_network(work, source, browser, stamp):
    if source == 28 and browser.pair_route:
        send_box(work, browser.pair_route, stop_pairing(browser, stamp))
    elif source == 107 and browser.pair_route:
        send_box(
            work,
            browser.pair_route,
            [uuid.uuid4().hex, stamp, browser.panel, "pair-back", browser.pair_id],
        )
    elif source == 106 and browser.test_button:
        send_box(
            work,
            browser.test_button[0],
            [uuid.uuid4().hex, stamp, browser.panel, "network-back", browser.test_id],
        )


def pairing_page(browser, catalog, session, work, source, widget, write, confirm):
    from unofficial.screen.protocol import END

    route, request, phase, alias = catalog.pairing
    if phase == "paired" or source in (105, 107):
        if source == 28:
            write(b"vis cp0,0" + END)
            write(b"cp0.close()" + END)
            browser.transfer = None
        target = 62
        action = None
        if phase == "paired":
            if source == 62 or (source == 28 and widget is None and request == browser.pair_id):
                browser.pair_route, browser.pair_id = route, request
                target = 105
            elif source in (105, 107) and (browser.pair_route, browser.pair_id) == (route, request):
                if source == 105:
                    if widget == 8:
                        browser.until = time.monotonic() + 15
                        action = "pair-ask"
                        target = 107
                    elif widget is None:
                        target = 105
                elif widget == 1:
                    action = "pair-back"
                    target = 105
                elif time.monotonic() < browser.until and widget is None:
                    target = 107
                elif time.monotonic() < browser.until and widget == 0:
                    action = "pair-drop"
                    target = 105
                    alias = "Stopping reports"
                else:
                    action = "pair-back"
        if target != source:
            write(f"page {target}".encode("ascii") + END)
            confirm(target)
        if action:
            send_box(work, route, [uuid.uuid4().hex, session.stamp, browser.panel, action, request])
        if target == 62:
            browser.pair_id = browser.pair_route = None
            lines = list(network_lines(browser, catalog, None))
        elif target == 105:
            lines = [f't8.txt="{alias}"']
        else:
            lines = []
        for line in lines:
            write(line.encode("ascii") + END)
        return target, len(lines)
    if source == 62:
        browser.pair_route = route
        browser.pair_id = uuid.uuid4().hex
        browser.until = time.monotonic() + 5
        browser.transfer = None
        write(b"page 28" + END)
        confirm(28)
        for command in (
            b"vis cp0,0",
            b"cp0.close()",
            b"vis p0,1",
            b"vis p1,0",
            b"vis t7,0",
            b"vis t8,0",
            b"tm0.en=0",
            b"gm0.en=0",
        ):
            write(command + END)
        send_box(work, route, [browser.pair_id, session.stamp, browser.panel, "pair-open", None])
        return 28, 8

    action = "pair-live"
    count = 0
    if (
        widget is not None
        or (request != browser.pair_id and time.monotonic() >= browser.until)
        or (request == browser.pair_id and phase not in ("opening", "scan", "used", "confirming"))
    ):
        write(b"vis cp0,0" + END)
        write(b"cp0.close()" + END)
        if phase in ("idle", "opening", "scan", "used", "confirming") or request != browser.pair_id:
            send_box(work, route, stop_pairing(browser, session.stamp))
        browser.pair_id = browser.pair_route = browser.transfer = None
        write(b"page 62" + END)
        confirm(62)
        lines = list(network_lines(browser, catalog, None))
        for line in lines:
            write(line.encode("ascii") + END)
        return 62, len(lines) + 2
    if request != browser.pair_id:
        return 28, 0
    if phase == "scan":
        if not browser.transfer:
            try:
                browser.transfer = panel_images.Transfer.qr(work / route, request)
            except (ValueError, OSError):
                return 28, 0
            write(b"vis p0,0" + END)
            count += 1

        def emit(command):
            write(command + END)
            return True

        count += browser.transfer.send(emit)
        if browser.transfer.visible:
            action = "pair-visible"
    elif browser.transfer:
        write(b"vis cp0,0" + END)
        write(b"cp0.close()" + END)
        browser.transfer = None
        count += 2
    send_box(work, route, [uuid.uuid4().hex, session.stamp, browser.panel, action, request])
    return 28, count


def diagnostic_target(browser, catalog):
    selected = getattr(browser, "interface", None)
    test = catalog.network_test
    if test and selected in test[1] and catalog.network.get(selected):
        return test[0], selected, catalog.network[selected]
    return None


def latency_lines(browser, catalog):
    _, interface, _ = browser.test_button
    _, _, request, router, server = catalog.network_test
    if request != browser.test_id:
        router = server = None
    if time.monotonic() >= browser.until:
        router = router if router is not None else -1
        server = server if server is not None else -1
    yield f"q0.picc={355 if router is None else 356}"
    yield "vis t3,1"
    yield "vis t11,0"
    if interface == "wlan0":
        network = catalog.wifi["connected"] if catalog.wifi else None
        yield f't10.txt="WIFI: {network or "wlan0"}"'
    yield f"vis t10,{int(interface == 'wlan0')}"
    yield f"vis t12,{int(interface == 'eth0')}"
    for index, value, pending, label, field, fault in (
        (0, router, 6, 7, 9, 16),
        (1, server, 13, 14, 15, 17),
    ):
        running = value is None and (not index or router is not None)
        ok = value is not None and value > 0
        yield f"vis gm{index},{int(running)}"
        yield f"vis t{pending},{int(running)}"
        yield f"vis t{fault},{int(value == -1)}"
        if ok:
            yield f't{field}.txt="({value}ms)"'
        yield f"vis t{label},{int(ok)}"
        yield f"vis t{field},{int(ok)}"
    yield f"vis t8,{int(router is not None)}"


class PanelUpdate:
    """One local system offer on the stock offline update confirmation page."""

    def __init__(self):
        self.shown = self.selected = self.pending = None
        self.ready = False
        self.result = ""
        self.until = 0

    @staticmethod
    def valid(value):
        if value is None:
            return True
        return (
            isinstance(value, list)
            and len(value) == 4
            and re.fullmatch(r"tmp[a-z0-9_]{8}", value[0])
            and (
                value[1:] == ["", "", ""]
                or (
                    re.fullmatch("[a-f0-9]{32}", value[1])
                    and all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,15}", v) for v in value[2:])
                )
            )
        )

    def menu(self, offer):
        self.shown = offer
        yield f"vis b6,{int(bool(offer and offer[1]))}"
        yield "vis b7,0"
        current = offer[2] or "Check host" if offer else f"Base {printing.BASE_VERSION}"
        yield f't6.txt="{current}"'

    def open(self, offer, stamp):
        if not offer or not offer[1] or offer != self.shown:
            return False
        self.selected = offer
        self.pending = None
        self.ready = False
        self.until = stamp + 30
        self.result = "Up to date" if offer[2] == offer[3] else ""
        return True

    def observe(self, catalog, stamp, panel, report):
        if self.pending:
            if catalog.response[:1] == [self.pending]:
                self.result = "Installed" if catalog.response[1:] == ["accepted"] else "Check host"
                self.pending = None
            elif stamp >= self.until:
                self.result = "Check host"
                self.pending = None
            return None
        if self.result:
            return None
        if catalog.updates != self.selected or stamp >= self.until:
            self.result = "Check again"
            return None
        if not report["events"]:
            # Both pages use widget 6. Require a quiet sample after navigation.
            self.ready = True
        elif self.ready and report.get("widget") == 6:
            self.pending = uuid.uuid4().hex
            self.until = stamp + 195
            return [self.pending, stamp, panel, "panel-update", self.selected[1]]
        return None

    def lines(self):
        if self.pending or self.result:
            yield "vis b6,0"
            yield "vis t7,0"
            yield 't8.txt="%s"' % ("Installing" if self.pending else self.result)
            yield "vis t8,1"
        else:
            yield "vis t8,0"
            yield f't7.txt="Install {self.selected[3]}?"'
            yield "vis t7,1"
            yield f"vis b6,{int(self.ready)}"


def settings_lines(page, browser, catalog, widget):
    if page == 29:
        yield f"vis b6,{int(bool(catalog.diagnostics_route and not browser.restart_pending))}"
        restarts = bool(
            catalog.restart_route and not browser.request and not browser.restart_pending
        )
        for button in (7, 8):
            yield f"vis b{button},{int(restarts)}"
    elif page == 32:
        yield from browser.update.menu(catalog.updates)
    elif page == 66:
        yield from browser.update.lines()
    elif page == 62:
        yield from network_lines(browser, catalog, widget)
    elif page in panel_accounts.PAGES:
        yield from browser.accounts.lines(page, catalog.accounts)
    elif page == 63:
        yield from browser.mqtt.rows(catalog.mqtt)
    elif page == 106:
        yield from latency_lines(browser, catalog)
    elif page == 33:
        browser.more_view = catalog.more
        yield from panel_more.properties(catalog.more)


def network_lines(browser, catalog, widget):
    addresses = catalog.network
    # Buttons select a view only. Never change the active Linux interface.
    selected = {6: "wlan0", 7: "eth0"}.get(widget, getattr(browser, "interface", None))
    if selected not in addresses:
        selected = next(
            (name for name in ("wlan0", "eth0") if addresses.get(name)), next(iter(addresses))
        )
    browser.interface = selected
    browser.test_button = diagnostic_target(browser, catalog)
    yield f"vis b22,{int(browser.test_button is not None)}"
    ip = addresses[selected]
    yield f't7.txt="{ip or "NULL"}"'
    yield f"vis t11,{int(not ip)}"
    yield f"vis t12,{int(bool(ip) and selected == 'eth0')}"
    wireless = bool(catalog.wifi_route and selected == "wlan0")
    name = catalog.wifi["connected"] if wireless and ip and catalog.wifi else None
    yield f"vis b8,{int(wireless)}"
    if name:
        yield f't10.txt="{name}"'
    yield f"vis t9,{int(bool(name))}"
    yield f"vis t10,{int(bool(name))}"
    browser.pair_button = None
    if catalog.pairing and (
        catalog.pairing[2] == "paired"
        or ip
        and catalog.pairing[2] in ("idle", "expired", "failed", "cancelled")
    ):
        browser.pair_button = (catalog.pairing[:3], selected, ip)
        yield "b20.picc=312"
    browser.accounts.shown = catalog.accounts
    local = bool(catalog.accounts and not catalog.pairing)
    if local:
        yield "b20.picc=312"
        yield 't6.txt="Local"'
    yield f"vis b20,{int(local or browser.pair_button is not None)}"
    linked = bool(catalog.pairing and catalog.pairing[2] == "paired")
    if linked:
        yield f't6.txt="{catalog.pairing[3][:14]}"'
    yield f"vis t6,{int(linked or local)}"
    yield f"vis t3,{int(browser.pair_button is not None and not linked)}"
    yield from browser.mqtt.network(catalog.mqtt)
    for index, name in ((6, "wlan0"), (7, "eth0")):
        yield f"vis b{index},{int(name in addresses)}"
        yield f"b{index}.picc={248 if selected == name else 249}"
        yield f"b{index}.picc2={245 if selected == name else 249}"


def cold_clock(status):
    service = status["plus4_handover"]
    motion = status.get("toolhead", {}).get("print_time")
    if (
        service.get("panel") != "connected"
        or service.get("thermal_wait") is not None
        or service.get("preparation", {}).get("phase") == "running"
        or type(motion) not in (int, float)
        or not 0 <= motion < float("inf")
    ):
        return None
    for key in ("extruder", "heater_bed", "heater_generic chamber"):
        if key == "heater_generic chamber" and key not in status:
            continue
        heater = status.get(key, {})
        value = heater.get("temperature")
        if type(value) not in (int, float) or not 0 < value < 45 or heater.get("target") != 0:
            return None
    return motion


def adjust(browser, source, widget, status, catalog, stamp, entry=None):
    # Bind the Start button to the same idle position the operator inspected.
    phase = status["plus4_handover"].get("preparation", {})
    page = source
    message = None
    if source == 95 and widget == 1:
        browser.bed_limit = catalog.adjust_bed
        browser.motion = cold_clock(status)
        if browser.motion is not None:
            browser.until = stamp + 30
            page = 14
    elif source in (14, 16):
        if (
            cold_clock(status) != browser.motion
            or stamp >= browser.until
            or browser.bed_limit != catalog.adjust_bed
        ):
            browser.motion = None
        # The stock numeric result itself requests a start. Bind it to the
        # confirmed keypad visit and to the limit shown before entry.
        submit = widget == 3 or entry is not None
        if (
            widget == 6
            or (submit and browser.motion is None)
            or (
                entry is not None
                and not (printing.levelling_temperature(entry) and entry <= browser.bed_limit)
            )
        ):
            page = 95
        elif widget == 0 and browser.bed_limit and browser.motion is not None:
            page = 16
        elif submit:
            browser.request = uuid.uuid4().hex
            browser.until = stamp + 10
            browser.stopping = False
            message = [browser.request, stamp, browser.panel, "panel-prepare", browser.motion]
            if browser.bed_limit:
                message.append(
                    [entry if entry is not None else browser.bed_limit, browser.bed_limit]
                )
            page = 15
    elif source == 15:
        answer = catalog.response
        same = status["plus4_handover"].get("panel_mesh") == browser.request
        if answer == [browser.request, "accepted"] and phase.get("phase") == "complete":
            page = 61 if same else 95
        elif same and phase.get("phase") == "running":
            # Keep waiting only while this specific operation is still live.
            browser.until = stamp + 10
            if widget == 6 and not browser.stopping:
                browser.stopping = True
                return page, None, True
        elif answer == [browser.request, "declined"] or stamp >= browser.until:
            page = 95
    elif source == 61 and widget == 3:
        page = 95
    return page, message, False


def adjust_lines(page, status, browser):
    if page == 14:
        bed = status.get("heater_bed", {}).get("temperature")
        if type(bed) in (int, float) and 0 <= bed < 999:
            yield f't0.txt="{int(bed)}/"'
        yield f"n0.val={browser.bed_limit}"
        yield f"vis b3,{int(browser.motion is not None)}"
    if page == 15:
        nozzle = status.get("extruder", {})
        for name, field in (("t6", "temperature"), ("t7", "target")):
            value = nozzle.get(field)
            if type(value) in (float, int) and 0 <= value < 999:
                yield f'{name}.txt="{int(value)}"'
        phase = status["plus4_handover"].get("preparation", {})
        step = phase.get("step") if phase.get("phase") == "running" else None
        pictures = {"clear": 59, "home": 59, "tram": 60, "home-z": 61, "mesh": 62}
        if step in pictures and status["plus4_handover"].get("panel_mesh") == browser.request:
            yield f"q1.picc={pictures[step]}"


def home(session, port, work, stop, report, current, pressed):
    """Refresh a confirmed idle Home and bind a visible thumbnail to one local upload."""
    from unofficial.screen import bench
    from unofficial.screen.protocol import END

    status = current["status"]
    catalog = read(work, status)
    previous = getattr(session, "home", None)
    if not previous and not (catalog and catalog.pictures):
        return
    selection = (
        next(((name, row[0]) for name, row in catalog.jobs.items() if "/" not in name), None)
        if catalog and catalog.pictures
        else None
    )
    identity = (
        (catalog.pictures, selection, session.confirmed) if catalog and catalog.pictures else None
    )
    if pressed:
        if (
            selection
            and previous
            and previous[0] == identity
            and previous[1]
            and previous[1].visible
        ):
            return browse(
                session,
                port,
                status,
                current["deadline"],
                stop,
                report,
                catalog,
                True,
                work,
                home_selection=selection,
            )
        return
    if report["events"]:
        return

    def send(command):
        if port.in_waiting or stop.is_set() or bench.monotonic() + 0.25 >= current["deadline"]:
            return False
        frame = command + END
        if port.write(frame) != len(frame):
            raise OSError("Short Home write")
        report["properties"] += 1
        return True

    light = status.get("output_pin caselight", {}).get("value")
    if (
        type(light) in (float, int)
        and light in (0, 1)
        and not (
            send(f"b0.picc={11 + int(light)}".encode())
            and send(f"b0.picc2={9 + int(light)}".encode())
        )
    ):
        return
    if not previous or previous[0] != identity:
        session.home = (False, None)
        name = label(selection[0]) if selection else ""
        for command in (
            b"vis q0,0",
            b"vis cp0,0",
            b"cp0.close()",
            f't3.txt="{name}"'.encode("ascii"),
        ):
            if not send(command):
                return
        session.home = (
            (
                identity,
                panel_images.Transfer(work / catalog.pictures, selection[1]) if selection else None,
            )
            if identity
            else None
        )
    elif previous[1] and not previous[1].visible:
        transfer = previous[1]
        transfer.send(send)
        report["picture_pending"] = bool(transfer.image)
        if transfer.visible and not send(b"vis q0,1"):
            session.home = (False, None)


def browse(
    session,
    port,
    status,
    deadline,
    stop,
    report,
    catalog,
    opening,
    work=None,
    *,
    box_page=False,
    settings_page=None,
    keyboard=None,
    home_selection=None,
):
    from unofficial.screen import actions, bench
    from unofficial.screen.protocol import END, PAGE_QUERY

    def write(frame, *, entering_files=False):
        if (
            (port.in_waiting and not entering_files)
            or stop.is_set()
            or bench.monotonic() >= deadline
        ):
            raise ValueError("Interrupted library refresh")
        if port.write(frame) != len(frame):
            raise OSError("Short library refresh")

    materials_page = material_page(status) if box_page else None
    adjusting = settings_page in ADJUST_PAGES
    if opening:
        session.home = None
        session.browser = Browser()
        if settings_page:
            session.browser.route = catalog.adjust_route if adjusting else catalog.system_route
            session.browser.panel = status["plus4_panel"]["instance"]
        destination = settings_page or (materials_page if box_page else 4)
        if home_selection:
            session.browser.open_job(catalog, *home_selection)
            if session.browser.selection:
                destination = 5
        write(f"page {destination}".encode("ascii") + END)

    files_entered = False

    def confirm(page, *, entering=False):
        nonlocal files_entered
        # A GLOBAL resource emits a notification for each of the six
        # rows on entry. Require all six and a fresh matching page report.
        entering_files = page == 4 and entering
        write(PAGE_QUERY, entering_files=entering_files)
        reply = port.read(5)
        # Home can arrive just before or after the Files page response.
        # Require both complete frames and no competing input. Never infer
        # a file selection or carry a tap across a page or job change.
        if (
            page == 4
            and not entering
            and not report["events"]
            and session.confirmed
            and session.confirmed == status.get("plus4_panel")
        ):
            home = bytes([101, 4, 33]) + END
            files = bytes([102, 4]) + END
            if reply == home[:5] or (reply == files and port.in_waiting):
                pair = reply + port.read(6)
                if pair not in (home + files, files + home) or port.in_waiting:
                    raise ValueError("Unconfirmed library page")
                reply = files
                report.update(widget=33, events=["touch"])
        if entering_files:
            session.browser.row_replies = False
            session.browser.rendered_rows = {}
            if reply.startswith(b"\x06" + END):
                reply += port.read(24)
                if reply[:24] != (b"\x06" + END) * 6:
                    raise ValueError("Unexpected file row notifications")
                session.browser.row_replies = True
                reply = reply[24:]
        if reply != bytes([102, page]) + END:
            raise ValueError("Unconfirmed library page")
        files_entered = entering_files

    def render_lines(page, lines):
        count = 0
        for line in lines:
            frame = line.encode("ascii")
            if (
                page == 4
                and getattr(session.browser, "row_replies", False)
                and re.fullmatch(rb"(?:t[0-5]\.txt|b[0-5]\.picc2?)=.*", frame)
            ):
                name, value = frame.split(b"=", 1)
                if session.browser.rendered_rows.get(name) == value:
                    continue
                write(frame + END)
                if port.read(4) != b"\x06" + END:
                    raise ValueError("Unexpected file row response")
                # A notification is not proof that a property was applied.
                write(b"get " + name + END)
                expected = (
                    b"\x70" + value[1:-1]
                    if name.endswith(b".txt")
                    else b"\x71" + int(value).to_bytes(4, "little")
                ) + END
                if port.read(len(expected)) != expected:
                    raise ValueError("File row readback mismatch")
                session.browser.rendered_rows[name] = value
            else:
                write(frame + END)
            count += 1
        return count

    if session.browser.advisory:
        source = session.page
    elif settings_page:
        source = settings_page
    elif box_page:
        source = materials_page if opening else session.page
    else:
        source = 121 if session.browser.mapping else 5 if session.browser.selection else 4
    confirm(source, entering=opening)
    widget = report.get("widget")
    if source in (6, 7):
        browser = session.browser
        expected, expiry = browser.advisory
        same = session.confirmed == status["plus4_panel"] and panel_more.lookup(
            work, browser, status
        ) == (source, expected)
        if same and time.monotonic() < expiry:
            if widget is None and not report["events"]:
                report.update(page=source, properties=0)
                return report
            if widget == 1:
                send_box(
                    work,
                    browser.route,
                    [
                        uuid.uuid4().hex,
                        session.stamp,
                        session.confirmed["instance"],
                        "notice-hide",
                        browser.request,
                        session.confirmed["job"],
                    ],
                )
        # The notice is informational. Leaving it must never dispatch a job action.
        if widget in (0, 1) and report["events"] == ["touch"]:
            session.deferred_release = bytes([101, source, widget, 0]) + END
        active = status["plus4_panel"]["job"] > 0 and status["print_stats"]["state"] in (
            "printing",
            "paused",
        )
        page, count = bench._refresh(
            port,
            session.panel,
            status,
            deadline=deadline,
            stop=stop,
            seen=session.seen,
            session=session,
            navigate=17 if active else 3,
        )
        session.browser = None
        session.confirmed = status["plus4_panel"]
        report.update(page=page, properties=count)
        return report
    settings_valid = bool(
        settings_page
        and catalog
        and (
            (catalog.adjust_route and catalog.adjust_route == session.browser.route)
            if adjusting
            else (
                (catalog.system_route or catalog.network or catalog.more or catalog.updates)
                and (
                    source != 66
                    or (
                        catalog.updates
                        and session.browser.update.selected
                        and catalog.updates[0] == session.browser.update.selected[0]
                        and status["plus4_handover"].get("panel") == "connected"
                    )
                )
                and catalog.system_route == session.browser.route
                and (source != 33 or catalog.more)
                and (source != 62 or catalog.network)
                and (
                    source not in panel_accounts.PAGES
                    or (
                        catalog.accounts
                        and session.browser.accounts.shown
                        and session.browser.accounts.shown["route"] == catalog.accounts["route"]
                        and status["plus4_handover"].get("panel") == "connected"
                    )
                )
                and (
                    source not in panel_mqtt.PAGES
                    or (
                        catalog.mqtt
                        and session.browser.mqtt.shown
                        and session.browser.mqtt.shown["route"] == catalog.mqtt["route"]
                        and status["plus4_handover"].get("panel") == "connected"
                    )
                )
                and (
                    source not in panel_wifi.PAGES
                    or (catalog.wifi_route and session.browser.wifi.route == catalog.wifi_route)
                )
            )
        )
        and session.browser.panel == status["plus4_panel"]["instance"]
    )
    if source in panel_accounts.PAGES and (not settings_valid or widget == 33):
        session.browser.accounts.clear()
    if source in (28, 105, 107) and (
        not settings_valid
        or not catalog.pairing
        or session.browser.pair_route != catalog.pairing[0]
        or status["plus4_handover"].get("panel") != "connected"
        or widget == 33
    ):
        if source == 28:
            write(b"vis cp0,0" + END)
            write(b"cp0.close()" + END)
        leave_network(work, source, session.browser, session.stamp)
        settings_valid = False
    network_tab = (
        settings_valid
        and source in (105, 106)
        and (
            widget in (0, 3, 4, 34, 35)
            or (widget == 2 and bool(catalog.system_route))
            or (widget == 5 and catalog.more is not None)
        )
    )
    if settings_valid and (
        source in (88, 90, 91)
        and (
            widget in (0, 4) or widget == 2 and catalog.system_route or widget == 5 and catalog.more
        )
        or source in (88, 89, 90, 91)
        and widget in (34, 35)
    ):
        session.browser.accounts.clear()
        network_tab = True
    if source == 106 and (
        network_tab
        or not settings_valid
        or not catalog.network
        or not session.browser.test_button
        or status["plus4_handover"].get("panel") != "connected"
        or widget == 33
    ):
        leave_network(work, source, session.browser, session.stamp)
        session.browser.test_id = None
        settings_valid = network_tab
    if source == 15:
        if not settings_valid:
            report["abort_mesh"] = session.browser.request
        elif widget != 6:
            widget = None
    tab = settings_valid and (
        network_tab
        or (adjusting and source not in (15, 16))
        or (
            source in (*SETTINGS_TABS.values(), 63, 66)
            and not session.browser.update.pending
            and not session.browser.request
            and not session.browser.restart_pending
        )
    )
    controls = tab and widget == 34
    if (
        not catalog
        or widget == 33
        or controls
        or (settings_page and not settings_valid)
        or (source in (51, 52) and widget == 0)
        or box_page
        and (widget == 1 or materials_page != (114 if source == 133 else source))
    ):
        # Reuse the home page's paired idle-to-print checks before leaving the browser.
        destination = actions.follow_job(session.confirmed, 3, status) or (
            35 if catalog and ((box_page and widget == 1) or controls) else 3
        )
        if destination == 17 and source == 5 and widget is None:
            notice = panel_more.lookup(work, session.browser, status)
            if notice:
                page, filename = notice
                write(f"page {page}".encode("ascii") + END)
                confirm(page)
                session.browser.advisory = (filename, time.monotonic() + 5)
                session.page = page
                session.confirmed = status["plus4_panel"]
                report.update(page=page, properties=0)
                return report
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
    elif tab and widget == 35:
        session.browser = Browser()
        page = 4
        write(b"page 4" + END)
        confirm(page, entering=True)
        lines = session.browser.render(catalog, None)
        count = render_lines(page, lines)
        session.page = page
    elif adjusting:
        browser = session.browser
        page, message, abort = adjust(
            browser, source, widget, status, catalog, session.stamp, report.get("entry")
        )
        if page != source:
            write(f"page {page}".encode("ascii") + END)
            confirm(page)
        session.page = page
        lines = list(adjust_lines(page, status, browser))
        for line in lines:
            write(line.encode("ascii") + END)
        count = len(lines)
        if abort:
            report["abort_mesh"] = browser.request
        if message:
            if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
                raise ValueError("Interrupted levelling request")
            send_box(work, browser.route, message)
    elif (source in (28, 105, 107) and not network_tab) or (
        source == 62
        and widget == 20
        and catalog.pairing
        and session.browser.pair_button
        == (
            catalog.pairing[:3],
            session.browser.interface,
            catalog.network.get(session.browser.interface),
        )
        and catalog.pairing[2] in ("idle", "expired", "failed", "cancelled", "paired")
        and status["plus4_handover"].get("panel") == "connected"
    ):
        page, count = pairing_page(
            session.browser, catalog, session, work, source, widget, write, confirm
        )
        session.page = page
    elif settings_page:
        page = source
        browser = session.browser
        message = None
        route = catalog.wifi_route
        if network_tab:
            page = SETTINGS_TABS[widget]
            browser.pair_id = browser.pair_route = None
        elif source == 106:
            if (
                widget == 9
                or browser.test_button != diagnostic_target(browser, catalog)
                or catalog.response == [browser.test_id, "declined"]
            ):
                page = 62
                route = browser.test_button[0]
                message = [
                    uuid.uuid4().hex,
                    session.stamp,
                    browser.panel,
                    "network-back",
                    browser.test_id,
                ]
                browser.test_id = None
        elif (
            source == 62
            and widget == 22
            and browser.test_button
            and browser.test_button == diagnostic_target(browser, catalog)
            and status["plus4_handover"].get("panel") == "connected"
        ):
            page = 106
            route, interface, ip = browser.test_button
            browser.test_id = uuid.uuid4().hex
            browser.until = time.monotonic() + 15
            message = [browser.test_id, session.stamp, browser.panel, "network-test", interface, ip]
        elif source in panel_accounts.PAGES or (
            source == 62
            and catalog.accounts
            and browser.accounts.shown == catalog.accounts
            and (widget == 1 or widget == 20 and not catalog.pairing)
            and status["plus4_handover"].get("panel") == "connected"
        ):
            route = catalog.accounts["route"]
            page, message = browser.accounts.update(
                source, widget, keyboard, catalog, session.stamp, browser.panel
            )
        elif source in panel_wifi.PAGES or (
            source == 62
            and widget == 8
            and catalog.wifi_route
            and getattr(browser, "interface", None) == "wlan0"
        ):
            page, message = browser.wifi.update(
                source,
                widget,
                keyboard,
                catalog,
                session.stamp,
                browser.panel,
                status["plus4_handover"].get("panel") == "connected",
            )
        elif tab and widget in SETTINGS_TABS:
            target = SETTINGS_TABS[widget]
            if (
                (target != 29 or catalog.system_route)
                and (target != 62 or catalog.network)
                and (target != 33 or catalog.more)
            ):
                page = target
        elif source in panel_mqtt.PAGES or (
            source == 62
            and catalog.mqtt
            and widget in (None, 10, 21)
            and status["plus4_handover"].get("panel") == "connected"
        ):
            page, message = browser.mqtt.update(
                source, widget, catalog, session.stamp, browser.panel
            )
            route = catalog.mqtt["route"]
        elif source == 33:
            if browser.more_pending:
                if catalog.response[:1] == [browser.more_pending] or session.stamp >= browser.until:
                    browser.more_pending = None
            elif (
                widget in (7, 10, 11)
                and browser.more_view == catalog.more
                and (widget != 11 or catalog.more["icons"] is not None)
                and status["plus4_handover"].get("panel") == "connected"
            ):
                route = catalog.more["route"]
                browser.more_pending = uuid.uuid4().hex
                browser.until = session.stamp + 5
                message = [
                    browser.more_pending,
                    session.stamp,
                    browser.panel,
                    "more-toggle",
                    widget,
                    catalog.more,
                ]
        elif source == 32 and widget == 6:
            if status["plus4_handover"].get("panel") == "connected" and browser.update.open(
                catalog.updates, session.stamp
            ):
                page = 66
        elif source == 66:
            if widget == 7 and not browser.update.pending:
                page = 32
            else:
                route = catalog.updates[0]
                message = browser.update.observe(catalog, session.stamp, browser.panel, report)
        elif source == 29:
            if browser.restart_pending:
                if (
                    catalog.response == [browser.restart_pending, "declined"]
                    or session.stamp >= browser.until
                ):
                    browser.restart_pending = None
            elif browser.request:
                if catalog.response[:1] == [browser.request]:
                    page = 51 if catalog.response[1:] == ["accepted"] else 52
                elif session.stamp >= browser.until:
                    page = 52
            elif (
                widget in (7, 8)
                and catalog.restart_route
                and status["plus4_handover"].get("panel") == "connected"
            ):
                browser.restart_pending = uuid.uuid4().hex
                browser.until = session.stamp + 10
                route = catalog.restart_route
                message = [
                    browser.restart_pending,
                    session.stamp,
                    browser.panel,
                    "panel-restart",
                    "restart" if widget == 7 else "firmware_restart",
                ]
            elif (
                catalog.diagnostics_route
                and widget == 6
                and status["plus4_handover"].get("panel") == "connected"
            ):
                browser.request = uuid.uuid4().hex
                browser.until = session.stamp + 10
                send_box(
                    work,
                    browser.route,
                    [
                        browser.request,
                        session.stamp,
                        status["plus4_panel"]["instance"],
                        "panel-diagnostics",
                        True,
                    ],
                )
        if source != page:
            write(f"page {page}".encode("ascii") + END)
            confirm(page)
        session.page = page
        lines = list(settings_lines(page, browser, catalog, widget))
        if page in panel_wifi.PAGES:
            lines.extend(browser.wifi.lines(page, page != source))
        for line in lines:
            write(line.encode("ascii") + END)
        count = len(lines)
        if message:
            if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
                raise ValueError("Interrupted network request")
            send_box(work, route, message)
    elif box_page:
        page = source
        widget = report.get("widget")
        if (source, widget) in ((114, 20), (133, 2)):
            page = 133 if source == 114 else 114
            write(f"page {page}".encode("ascii") + END)
            confirm(page)
            session.browser = Browser()
            report.pop("widget", None)
        message = None
        if page == 113:
            lines = external_lines(session, status, catalog.materials)
        elif page == 133:
            lines, message = session.browser.settings.update(status, catalog, report, session.stamp)
            route = catalog.reload_route if widget == 6 else catalog.box_route
        else:
            route = catalog.box_route
            selection = session.browser.box
            pending = selection.request
            notice = selection.update(status, catalog, report, session.stamp)
            lines = box_lines(status, catalog.materials, notice)
            if external_profile(status):
                lines.extend(external_lines(session, status, catalog.materials))
            if selection.request and not pending:
                message = selection.message(session.stamp, widget)
        for line in lines:
            write(line.encode("ascii") + END)
        if message:
            if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
                raise ValueError("Interrupted Box selection")
            send_box(work, route, message)
        session.page = page
        count = len(lines)
    else:
        browser = session.browser
        widget = report.get("widget")
        if source == 121:
            view = browser.mapping
            valid = (
                not report.get("discard")
                and browser.available(catalog)
                and browser.display_recording is catalog.recording
                and time.monotonic() < browser.until
                and view.evidence == mapping_evidence(status, catalog.materials)
            )
            if valid and widget == 2 and view.ready():
                if port.in_waiting or stop.is_set() or bench.monotonic() >= deadline:
                    raise ValueError("Interrupted Box assignment")
                browser.submit(
                    work,
                    catalog,
                    1,
                    status["plus4_panel"],
                    session.stamp,
                    {"consumable": view.picks, "evidence": view.evidence},
                )
                browser.mapping = None
                lines = browser.preview(catalog)
            elif valid and (widget is None or view.press(widget)):
                lines = view.lines()
            else:
                browser.mapping = browser.selection = None
                lines = browser.render(catalog, None)
        elif source == 5:
            if widget in (0, 35) or not browser.available(catalog):
                browser.selection = None
                lines = browser.render(catalog, None)
            elif (
                widget == 1
                and browser.tool_entry is not None
                and not browser.request
                and (status["plus4_handover"].get("colour") or {}).get("automatic")
            ):
                view = (
                    MappingPage(browser.tool_entry, status, catalog) if browser.tool_entry else None
                )
                if (
                    view
                    and view.evidence
                    and len(view.labels) >= len(view.tools)
                    and label(browser.selection[0]) == browser.selection[0]
                    and time.monotonic() < browser.until
                    and browser.display_recording is catalog.recording
                ):
                    browser.mapping = view
                    lines = view.lines()
                else:
                    browser.notice = "Check setup"
                    browser.until = 0
                    lines = browser.preview(catalog)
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
        page = 121 if browser.mapping else 5 if browser.selection else 4
        if source != page:
            write(f"page {page}".encode("ascii") + END)
            confirm(page, entering=True)
        count = render_lines(page, lines)
        if page == 4 and catalog.icons:

            def interrupted():
                return port.in_waiting or stop.is_set() or bench.monotonic() + 1.1 >= deadline

            shown = browser.rows[browser.index * 6 :][:6]
            count += browser.icons.refresh(
                work / catalog.pictures, shown, port, write, interrupted, not report["events"]
            )
        elif page == 5 and (opening or source != page):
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
    if page == 4 and files_entered:
        # GLOBAL disables touch on Doc entry. A completed list needs the
        # same unlock even when there are no jobs or previews to transfer.
        write(b"tsw 255,1" + END)
        count += 1
    session.confirmed = status["plus4_panel"]
    report.update(page=page, properties=count)
    return report


def refresh(session, port, work, stop, sample, keypad_input):
    from unofficial.screen.protocol import END

    touches = []
    keyboard = None
    result = keypad_input(port, 14, 0) if session.page == 16 else None
    while session.page != 16 and port.in_waiting:
        if len(touches) >= 2:
            raise ValueError("Ambiguous file selection")
        packet = port.read(7)
        if session.page == 28 and packet == b"\xfc" + END and not touches and not port.in_waiting:
            touches.append(bytes([9, 1]))
            break
        if session.page in (23, 92) and packet[:1] == b"\x70" and not touches:
            keyboard = panel_wifi.keyboard(port, packet)
            break
        # A release can arrive on the next poll after the confirmed page change.
        if (
            len(packet) == 7
            and packet[0] == 101
            and packet[3:] == b"\x00" + END
            and (packet[1], packet[2], session.page) in NAV_RELEASES
            and not touches
            and not port.in_waiting
        ):
            break
        if (
            len(packet) != 7
            or packet[:2] != bytes([101, session.page])
            or (
                session.page not in (*SETTINGS_PAGES, *ADJUST_PAGES, 6, 7, 113, 114, 121, 133)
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
    if session.page in (14, 16, 66, 107) and (
        not 0 < session.stamp - previous <= 2 or session.confirmed != status.get("plus4_panel")
    ):
        session.browser.motion = None
        if session.page == 107:
            session.browser.until = 0
        if session.page == 66 and not session.browser.update.pending:
            session.browser.update.until = 0
    if result is not None:
        report["entry"] = result["value"] if result.get("kind") == "setting" else -1
        report["events"] = [result.get("kind", "discard")]
    if keyboard is not None:
        report["events"] = ["keyboard"]
        if not 0 < session.stamp - previous <= 2 or session.confirmed != status.get("plus4_panel"):
            keyboard = b""
    if (
        touches
        and touches[0][1] == 1
        and (len(touches) == 1 or touches[1] == bytes([touches[0][0], 0]))
        and session.confirmed == status.get("plus4_panel")
        # The first GLOBAL row readbacks can delay the next sample. Home
        # only leaves Files and still requires a fresh page confirmation.
        and (
            0 < session.stamp - previous <= 2
            or (session.page == 4 and touches == [bytes([33, 1])] and session.confirmed)
        )
    ):
        report["widget"] = touches[0][0]
    elif session.page in (114, 121) and (
        session.confirmed != status.get("plus4_panel")
        or not 0 < session.stamp - previous <= 2
        or touches
        and not (
            len(touches) == 1
            and touches[0][1] == 0
            and (session.page == 121 or touches[0][0] - 11 == session.browser.box.selected)
        )
    ):
        report["discard"] = True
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
        box_page=session.page in (113, 114, 133),
        keyboard=keyboard,
        settings_page=session.page if session.page in (*SETTINGS_PAGES, *ADJUST_PAGES) else None,
    )
