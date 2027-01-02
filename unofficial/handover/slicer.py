"""Loopback HTTP bridge for trusted slicers on a commissioned print host."""

import argparse
import contextlib
import hmac
import io
import itertools
import json
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import deque
from email.parser import HeaderParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit

if __package__:
    from . import (
        box_view,
        bridge_rpc,
        camera,
        cloud,
        dashboard,
        lighting,
        manual,
        octoprint,
        panel_images,
        panel_wifi,
        peripherals,
        printctl,
        printing,
        studio,
        timelapse,
        updates,
        usb,
    )
    from . import panel_files as catalog
    from .announcements import Announcements
    from .job_history import History
    from .job_library import (
        MAX_JOB,
        RESERVE,
        Assignment,
        Failure,
        Library,
        Queue,
        inspect_job,
        preview_size,
        relative,
        validate_parts,
    )
    from .preferences import Preferences
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import box_view
    import bridge_rpc
    import camera
    import cloud
    import dashboard
    import lighting
    import manual
    import octoprint
    import panel_files as catalog
    import panel_images
    import panel_wifi
    import peripherals
    import printctl
    import printing
    import studio
    import timelapse
    import updates
    import usb
    from announcements import Announcements
    from job_history import History
    from job_library import (
        MAX_JOB,
        RESERVE,
        Assignment,
        Failure,
        Library,
        Queue,
        inspect_job,
        preview_size,
        relative,
        validate_parts,
    )
    from preferences import Preferences

CHUNK = 65536
MAX_FIELDS = 8192
VERSION = "plus4-independent"
BOX_SERVICE = {
    "LOAD_FILAMENT_CONTROL": "box-load",
    "UNLOAD_FILAMENT_CONTROL": "box-unload",
    "EJECT_FILAMENT_CONTROL": "box-eject",
}
ACTIONS = {"PAUSE": "pause", "RESUME": "resume", "CANCEL_PRINT": "cancel"}
FILES = "/server/files/gcodes/"
CONFIG_FILES = "/server/files/config/"
ACTIVE_PLATE = re.compile(r"/server/files/\.temp/plate_([1-9][0-9]{0,3}|)\.png")
LIBRARY_PLATE = re.compile(r"\.thumbs/(.+)/plate_([1-9][0-9]{0,3})\.png")
BATCH_DELETE = "/server/files/delete_batch_file"
MEDIA = ("/server/files/timelapse/", "/server/files/timelapse_frames/")
LAPSE = "/machine/timelapse/"
QUEUE = "/server/job_queue/"
SENSORS = (
    "temperature_sensor chamber_guard",
    "temperature_sensor chamber_probe",
    "temperature_sensor mainboard_mcu",
    "temperature_sensor toolhead_mcu",
    "temperature_sensor host",
    "temperature_sensor beacon_coil",
    "temperature_fan adaptive_board_fan",
    "temperature_sensor box1",
    "temperature_sensor heater_temp_a_box1",
    "temperature_sensor heater_temp_b_box1",
)
TEMPERATURES = SENSORS + ("extruder", "heater_bed", "heater_generic chamber")
OBJECTS = (
    printctl.OBJECTS
    + SENSORS
    + (
        "display_status",
        "aht10 box1",
        "gcode_move",
        "fan",
        "fan_generic auxiliary_cooling_fan",
        "fan_generic chamber_circulation_fan",
        "output_pin caselight",
        "heaters",
        "motion_report",
        "exclude_object",
    )
)


def require(condition):
    if not condition:
        raise Failure(400, "Invalid or unsupported request")


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def fields(stream, length, boundary, target, *, local=False):
    """Read bounded form parts, streaming file bytes without line assumptions."""
    require(boundary and re.fullmatch(r"[A-Za-z0-9_.-]{1,70}", boundary))
    marker = b"--" + boundary.encode()
    remaining = length
    buffer = bytearray()
    separator = re.compile(re.escape(b"\r\n" + marker) + rb"(?=\r\n|--)")

    def fill():
        nonlocal remaining
        require(remaining > 0)
        data = stream.read(min(remaining, CHUNK))
        require(data)
        remaining -= len(data)
        buffer.extend(data)

    def line():
        while True:
            end = buffer.find(b"\r\n")
            if end >= 0:
                require(end <= MAX_FIELDS)
                value = bytes(buffer[:end])
                del buffer[: end + 2]
                return value
            require(len(buffer) <= MAX_FIELDS + 1)
            fill()

    def copy_file():
        # The browser puts the file first. Keep a partial delimiter between
        # reads, including enough bytes to distinguish a boundary-like line.
        keep = len(marker) + 3
        while True:
            match = separator.search(buffer)
            count = match.start() if match else max(0, len(buffer) - keep)
            if count:
                require(target.tell() + count <= MAX_JOB)
                target.write(buffer[:count])
                del buffer[:count]
            if match:
                require(target.tell() > 0)
                del buffer[:2]
                return
            fill()

    require(line() == marker)
    result = {}
    while True:
        header = bytearray()
        while True:
            part = line()
            if not part:
                break
            header.extend(part + b"\r\n")
            require(len(header) <= MAX_FIELDS)
        # Browsers write raw UTF-8 into Content-Disposition. Parsing as
        # legacy email bytes replaces each non-ASCII byte, merging labels.
        headers = HeaderParser().parsestr(header.decode("utf-8"))
        require(not headers.defects and len(headers.get_all("Content-Disposition", [])) == 1)
        keys = [key for key, _ in headers.get_params(header="content-disposition")]
        require(len(keys) == len(set(keys)))
        require(headers.get_content_disposition() == "form-data")
        name = headers.get_param("name", header="content-disposition")
        require(
            (
                name in ("root", "path", "print", "plateindex", "file")
                or (local and name == "select")
            )
            and name not in result
        )
        if name == "file":
            filename = headers.get_filename()
            require(filename and isinstance(filename, str))
            result[name] = filename
            copy_file()
        else:
            require(headers.get_filename() is None)
            result[name] = line().decode("utf-8")
        boundary_line = line()
        if boundary_line == marker + b"--":
            require("file" in result and not remaining and not buffer)
            return result
        require(boundary_line == marker)


def optional_member(archive, expected, limit):
    choices = [item for item in archive.infolist() if item.filename in expected]
    if len(choices) != 1:
        return None
    entry = choices[0]
    if (
        not 0 < entry.file_size <= limit
        or entry.flag_bits & 1
        or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
    ):
        return None
    try:
        with archive.open(entry) as stream:
            data = stream.read(entry.file_size + 1)
    except (OSError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error):
        return None
    return data if len(data) == entry.file_size else None


def plate_objects(archive, plate):
    """Display-only slice metadata. Never dispatch object names as commands."""
    raw = optional_member(archive, ("Metadata/slice_info.config",), 256 * 1024)
    if not raw:
        return []
    try:
        text = raw.decode("utf-8-sig")
        if "<!" in text or "\0" in text:
            return []
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return []
    if root.tag != "config":
        return []
    selected = None
    for node in root.findall("plate"):
        indices = [m.get("value") for m in node.findall("metadata") if m.get("key") == "index"]
        if plate in indices:
            if selected is not None or indices != [plate]:
                return []
            selected = node
    if selected is None:
        return []
    result, seen = [], set()
    for item in selected.iterfind("object"):
        code, name, skipped = (item.get(key, "") for key in ("identify_id", "name", "skipped"))
        if (
            len(result) >= 256
            or not re.fullmatch("[1-9][0-9]{0,9}", code)
            or int(code) > 2147483647
            or code in seen
            or not 1 <= len(name) <= 256
            or not name.isprintable()
            or skipped not in ("true", "false")
        ):
            return []
        seen.add(code)
        result.append({"identify_id": int(code), "name": name, "skipped": skipped == "true"})
    return result


def plate_preview(archive, plate):
    # Only the requested plate, never a project cover or another model.
    expected = (f"Metadata/plate_{plate}.png", f"Metadata/plate_{plate}.jpg")
    data = optional_member(archive, expected, 384 * 1024)
    if not data:
        return None
    size = preview_size(data)
    if size:
        return (*size, data)
    return None


def extract_gcode(archive, entry, out):
    require(
        0 < entry.file_size <= MAX_JOB
        and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        and not entry.flag_bits & 1
    )
    if shutil.disk_usage(out.parent).free < entry.file_size + RESERVE:
        raise Failure(507, "Insufficient runtime storage")
    with archive.open(entry) as src, out.open("xb") as dst:
        shutil.copyfileobj(src, dst, CHUNK)
        require(dst.tell() == entry.file_size)


def select_plate(source, plate, out, *, details=False):
    require(re.fullmatch(r"[1-9][0-9]{0,3}", plate))
    expected = "Metadata/plate_" + plate + ".gcode"
    with zipfile.ZipFile(source) as archive:
        entries = [item for item in archive.infolist() if item.filename == expected]
        require(len(entries) == 1)
        extract_gcode(archive, entries[0], out)
        if details:
            return plate_preview(archive, plate), plate_objects(archive, plate)


def receive(stream, size, boundary, directory, *, local=False):
    if shutil.disk_usage(directory).free < size + RESERVE:
        raise Failure(507, "Insufficient runtime storage")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        path = Path(f.name)
        try:
            info = fields(stream, size, boundary, f, local=local)
            require(info.get("select", "false") in ("true", "false"))
            require(info.get("root", "gcodes") == "gcodes")
            require(info.get("print", "false") in ("true", "false"))
            name = info["file"]
            folder = info.get("path", "")
            parts = (folder.split("/") if folder else []) + [name]
            validate_parts(parts)
            f.close()
            if not name.lower().endswith(".3mf"):
                require(name.lower().endswith(".gcode") and "plateindex" not in info)
            return (
                "/".join(parts),
                path,
                info.get("print") == "true",
                info.get("plateindex", "1"),
            )
        except Exception:
            f.close()
            path.unlink()
            raise


class Temperatures:
    """Recent, contiguous Klippy samples. Never backfill gaps with invented readings."""

    limit = 1200

    def __init__(self):
        self.lock = threading.Lock()
        self.latest = None
        self.monitors = set()
        self.data = {}
        self.climate = {}
        self.clock = time.monotonic
        self.received = None

    def expire(self):
        # Even if Klippy stops answering, clients must not keep seeing
        # the last good thermometer sample indefinitely.
        if self.received is not None and self.clock() - self.received >= 3:
            self.climate.clear()
            self.data.clear()
            self.received = None

    def observe(self, report):
        stamp = report["eventtime"]
        status = report["status"]
        heaters = status.get("heaters", {})
        if type(stamp) not in (int, float) or not math.isfinite(stamp):
            return
        with self.lock:
            if self.latest is not None:
                if stamp - self.latest < 0.95:
                    return
                if stamp - self.latest >= 1.8:
                    self.data.clear()
                    self.climate.clear()
            self.expire()
            self.received = self.clock()
            self.latest = stamp
            self.monitors = set(heaters.get("available_monitors", []))
            selected = self.monitors.union(heaters.get("available_sensors", []))
            current = {}
            for name in TEMPERATURES:
                if name not in selected:
                    continue
                sensor = status.get(name, {})
                values = {
                    key + "s": sensor[key]
                    for key in ("temperature", "target", "power", "speed")
                    if key in sensor
                }
                if "temperatures" not in values:
                    continue
                if not all(
                    (name in self.monitors and field == "temperatures" and value is None)
                    or (type(value) in (int, float) and math.isfinite(value))
                    for field, value in values.items()
                ):
                    continue
                series = self.data.get(name, {})
                if series.keys() != values.keys():
                    series = {field: deque(maxlen=self.limit) for field in values}
                for field, value in values.items():
                    series[field].append(value)
                current[name] = series
            self.data = current
            climate = box_view.climate_values(status.get("aht10 box1", {}))
            if climate and box_view.online(status.get(box_view.MONITOR, {})):
                for field, value in climate.items():
                    self.climate.setdefault(field, deque(maxlen=self.limit)).append(value)
            else:
                self.climate.clear()

    def _series(self):
        self.expire()
        # Caller holds the sampling lock. Drop unavailable monitor readings.
        for name, series in self.data.items():
            if series["temperatures"][-1] is not None:
                yield name, {field[:-1]: values for field, values in series.items()}
        if self.climate:
            yield "box1_climate", self.climate

    def sensor_values(self):
        with self.lock:
            return {name: {k: v[-1] for k, v in series.items()} for name, series in self._series()}

    def sensors(self, action, params):
        name = params.get("sensor", "")
        require(isinstance(name, str))
        if action == "measurements":
            require(set(params) <= {"sensor"})
            with self.lock:
                result = {}
                for key, series in self._series():
                    if name and key != name:
                        continue
                    # A monitor gap breaks the whole sample, including its targets.
                    count = next(
                        (i for i, v in enumerate(reversed(series["temperature"])) if v is None),
                        self.limit,
                    )
                    result[key] = {k: list(values)[-count:] for k, values in series.items()}
            require(not name or name in result)
            return result
        extended = params.get("extended", "false")
        require(extended in ("true", "false"))
        values = self.sensor_values()
        if action == "info":
            require(set(params) <= {"sensor", "extended"} and name in values)
        else:
            require(action == "list" and set(params) <= {"extended"})

        def describe(key):
            item = {"id": key, "friendly_name": key, "type": "klipper", "values": values[key]}
            if extended == "true":
                units = {
                    "temperature": "°C",
                    "target": "°C",
                    "humidity": "%",
                    "speed": "ratio",
                    "power": "ratio",
                }
                item["parameter_info"] = [{"name": k, "units": units[k]} for k in values[key]]
                item["history_fields"] = []
            return item

        return (
            describe(name)
            if action == "info"
            else {"sensors": {key: describe(key) for key in values}}
        )

    def read(self, params):
        include = params.get("include_monitors", "false")
        require(set(params) <= {"include_monitors"} and include in ("true", "false"))
        with self.lock:
            self.expire()
            return {
                name: {field: list(values) for field, values in series.items()}
                for name, series in self.data.items()
                if include == "true" or name not in self.monitors
            }


def power_available(reboot):
    try:
        result = subprocess.run(
            [
                "/usr/bin/busctl",
                "--system",
                "call",
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "CanReboot" if reboot else "CanPowerOff",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=True,
            text=True,
        )
        return result.stdout.strip() == 's "yes"'
    except (OSError, subprocess.SubprocessError):
        return False


def systemctl(*args, timeout=6):
    return subprocess.run(
        ["/usr/bin/systemctl", "--no-ask-password", "--no-pager", *args],
        check=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ).stdout


class Server(ThreadingHTTPServer):
    """A temporary or persistent inbox. Only opaque private paths reach printctl."""

    daemon_threads = False
    version = VERSION

    def __init__(
        self,
        work,
        key,
        *,
        port=17125,
        control=False,
        studio_profile=False,
        job_mapping=False,
        studio_box_status=False,
        library=None,
        camera_source=None,
        recording=None,
        panel_files=False,
        panel_thumbnails=False,
        panel_file_icons=False,
        panel_more=False,
        panel_chime=False,
        panel_start=False,
        panel_levelling=False,
        panel_box_service=False,
        panel_reload=False,
        panel_diagnostics=None,
        panel_network=False,
        panel_mqtt=False,
        panel_accounts=False,
        panel_network_test=None,
        wifi=False,
        wifi_save=False,
        wifi_forget=False,
        panel_manual=False,
        panel_adjust=False,
        usb_directory=None,
        usb_mount=None,
        job_origin=None,
        job_ca=None,
        reconnect_job=False,
        mqtt_profile=None,
        panel_pairing=None,
        device_report_profile=None,
        notifier_profile=None,
        mqtt_jobs=False,
        model_config=(),
        mqtt_models=False,
        mqtt_queries=False,
        mqtt_materials=False,
        mqtt_agent_events=(),
        agent_requests=(),
        accounts=False,
        client_restarts=False,
        dashboard_restarts=False,
        panel_restarts=False,
        panel_updates=False,
        host_power=False,
        user_services=(),
        update_state=None,
        host_store=None,
        expected_instance=None,
        announcement_origin=None,
        announcement_ca=None,
        mqtt_control=False,
        mqtt_servers=(),
        mqtt_publish=(),
        mqtt_subscribe=(),
        dashboard_zip=None,
        filament_catalog=None,
        filament_presets=None,
        manual_controls=False,
        power_caselight=False,
        wled_strips=(),
        wled_ca=None,
        dashboard_levelling=False,
        network_interfaces=(),
        peripheral_groups=(),
        levelling_bed=0,
    ):
        if manual_controls and not control:
            raise ValueError("Manual gestures require control mode")
        self.agent_requests = set()
        if (client_restarts or panel_restarts) and not (control and library):
            raise ValueError("Client and panel restarts require control and a persistent library")
        if dashboard_restarts and not (control and library and dashboard_zip):
            raise ValueError(
                "Dashboard restarts require a dashboard, control and a persistent library"
            )
        self.dashboard_restarts = dashboard_restarts
        self.client_restarts = client_restarts
        self.panel_restarts = panel_restarts
        self.host_store = None
        if host_store is not None:
            if update_state is not None:
                raise ValueError("Select either a host store or a site update inventory")
            if __package__:
                from .host_store import Store
            else:
                from host_store import Store
            self.host_store = Store(host_store)
            self.host_store.inventory()
            update_state = self.host_store.path
        if panel_updates and not (control and library and update_state):
            raise ValueError(
                "Panel updates require control, a persistent library and an update inventory"
            )
        self.panel_updates = panel_updates
        if (user_services or host_power) and not control:
            raise ValueError("Host controls require control mode")
        self.user_services = set(user_services)
        if len(self.user_services) > 8 or any(
            not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name)
            or name.lower().startswith(("plus4-update-", "plus4-recover-"))
            or name.lower()
            in (
                "klipper",
                "moonraker",
                "makerbase-client",
                "qidilink-client",
                "plus4-boot",
                "plus4-resident",
                "plus4-handover",
                "plus4-bridge",
            )
            for name in self.user_services
        ):
            raise ValueError("Use up to eight auxiliary user service names")
        self.host_power = host_power
        self.power_pending = False
        self.restarting = None
        if accounts and not control:
            raise ValueError("Local accounts require control")
        if announcement_ca and not announcement_origin:
            raise ValueError("Announcement CA needs an HTTPS origin")
        for rule in agent_requests:
            match = re.fullmatch(r"([a-zA-Z0-9_.-]{1,128}):([a-zA-Z0-9_.-]{1,128})", rule)
            if not control or not match or match[2].startswith("notify_"):
                raise ValueError("Use control and a specific AGENT:METHOD for agent requests")
            self.agent_requests.add(match.groups())
        self.manual_controls = manual_controls
        self.power_caselight = power_caselight
        self.lights = lighting.Lights(self, wled_strips, wled_ca)
        self.peripheral_groups = frozenset(peripheral_groups)
        if not self.peripheral_groups.issubset(peripherals.GROUPS):
            raise ValueError("Unknown peripheral group")
        self.peripheral_scan = threading.Lock()
        if dashboard_levelling and not control:
            raise ValueError("Dashboard levelling requires control mode")
        self.dashboard_levelling = dashboard_levelling
        if (
            type(levelling_bed) is not int
            or levelling_bed
            and not (
                (dashboard_levelling or panel_adjust)
                and printing.levelling_temperature(levelling_bed)
            )
        ):
            raise ValueError("Invalid levelling bed temperature or missing permission")
        self.levelling_bed = levelling_bed
        if (mqtt_control or mqtt_servers or mqtt_publish or mqtt_subscribe) and not (
            control and mqtt_profile and mqtt_control
        ):
            raise ValueError("Local MQTT controls require control, MQTT control and a profile")
        regions = {}
        for entry in mqtt_servers:
            name, _, path = entry.partition("=")
            if (
                not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name)
                or name in regions
                or name == "default"
                or not path
            ):
                raise ValueError("Expected unique MQTT region NAME=PROFILE")
            regions[name] = Path(path)
        if regions and (device_report_profile or mqtt_jobs):
            raise ValueError("Remote jobs and device reports require a fixed broker region")
        if device_report_profile and not mqtt_profile:
            raise ValueError("Device reporting requires a private MQTT profile")
        if mqtt_agent_events and not mqtt_profile:
            raise ValueError("Agent forwarding requires a private MQTT profile")
        if mqtt_materials and not mqtt_profile:
            raise ValueError("Material reports require a private MQTT profile")
        if mqtt_queries and not mqtt_profile:
            raise ValueError("Status queries require a private MQTT profile")
        if mqtt_models and not (mqtt_profile and model_config):
            raise ValueError("Model sharing requires public models and a private MQTT profile")
        if panel_pairing and not (
            panel_network
            and mqtt_profile
            and device_report_profile
            and control
            and not (
                mqtt_control or mqtt_materials or mqtt_models or mqtt_queries or mqtt_agent_events
            )
        ):
            raise ValueError(
                "Panel pairing requires panel network, control, device reporting and a dedicated broker"
            )
        if panel_network_test and not (panel_network and control):
            raise ValueError("--panel-network-test requires --panel-network and --control")
        if panel_mqtt:
            if (
                not (panel_network and mqtt_control and library)
                or device_report_profile
                or mqtt_jobs
            ):
                raise ValueError(
                    "--panel-mqtt requires --panel-network, --mqtt-control and --library without device reports or broker jobs"
                )
            if len(regions) >= 32 or any(len(name) > 24 for name in regions):
                raise ValueError("Panel supports 32 MQTT regions of up to 24 characters")
        self.panel_mqtt = panel_mqtt
        if panel_accounts and not (accounts and panel_network and control and library):
            raise ValueError(
                "--panel-accounts requires --control, --accounts, --panel-network and --library"
            )
        self.panel_accounts = panel_accounts
        self.model_config = dashboard.model_config(
            model_config,
            private=(
                None if panel_pairing and not os.path.lexists(mqtt_profile) else mqtt_profile,
                device_report_profile,
                panel_pairing,
                panel_network_test,
                notifier_profile,
                *regions.values(),
            ),
        )
        if mqtt_jobs and not mqtt_profile:
            raise ValueError("Broker job requests require a private MQTT profile")
        if job_origin is not None and (not control or library is None):
            raise ValueError("Remote printing requires control and a persistent private library")
        if reconnect_job and not job_origin:
            raise ValueError("Reconnection requires a remote job origin")
        if job_ca is not None and not job_origin:
            raise ValueError("Supply a job origin for the CA")
        if panel_levelling and not panel_start:
            raise ValueError("Panel levelling requires panel start")
        if panel_box_service and not manual_controls:
            raise ValueError("Panel Box service requires manual controls")
        self.panel_box_service = panel_box_service
        self.panel_reload = panel_reload
        if panel_diagnostics is not None and (
            not panel_diagnostics.is_absolute()
            or panel_diagnostics.resolve() != panel_diagnostics
            or panel_diagnostics == Path("/")
            or panel_diagnostics == work.resolve()
            or panel_diagnostics in work.resolve().parents
        ):
            raise ValueError("Expected a dedicated diagnostic mount")
        self.panel_diagnostics = panel_diagnostics
        self.panel_manual = panel_manual
        self.panel_adjust = panel_adjust
        if (wifi_forget or wifi_save) and not wifi:
            raise ValueError("--panel-wifi-save and --panel-wifi-forget require --panel-wifi")
        if wifi and not (control and panel_network and "wlan0" in network_interfaces):
            raise ValueError(
                "--panel-wifi requires --control --panel-network --network-interface wlan0"
            )
        self.wifi = panel_wifi.Controller(work, wifi_save, forget=wifi_forget) if wifi else None
        self.panel_socket = (
            panel_more
            or panel_restarts
            or panel_updates
            or panel_mqtt
            or panel_accounts
            or panel_network_test is not None
            or panel_pairing is not None
            or wifi
            or panel_adjust
            or panel_manual
            or panel_start
            or panel_box_service
            or panel_reload
            or panel_diagnostics is not None
        )
        if panel_chime and not panel_more:
            raise ValueError("--panel-chime requires --panel-more")
        if self.panel_socket and (
            not control
            or os.name != "posix"
            or work.stat().st_uid != os.geteuid()
            or work.stat().st_mode & 0o077
        ):
            raise ValueError("Panel start requires control mode and a private service runtime")
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise ValueError("Use a private 32-byte hexadecimal API key")
        self.key, self.work, self.control = key, work, control
        if panel_network and not {"wlan0", "eth0"}.intersection(network_interfaces):
            raise ValueError("Panel network view requires eth0 or wlan0")
        self.panel_network = panel_network
        if panel_file_icons and not panel_thumbnails:
            raise ValueError("--panel-file-icons requires --panel-thumbnails")
        self.panel_files = panel_files or self.panel_socket or panel_thumbnails or panel_network
        self.panel_start = panel_start
        self.panel_levelling = panel_levelling
        self.panel_response = []
        self.panel_stamp = -1
        self.studio_profile = studio_profile
        if job_mapping and not control:
            raise ValueError("--job-mapping requires --control")
        self.job_mapping = job_mapping
        self.studio_box_status = studio_box_status
        self.instance = None
        self.endstop_lock = threading.Lock()
        self.config_view = None
        self.catalog = dashboard.Catalog(filament_catalog) if filament_catalog else None
        self.box_view = box_view.BoxView(filament_presets)
        self.box_view.catalog = self.catalog
        self.events = bridge_rpc.Notifications()
        self.updates = updates.Manager(update_state, self.events)
        if panel_updates and "system" not in self.updates.names:
            raise ValueError("Panel updates require a system record")
        self.status_queries = itertools.count()
        initial = self.snapshot(history=True)
        if expected_instance and self.instance != expected_instance:
            raise ValueError("Print service changed during bridge startup")
        self.notifier = None
        if notifier_profile:
            if os.name != "posix":
                raise ValueError("Notifications require private POSIX profiles")
            if __package__:
                from .notifier import Notifier
            else:
                from notifier import Notifier
            self.notifier = Notifier(notifier_profile, initial)
        self.announcements = Announcements(self.events)
        self.announcements.observe(initial)
        self.host = dashboard.Host(network_interfaces)
        self.host.observe()
        self.temperatures = Temperatures()
        self.temperatures.observe(initial)
        self.lock = threading.Lock()
        self.connections = threading.BoundedSemaphore(12)
        self.sockets = threading.BoundedSemaphore(4)
        self.console = dashboard.Console(self.events, manual.HELP if manual_controls else None)
        self.camera = camera.configured(camera_source)
        self.tickets = camera.Tickets()
        self.closing = threading.Event()
        self.resources = contextlib.ExitStack()
        if self.camera:
            self.resources.callback(self.camera.close)
        try:
            self.dashboard = (
                dashboard.Dashboard(dashboard_zip) if dashboard_zip is not None else None
            )
            if self.dashboard:
                self.resources.callback(self.dashboard.archive.close)
            self.inbox = tempfile.TemporaryDirectory(dir=work)
            self.resources.callback(self.inbox.cleanup)
            self.pictures = (
                panel_images.Publisher(Path(self.inbox.name), icons=panel_file_icons)
                if panel_thumbnails
                else None
            )
            self.library = Library(Path(self.inbox.name), library)
            self.accounts = None
            self.exports = {}
            if usb_mount is not None and (
                not usb_directory or os.name != "posix" or os.geteuid() == 0
            ):
                raise ValueError("--usb-mount requires --usb and an unprivileged Linux account")
            self.usb = usb.Media(usb_directory, self, usb_mount) if usb_directory else None
            if self.usb and self.usb.volume:
                self.resources.callback(self.usb.volume.close)
            if library is not None:
                # Only one process may reconcile a library with Klippy.
                import fcntl

                fd = os.open(library, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                self.resources.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if accounts:
                if __package__:
                    from .accounts import Accounts
                else:
                    from accounts import Accounts
                self.accounts = Accounts(self.library)
            if announcement_origin:
                self.announcements.configure(
                    self.library, cloud.origin(announcement_origin), announcement_ca
                )
            self.recorder = (
                self.resources.enter_context(
                    timelapse.Recorder(
                        recording,
                        self.camera,
                        lambda detail: self.events.publish("notify_timelapse_event", detail),
                    )
                )
                if recording
                else None
            )
            self.reconnect_job = reconnect_job
            self.cloud = cloud.Jobs(self, job_origin, job_ca) if job_origin is not None else None
            if self.cloud:
                self.resources.callback(self.cloud.close)
            self.broker = None
            self.reporter = None
            self.pairing = None
            self.network_test = None
            if panel_network_test:
                if __package__:
                    from .device_report import NetworkTest
                else:
                    from device_report import NetworkTest
                self.network_test = NetworkTest(panel_network_test, network_interfaces)
                self.resources.callback(self.network_test.close)
            if panel_pairing:
                if __package__:
                    from .pairing import Controller
                else:
                    from pairing import Controller
                self.pairing = Controller(
                    self, panel_pairing, device_report_profile, mqtt_profile, jobs=mqtt_jobs
                )
                self.resources.callback(self.pairing.close)
            elif mqtt_profile:
                if __package__:
                    from .mqtt_bridge import Broker
                else:
                    from mqtt_bridge import Broker
                self.broker = Broker(
                    self,
                    mqtt_profile,
                    mqtt_jobs,
                    mqtt_agent_events,
                    materials=mqtt_materials,
                    models=mqtt_models,
                    queries=mqtt_queries,
                    control=mqtt_control,
                    panel=panel_mqtt,
                    regions=regions,
                    publish=mqtt_publish,
                    subscribe=mqtt_subscribe,
                )
                if device_report_profile:
                    if __package__:
                        from .device_report import Reporter
                    else:
                        from device_report import Reporter
                    self.reporter = Reporter(device_report_profile, self.broker, mqtt_profile)
            self.preferences = Preferences(self.library)
            self.more = (
                catalog.panel_more.Controller(self, panel_file_icons, panel_chime)
                if panel_more
                else None
            )
            self.client_settings = self.preferences.config("POST", "select_all", {})
            self.views = camera.Views(self.library, self.events)
            self.queue = Queue(self.library)
            self.history = History(self.library, self.instance, self.events)
            self.history.observe(initial, force=True)
            self.logs = dashboard.ServiceLogs()
            self.logs.observe(self, initial["status"])
            if reconnect_job and not (panel_pairing and mqtt_jobs and not self.broker):
                self.cloud.reconnect(initial["status"])
            if self.panel_socket:
                channel = self.resources.enter_context(
                    socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                )
                channel.bind(str(Path(self.inbox.name) / "panel.sock"))
                channel.settimeout(0.2)
            super().__init__(("127.0.0.1", port), Handler)
            if self.panel_socket:
                worker = threading.Thread(target=self._panel_loop, args=(channel,), daemon=True)
                worker.start()
                self.resources.callback(worker.join)
        except Exception:
            self.resources.close()
            raise

    def refresh_panel(self):
        if self.panel_files:
            more = self.more.snapshot() if self.more else None
            if more and self.pictures:
                self.pictures.icons = more["icons"] is True
            addresses = None
            if self.panel_network:
                links = self.host.system_info()["system_info"]["network"]
                addresses = {
                    name: next(
                        (
                            row["address"]
                            for row in links.get(name, {}).get("ip_addresses", [])
                            if row["family"] == "ipv4" and not row["is_link_local"]
                        ),
                        None,
                    )
                    for name in ("wlan0", "eth0")
                    if name in self.host.interfaces
                }
            catalog.publish(
                self.work,
                self.instance,
                self.library,
                Path(self.inbox.name).name if self.panel_start else "",
                self.recorder.settings["enabled"] if self.recorder else None,
                self.panel_response,
                self.usb,
                self.pictures.folder.name if self.pictures else "",
                self.box_view.panel_labels(include_external=True),
                levelling=self.panel_levelling,
                box_route=Path(self.inbox.name).name if self.panel_box_service else "",
                reload_route=Path(self.inbox.name).name if self.panel_reload else "",
                diagnostics_route=Path(self.inbox.name).name if self.panel_diagnostics else "",
                restart_route=Path(self.inbox.name).name if self.panel_restarts else "",
                updates=self.updates.panel_view(Path(self.inbox.name).name, self.power_pending)
                if self.panel_updates
                else None,
                network=addresses,
                icons=bool(self.pictures and self.pictures.icons),
                job_mapping=self.job_mapping and self.panel_start,
                pairing=self.pairing.snapshot() if self.pairing else None,
                more=more,
                mqtt=self.broker.panel_status() if self.panel_mqtt else None,
                accounts=self.accounts.panel_view(Path(self.inbox.name).name)
                if self.panel_accounts
                else None,
                network_test=[
                    Path(self.inbox.name).name,
                    self.network_test.interfaces,
                    *self.network_test.result,
                ]
                if self.network_test
                else None,
                wifi_route=Path(self.inbox.name).name if self.wifi else "",
                wifi=self.wifi.snapshot
                if self.wifi and time.monotonic() < self.wifi.until
                else None,
                manual_route=Path(self.inbox.name).name if self.panel_manual else "",
                adjust_bed=self.levelling_bed if self.panel_adjust else 0,
                adjust_route=Path(self.inbox.name).name if self.panel_adjust else "",
            )
            if self.pictures:
                self.pictures.refresh(self.library, self.usb)

    def _panel_loop(self, channel):
        # The private datagram socket has no durable queue or retry path.
        while not self.closing.is_set():
            try:
                data = channel.recv(1025)
            except socket.timeout:  # noqa: UP041 - distinct on Python 3.7
                continue
            except OSError:
                return
            if len(data) <= 1024 and not self.closing.is_set():
                self.panel_request(data)
                del data

    def check_panel(self, instance, stamp, *, permission=None, max_age=2, mapping=False):
        sample = printctl.request(
            self.work,
            "objects/query",
            timeout=1,
            objects={
                "plus4_handover": ["instance", "panel", "lanes", "colour"]
                if mapping
                else ["instance", "panel"],
                **({"plus4_box box1": None} if mapping else {}),
                "plus4_panel": None,
                "webhooks": ["state"],
                "print_stats": ["state", "filename"],
                "pause_resume": ["is_paused"],
                "virtual_sdcard": ["is_active", "file_path"],
            },
        )
        status = sample["status"]
        require(
            (self.panel_start if permission is None else permission)
            and self.control
            and not self.closing.is_set()
            and status["plus4_handover"]["instance"] == self.instance
            and status["plus4_panel"] == {"profile": "2.1.3", "instance": instance, "job": 0}
            and status["webhooks"]["state"] == "ready"
            and status["print_stats"]["state"] in ("standby", "complete", "cancelled")
            and status["pause_resume"]["is_paused"] is False
            and status["virtual_sdcard"]["is_active"] is False
            and status["virtual_sdcard"].get("file_path") is None
            and 0 <= sample["eventtime"] - stamp < max_age
        )

        return status

    def panel_service(self, message):
        request, stamp, panel, action, *args = message
        require(
            all(isinstance(v, str) and re.fullmatch("[a-f0-9]{32}", v) for v in (request, panel))
            and type(stamp) in (int, float)
        )
        if action in ("account-create", "account-reset", "account-delete"):
            require(self.panel_accounts and len(args) == 2 and stamp > self.panel_stamp)
            with self.exclusive(), self.accounts.lock:
                status = self.check_panel(panel, stamp, permission=self.panel_accounts)
                require(status["plus4_handover"].get("panel") == "connected")
                self.panel_stamp = stamp
                self.accounts.panel_change(action, *args)
            return
        if action == "panel-update":
            require(
                self.panel_updates
                and len(args) == 1
                and math.isfinite(stamp)
                and stamp > self.panel_stamp
            )
            with self.exclusive():
                _report, info = self.maintenance_state()
                status = self.check_panel(panel, stamp, permission=self.panel_updates)
                require(status["plus4_handover"].get("panel") == "connected")
                self.panel_stamp = stamp
                self.updates.panel_apply(
                    args[0],
                    lambda unit, expected: self.install(
                        unit, info["profile"], stamp, expected, panel=panel
                    ),
                )
            return
        if action == "panel-restart":
            require(
                self.panel_restarts
                and len(args) == 1
                and args[0] in ("restart", "firmware_restart")
                and stamp > self.panel_stamp
            )
            with self.exclusive():
                _report, info = self.maintenance_state()
                status = self.check_panel(panel, stamp, permission=self.panel_restarts)
                require(status["plus4_handover"].get("panel") == "connected")
                self.panel_stamp = stamp
                self.request_restart(args[0], info["profile"], stamp, panel=panel)
            return
        if action in ("mqtt-connect", "mqtt-disconnect", "mqtt-region"):
            require(self.panel_mqtt and len(args) == 2 and stamp > self.panel_stamp)
            status = self.check_panel(panel, stamp, permission=True)
            require(status["plus4_handover"].get("panel") == "connected")
            self.panel_stamp = stamp
            self.broker.request(action, {}, panel=args)
            return
        if action in ("more-toggle", "notice-hide"):
            require(
                self.more
                and self.control
                and not self.closing.is_set()
                and len(args) == 2
                and stamp > self.panel_stamp
            )
            if action == "more-toggle":
                status = self.check_panel(panel, stamp, permission=True)
                require(status["plus4_handover"].get("panel") == "connected")
                self.more.toggle(*args)
            else:
                self.more.suppress(args[0], panel, args[1], stamp)
            self.panel_stamp = stamp
            return
        if action == "network-back":
            test = self.network_test
            require(test and args == [test.result[0]] and test.result[0] and panel == test.panel)
            test.cancelled.set()
            return
        if action == "network-test":
            require(self.network_test and len(args) == 2 and stamp > self.panel_stamp)

            def current():
                try:
                    state = self.check_panel(panel, stamp, permission=True, max_age=15)
                    return state["plus4_handover"].get("panel") == "connected"
                except Failure:
                    return False

            status = self.check_panel(panel, stamp, permission=True)
            require(status["plus4_handover"].get("panel") == "connected")
            self.network_test.start(request, panel, *args, current)
            self.panel_stamp = stamp
            return
        if action in (
            "pair-open",
            "pair-live",
            "pair-visible",
            "pair-stop",
            "pair-ask",
            "pair-back",
            "pair-drop",
        ):
            require(
                self.pairing
                and len(args) == 1
                and math.isfinite(stamp)
                and stamp > self.panel_stamp
            )
            if action != "pair-stop":
                status = self.check_panel(panel, stamp, permission=True)
                require(status["plus4_handover"].get("panel") == "connected")
            self.pairing.handle(request, stamp, panel, action, args[0])
            if action != "pair-stop":
                self.panel_stamp = stamp
            return
        if action in ("wifi-scan", "wifi-join", "wifi-forget"):
            require(self.wifi is not None)

            def guard(max_age=25):
                status = self.check_panel(panel, stamp, permission=True, max_age=max_age)
                require(status["plus4_handover"].get("panel") == "connected")

            with self.exclusive():
                require(stamp > self.panel_stamp)
                guard(2)
                self.panel_stamp = stamp
                if action == "wifi-scan":
                    require(args == [None])
                    self.wifi.scan(request, panel)
                elif action == "wifi-forget":
                    (revision,) = args
                    self.wifi.remove(panel, revision, guard)
                    self.host.network_due = 0
                else:
                    revision, selection = args
                    require(isinstance(selection, list) and len(selection) == 2)
                    self.wifi.join(panel, revision, *selection, guard)
                    self.host.network_due = 0
            return
        if action == "panel-prepare":
            extra = {}
            if self.levelling_bed:
                motion, heat = args
                require(isinstance(heat, list) and len(heat) == 2)
                target, limit = heat
                require(
                    type(limit) is int
                    and limit == self.levelling_bed
                    and printing.levelling_temperature(target)
                    and target <= limit
                )
                extra["bed_target"] = str(target)
            else:
                (motion,) = args
            require(type(motion) in (float, int))
            with self.exclusive():
                require(stamp > self.panel_stamp)
                self.check_panel(panel, stamp, permission=self.panel_adjust)
                self.panel_stamp = stamp
                self.panel_response = [request, "preparing"]
                result = printctl.request(
                    self.work,
                    "plus4/prepare",
                    action=action,
                    sample=stamp,
                    instance=self.instance,
                    panel=panel,
                    print_time=motion,
                    ticket=request,
                    timeout=2110,
                    **extra,
                )
                require(result["phase"] == "complete")
            return
        if action == "panel-manual":
            gesture, print_time = args
            require(isinstance(gesture, dict) and type(print_time) in (int, float))
            op = manual.panel_operation(gesture["widget"], gesture["value"])
            with self.exclusive():
                require(stamp > self.panel_stamp)
                status = self.check_panel(panel, stamp, permission=self.panel_manual)
                self.panel_stamp = stamp
                stats = status["print_stats"]
                accepted = printctl.request(
                    self.work,
                    "plus4/panel_manual",
                    instance=self.instance,
                    panel=panel,
                    sample=stamp,
                    print_time=print_time,
                    gesture=gesture,
                    state=stats["state"],
                    filename=stats["filename"],
                    timeout=180 if op.kind == "home" else 5,
                )
                require(accepted.get("accepted") is True)
            return
        if action == "panel-diagnostics":
            require(args == [True] and type(args[0]) is bool)
            with self.exclusive():
                require(stamp > self.panel_stamp)
                self.check_panel(panel, stamp, permission=self.panel_diagnostics is not None)
                self.panel_stamp = stamp
            usb.export_diagnostics(self)
            return
        if action in ("panel-tag-boot", "panel-tag-insert"):
            require(len(args) == 1 and type(args[0]) is bool)
            name = action.split("-")[-1]
            with self.exclusive():
                require(stamp > self.panel_stamp)
                self.check_panel(
                    panel, stamp, permission=self.panel_box_service and self.manual_controls
                )
                self.panel_stamp = stamp
                result = printctl.request(
                    self.work,
                    "plus4/reader-setting",
                    instance=self.instance,
                    setting=name,
                    panel=panel,
                    enable="0" if args[0] else "1",
                    sample=stamp,
                    timeout=3,
                )
                require(result.get(name) is not args[0] and type(result.get(name)) is bool)
            return
        if action == "panel-reload":
            require(len(args) == 1 and type(args[0]) is bool)
            with self.exclusive():
                require(stamp > self.panel_stamp)
                self.check_panel(panel, stamp, permission=self.panel_reload)
                self.panel_stamp = stamp
                result = printctl.request(
                    self.work,
                    "plus4/colour",
                    action=action,
                    instance=self.instance,
                    panel=panel,
                    sample=stamp,
                    enable="0" if args[0] else "1",
                    timeout=3,
                )
                require(result.get("auto_reload") is (not args[0]))
            return
        slot, evidence = args
        require(
            self.panel_box_service
            and self.manual_controls
            and action in ("panel-box-load", "panel-box-unload", "panel-box-eject", "panel-box-tag")
            and isinstance(slot, str)
            and re.fullmatch("slot[0-3]", slot)
            and isinstance(evidence, dict)
            and type(evidence.get("print_time")) in (int, float)
        )
        with self.exclusive():
            require(stamp > self.panel_stamp)
            self.check_panel(
                panel, stamp, permission=self.panel_box_service and self.manual_controls
            )
            self.panel_stamp = stamp
            if action == "panel-box-tag":
                self.scan_tag(self.snapshot(), int(slot[-1]), selection=(panel, stamp, evidence))
                return
            accepted = printctl.request(
                self.work,
                "plus4/colour",
                action=action,
                slot=slot,
                instance=self.instance,
                sample=stamp,
                print_time=evidence["print_time"],
                panel=panel,
                evidence=evidence,
                timeout=3,
            )
            require(accepted.get("phase") == "box_start" and accepted.get("operation_slot") == slot)

    def panel_request(self, data):
        request = None
        result = "declined"
        try:
            message = json.loads(data)
            if isinstance(message, list) and len(message) in (5, 6):
                request = message[0]
                self.panel_service(message)
                self.panel_response = [request, "accepted"]
                return
            require(isinstance(message, list) and len(message) == 7)
            request, stamp, panel, name, key, action, enabled = message
            revision, plate = panel_images.split_key(key)
            require(
                all(
                    isinstance(v, str) and re.fullmatch("[0-9a-f]{32}", v) for v in (request, panel)
                )
                and type(stamp) in (int, float)
                and stamp > self.panel_stamp
                and isinstance(name, str)
                and catalog.label(name) == name
                and (
                    action in ("start", "record")
                    or action == "level-start"
                    and self.panel_levelling
                )
            )
            with self.exclusive():
                mapped = isinstance(enabled, dict)
                current = self.check_panel(panel, stamp, mapping=mapped)
                self.panel_stamp = stamp
                library = self.source(name)
                metadata = library.metadata(name, plate=plate)
                require(metadata["uuid"] == revision)
                if plate is not None:
                    require(metadata.get("plateindex") == plate)
                elif name.lower().endswith(".3mf"):
                    # Old or truncated selections cannot implicitly pick a multi-plate default.
                    with library.connect() as db:
                        require(
                            not db.execute(
                                "SELECT 1 FROM plates WHERE job=?", (revision,)
                            ).fetchone()
                        )
                if action == "record":
                    require(self.recorder and type(enabled) is bool)
                    with self.recorder.lock:
                        require(self.recorder.settings["enabled"] is enabled)
                        self.recorder.configure({"enabled": not enabled})
                    result = "updated"
                else:
                    assignment = None
                    if mapped:
                        require(self.job_mapping and set(enabled) == {"consumable", "evidence"})
                        assignment = Assignment(current["plus4_handover"], enabled["consumable"])
                        require(sorted(assignment.tools) == metadata.get("box_tools"))
                    else:
                        require(enabled is None or type(enabled) is bool)
                        require(not self.job_mapping or self.mode() != "start-auto")

                    def checked():
                        latest = self.check_panel(panel, stamp, mapping=mapped)
                        if mapped:
                            evidence = catalog.mapping_evidence(
                                latest,
                                self.box_view.panel_labels(include_external=True),
                            )
                            require(evidence and evidence == enabled["evidence"])
                        if action == "level-start":
                            self.panel_response = [request, "preparing"]

                    self.start(
                        name,
                        revision,
                        plate=plate,
                        before_dispatch=checked,
                        panel_request=(request, panel) if self.more else None,
                        assignment=assignment,
                        level_panel=printctl.PanelStart(self.instance, panel, stamp)
                        if action == "level-start"
                        else None,
                    )
                    result = "accepted"
        except (
            Failure,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            OverflowError,
            OSError,
            sqlite3.Error,
        ):
            pass
        if isinstance(request, str) and re.fullmatch("[0-9a-f]{32}", request):
            self.panel_response = [request, result]

    def _monitor(self, stop):
        # Observe local and panel controls even with no HTTP clients. Keep
        # polling and disk I/O off the accept and emergency control paths.
        while not stop.wait(0.5 if self.recorder else 1):
            self.announcements.wake(time.time())
            try:
                sample = self.read_status(
                    {
                        **dict.fromkeys(TEMPERATURES),
                        "aht10 box1": ["temperature", "humidity"],
                        box_view.MONITOR: None,
                        "filament_switch_sensor filament": None,
                        "heaters": ["available_sensors", "available_monitors"],
                        "plus4_run_log": None,
                        "print_stats": None,
                        "webhooks": ["state"],
                        "plus4_handover": [
                            "instance",
                            "panel",
                            "preparation",
                            "preparation_fault_id",
                            "feed_fault_id",
                            "timelapse",
                            "slot",
                            "colour",
                            "feed",
                            "reader_labels",
                            "box_environment",
                        ],
                    },
                )
                if self.notifier:
                    self.notifier.observe(sample)
                if self.more:
                    self.more.observe(sample)
                self.announcements.observe(sample)
                self.history.observe(sample)
                self.logs.observe(self, sample["status"])
                self.temperatures.observe(sample)
                # Share a filtered snapshot without reading SQLite in each socket loop.
                if self.events.count():
                    try:
                        self.client_settings = self.preferences.config("POST", "select_all", {})
                    except sqlite3.Error:
                        pass  # Keep the previous sample while the library is busy.
                self.host.observe()
                self.box_view.observe(sample, monitor=True)
                try:
                    self.refresh_panel()
                except (OSError, ValueError, sqlite3.Error):
                    # The previous catalog expires independently of camera and history.
                    pass
                if self.recorder:
                    try:
                        self.recorder.observe(sample["status"], lambda: self.snapshot()["status"])
                    except (Failure, OSError, ValueError, KeyError, RuntimeError):
                        self.recorder.error = "Capture unavailable. Check camera and storage."
            except bridge_rpc.KlippyUnavailable as exc:
                self.logs.observe(self, None)
                if exc.status == 409:
                    return
            except Failure:
                return
            except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
                continue

    def _paired_reports(self, stop):
        while not stop.is_set():
            if self.pairing.ready.wait(0.2):
                self.pairing.activate(stop)
                return

    def serve_forever(self, poll_interval=0.5):
        stop = threading.Event()
        monitor = threading.Thread(target=self._monitor, args=(stop,), daemon=True)
        media = (
            threading.Thread(target=self.usb.monitor, args=(stop,), daemon=True)
            if self.usb
            else None
        )
        # Binding loss must not stop local supervision or cancel a print.
        remote_stop = self.pairing.stop if self.pairing else threading.Event()
        reporter = (
            threading.Thread(target=self.reporter.run, args=(remote_stop,), daemon=True)
            if self.reporter and not self.pairing
            else None
        )
        broker = (
            threading.Thread(target=self.broker.run, args=(remote_stop,), daemon=True)
            if self.broker
            else None
        )
        if self.pairing:
            broker = threading.Thread(target=self._paired_reports, args=(remote_stop,), daemon=True)
        notifications = None
        if self.notifier:
            notifications = threading.Thread(target=self.notifier.run, args=(stop,), daemon=True)
            notifications.start()
        if media:
            media.start()
        if reporter:
            reporter.start()
        if broker:
            broker.start()
        monitor.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            self.closing.set()
            stop.set()
            remote_stop.set()
            monitor.join()
            if notifications:
                notifications.join(timeout=6)
            if media:
                media.join()
            if broker:
                broker.join()
            if reporter:
                reporter.join(timeout=6)

    def server_close(self):
        self.closing.set()
        super().server_close()
        self.resources.close()

    def process_request(self, request, address):
        if not self.connections.acquire(False):
            self.shutdown_request(request)
            return
        request.settimeout(15)
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.connections.release()

    def config_items(self):
        return [
            view.item for view in (self.config_view, self.catalog, self.box_view.presets) if view
        ] + [info for info, _ in self.exports.copy().values()]

    def export_zip(self, params):
        require("items" in params and params.keys() <= {"items", "dest", "store_only"})
        items = params["items"]
        if isinstance(items, str):
            items = items.split(",")
        require(isinstance(items, list) and 1 <= len(items) <= 256)
        stored = params.get("store_only", False)
        require(type(stored) is bool or stored in ("true", "false"))
        dest = params.get("dest", time.strftime("config/collection-%Y%m%d-%H%M%S.zip"))
        require(
            isinstance(dest, str)
            and re.fullmatch(r"config/[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}[.]zip", dest)
        )
        name = dest[7:]
        with self.exclusive():
            if name in self.exports:
                raise Failure(409, "Archive exists")
            if len(self.exports) >= 8:
                raise Failure(507, "Remove a previous export")
            views = {
                view.item["path"]: view.data
                for view in (self.config_view, self.catalog, self.box_view.presets)
                if view
            }
            with tempfile.NamedTemporaryFile(
                dir=self.inbox.name, suffix=".zip", delete=False
            ) as tmp:
                path = Path(tmp.name)
            try:
                self.library.collection(items, views, stored in (True, "true"), path)
                info = path.stat()
                if info.st_size + sum(i["size"] for i, _ in self.exports.values()) > MAX_JOB:
                    raise Failure(507, "Archive storage full")
                item = {
                    "path": name,
                    "size": info.st_size,
                    "modified": info.st_mtime,
                    "permissions": "rw",
                }
                self.exports[name] = (item, path)
            except Exception:
                path.unlink()
                raise
            destination = dict(item, root="config")
            self.events.publish(
                "notify_filelist_changed", {"action": "create_file", "item": destination}
            )
            return {"action": "zip_files", "destination": destination}

    def read_status(self, objects):
        started = next(self.status_queries)
        try:
            report = printctl.request(self.work, "objects/query", timeout=3, objects=objects)
        except (OSError, RuntimeError) as exc:
            self.events.klippy(started, "disconnected")
            raise bridge_rpc.KlippyUnavailable(503, "Print service unavailable") from exc
        status = report["status"]
        instance = status.get("plus4_handover", {}).get("instance")
        if not instance or self.instance not in (None, instance):
            self.events.klippy(started, "disconnected")
            raise bridge_rpc.KlippyUnavailable(409, "Restart the bridge for this print service")
        if not self.events.klippy(started, status["webhooks"]["state"]):
            raise bridge_rpc.KlippyUnavailable(503, "Status superseded by a connection change")
        if self.instance is None:
            self.instance = instance
        return report

    def level(self, command, report, script):
        if not self.dashboard_levelling:
            raise Failure(403, "Dashboard levelling disabled")
        status = report["status"]
        tool = status.get("toolhead") or {}
        if (
            status["webhooks"]["state"] != "ready"
            or status["print_stats"]["state"] not in ("standby", "complete", "cancelled")
            or type(tool.get("print_time")) not in (int, float)
            or (command != "BED_MESH_CLEAR" and tool.get("homed_axes") != "xyz")
        ):
            raise Failure(409, "Check service, job and homing before levelling")
        extra = {}
        if command == "BED_MESH_PROFILE":
            match = re.fullmatch(
                r'BED_MESH_PROFILE +(LOAD|SAVE|REMOVE)=(?:"([^"]+)"|([^ ]+))',
                script.strip(),
                re.ASCII | re.IGNORECASE,
            )
            require(match)
            operation = match[1].upper()
            name = match[2] or match[3]
            require(printing.valid_profile(operation, name))
            extra.update(operation=operation, profile=name)
        elif command == "BED_MESH_CALIBRATE" and self.levelling_bed:
            extra["bed_target"] = str(self.levelling_bed)
        with self.exclusive():
            result = printctl.request(
                self.work,
                "plus4/prepare",
                action=bridge_rpc.LEVELLING[command],
                sample=report["eventtime"],
                instance=self.instance,
                print_time=tool["print_time"],
                timeout=5 if command == "BED_MESH_PROFILE" else 2110,
                **extra,
            )
            expected = {"BED_MESH_CALIBRATE": "complete", "BED_MESH_PROFILE": "profile"}.get(
                command, "idle"
            )
            if result != {"phase": expected, "step": None}:
                raise Failure(409, "Verify bed levelling locally")
            self.console.record(command)
        return "ok"

    def endstops(self, status):
        if status["webhooks"]["state"] != "ready":
            raise Failure(409, "Endstops require a ready print service")
        if not self.endstop_lock.acquire(blocking=False):
            raise Failure(409, "Endstop query in progress")
        try:
            try:
                result = printctl.request(self.work, "query_endstops/status", timeout=3)
            except (OSError, RuntimeError, ValueError) as exc:
                raise Failure(503, "Endstop readings unavailable") from exc
            names = ("stepper_x", "stepper_y", "stepper_z")
            if (
                not isinstance(result, dict)
                or set(result) != set(names)
                or any(value not in ("open", "TRIGGERED") for value in result.values())
            ):
                raise Failure(503, "Invalid endstop readings")
            # The native webhook has no instance parameter. Check service
            # ownership again after waiting for the G-code mutex and MCUs.
            after = self.read_status({"webhooks": ["state"], "plus4_handover": ["instance"]})
            if after["status"]["webhooks"]["state"] != "ready":
                raise Failure(409, "Print service no longer ready")
            return {name: result[name] for name in names}
        finally:
            self.endstop_lock.release()

    def snapshot(self, *, history=False):
        objects = dict.fromkeys(OBJECTS)
        if not self.config_view:
            objects["configfile"] = ["config", "settings"]
        if history:
            objects["plus4_run_log"] = None
        report = self.read_status(objects)
        status = report["status"]
        source = status.get("configfile")
        if source and not self.config_view:
            self.config_view = dashboard.ConfigView(source, levelling=self.dashboard_levelling)
        if self.config_view:
            status = dict(status, configfile=self.config_view.public)
            report = dict(report, status=status)
        uid = status["plus4_handover"].get("job_uid")
        if uid and "print_stats" in status:
            status["print_stats"] = dict(status["print_stats"], uid=uid)
        return report

    def readers_available(self, status):
        return (
            self.control
            and self.manual_controls
            and self.catalog
            and printing.valid_readers(status["plus4_handover"].get("reader_map"))
        )

    def scan_tag(self, report, lane, *, selection=None):
        if not self.manual_controls:
            raise Failure(403, "Manual Box service is disabled")
        status = report["status"]
        if not self.readers_available(status):
            raise Failure(409, "Commission the readers and load a filament catalogue first")

        def evidence(state):
            box = state.get(box_view.MONITOR, {})
            if (
                not box_view.online(box)
                or not box["present"][lane]
                or type(box.get("path_changes")) is not int
            ):
                raise Failure(409, "Check Box inputs")
            return printing.box_evidence(
                box, state["toolhead"]["print_time"], state["plus4_box_guard"]["slot"]
            )

        before = evidence(status)
        if selection:
            panel, stamp, selected = selection
            require(selected == before)
        self.box_view.forget_tag(lane)
        sample = printctl.request(
            self.work,
            "plus4/reader",
            instance=self.instance,
            slot=f"slot{lane}",
            sample=report["eventtime"],
            evidence=before,
            timeout=3,
        )
        current = self.snapshot()
        if before != evidence(current["status"]):
            raise Failure(409, "Box changed during tag scan")
        if selection:
            self.check_panel(
                panel, stamp, permission=self.panel_box_service and self.manual_controls
            )
        self.box_view.observe(current, tag=(self.catalog.public, lane, sample))

    def mode(self):
        colour = self.snapshot()["status"]["plus4_handover"]["colour"]
        if colour:
            return "start-auto" if colour["automatic"] else "start-colour"
        return "start"

    def profile(self, mode, *, idle=False):
        identity = printctl.request(self.work, "plus4/ownership", action="inspect", timeout=3)
        if idle and identity.get("idle") is not True:
            raise Failure(409, "Expected a cold stationary printer")
        if not re.fullmatch("[0-9a-f]{64}", identity.get("profile", "")) or identity.get("sealed"):
            raise Failure(409, "Print profile unavailable")
        return ("studio/" if self.studio_profile else "native/") + mode + "/" + identity["profile"]

    def start(
        self,
        name,
        expected=None,
        ticket=None,
        *,
        before_dispatch=None,
        panel_request=None,
        plate=None,
        level_panel=None,
        assignment=None,
    ):
        self.queue.check_claims()
        self.history.observe(self.snapshot(history=True), force=True)
        mode = self.mode()
        library = self.source(name)
        metadata = library.metadata(name, plate=plate)
        if self.usb and library is self.usb.library:
            self.usb.verify(name, metadata["uuid"])
        if expected is not None and expected != metadata["uuid"]:
            raise Failure(409, "Upload changed")

        def staged(source):
            if assignment:
                assignment.verify(self.snapshot()["status"]["plus4_handover"])
                if self.profile(mode) != profile:
                    raise Failure(409, "Print profile changed")
            if self.usb and library is self.usb.library:
                self.usb.verify(name, metadata["uuid"])
            if before_dispatch:
                before_dispatch()
            self.history.stage(source, metadata)
            if self.more and panel_request:
                self.more.stage(*panel_request, source, metadata)

        profile = self.profile(mode)
        with library.select(name, profile, metadata["uuid"], plate=plate) as path:
            if assignment:
                require(self.job_mapping and mode == "start-auto")
                assignment.verify(self.snapshot()["status"]["plus4_handover"])
                path = assignment.translate(path, metadata)
            if mode != self.mode():
                raise Failure(409, "Print mode changed")
            with self.queue.dispatch(ticket) if ticket else contextlib.nullcontext():
                if level_panel is None:
                    printctl.operate(self.work, mode, path, staged=staged)
                else:
                    require(self.panel_levelling and mode in ("start", "start-auto"))
                    action = "prepare-auto" if mode == "start-auto" else "prepare-start"
                    printctl.operate(self.work, action, path, staged=staged, panel=level_panel)

    def queue_request(self, action, params):
        with self.exclusive():
            if action == "job":
                require(
                    "filenames" in params and params.keys() <= {"filenames", "reset", "plateindex"}
                )
                names = params["filenames"]
                if isinstance(names, str):
                    names = names.split(",")
                require(
                    isinstance(names, list)
                    and 0 < len(names) <= 256
                    and all(isinstance(n, str) and n for n in names)
                )
                reset = params.get("reset", False)
                require(type(reset) is bool or reset in ("true", "false"))
                plates = [None] * len(names)
                if "plateindex" in params:
                    indices = params["plateindex"]
                    if not isinstance(indices, list):
                        indices = [indices] * len(names)
                    require(
                        len(indices) == len(names)
                        and all(
                            type(p) in (str, int) and re.fullmatch(r"[1-9][0-9]{0,3}", str(p))
                            for p in indices
                        )
                    )
                    plates = [str(p) for p in indices]
                self.queue.enqueue(names, reset in (True, "true"), plates)
            elif action == "jump":
                require(set(params) == {"job_id"} and isinstance(params["job_id"], str))
                self.queue.jump(params["job_id"])
            elif action == "start":
                require(not params)
                state = self.snapshot()["status"]
                if state["print_stats"]["state"] not in ("standby", "complete", "cancelled"):
                    raise Failure(409, "Printer is busy")
                ticket, name, identity, plate = self.queue.next_job()
                self.start(name, identity, ticket, plate=plate)
            elif action == "pause":
                require(not params)  # Paused between jobs by design.
            else:
                raise Failure(404, "Unknown queue operation")
            event = {
                "job": "jobs_added",
                "jump": "state_changed",
                "start": "job_loaded",
                "pause": "state_changed",
            }
            return self.queue_changed(event[action])

    def queue_changed(self, action):
        status = self.queue.status()
        self.events.publish(
            "notify_job_queue_changed",
            {
                "action": action,
                "queue_state": status["queue_state"],
                "updated_queue": status["queued_jobs"],
            },
        )
        return status

    def item(self, name):
        item = self.library.items(self.control).get(name)
        if item is None:
            raise Failure(404, "Unknown upload")
        return item

    @contextlib.contextmanager
    def exclusive(self):
        # A client can request the next file after receiving the last byte,
        # while the previous handler still has a temporary file to close.
        if not self.lock.acquire(timeout=0.25):
            raise Failure(409, "File operation already in progress")
        try:
            if self.cloud and self.cloud.busy():
                raise Failure(409, "Remote request in progress")
            yield
        finally:
            self.lock.release()

    extract_plate = staticmethod(select_plate)

    def source(self, name):
        return self.usb.library if self.usb and usb.reserved(name) else self.library

    def active_plate(self, plate):
        stats = self.snapshot()["status"].get("print_stats", {})
        selected = self.history.selection(stats.get("filename"))
        if (
            stats.get("state") not in ("printing", "paused")
            or not selected
            or (
                selected.get("plateindex", "1")
                if selected["filename"].lower().endswith(".3mf")
                else ""
            )
            != plate
        ):
            raise Failure(404, "No matching active plate")
        if "uid" in selected:
            if not self.cloud:
                raise Failure(404, "Remote preview unavailable")
            return self.cloud.plate_png(selected["uuid"])
        return self.source(selected["filename"]).plate_png(selected["uuid"], plate or "1")

    def library_plate(self, stem, plate):
        with self.exclusive():
            libraries = [self.library]
            if self.usb:
                libraries.append(self.usb.library)
            matches = [
                (lib, revision)
                for lib in libraries
                for revision in lib.plate_revisions(stem, plate)
            ]
            if len(matches) != 1:
                raise Failure(404, "No unique plate preview")
            library, revision = matches[0]
            return library.plate_png(revision, plate)

    def writable(self, name):
        if self.usb and usb.reserved(name):
            raise Failure(403, "USB is read only")

    def prepare_file(self, path, mode, assignment=None):
        metadata = inspect_job(path)
        if self.studio_profile:
            translated = path.with_suffix(".translated")
            if shutil.disk_usage(path.parent).free < path.stat().st_size + RESERVE:
                raise Failure(507, "Insufficient runtime storage")
            hotends = None
            if mode == "start-auto":
                colour = self.snapshot()["status"]["plus4_handover"]["colour"] or {}
                if colour.get("materials"):
                    hotends = {tool: row["hotend"] for tool, row in colour["materials"].items()}
                    if assignment:
                        hotends = {
                            f"T{i}": hotends[f"T{key}"] for i, key in assignment.tools.items()
                        }
            studio.translate(path, translated, mode, hotends=hotends)
            path = translated
        if assignment:
            path = assignment.translate(path, metadata[0])
        return path, metadata

    def prepare_plate(self, path, mode, archive=None, plate=None):
        path, metadata = self.prepare_file(path, mode)
        if self.job_mapping and mode == "start-auto":
            metadata[0]["box_tools"] = Assignment.file_tools(path)
        if archive is not None:
            metadata[0]["plateindex"] = plate
            preview, objects = plate_preview(archive, plate), plate_objects(archive, plate)
            if objects:
                metadata[0]["print_objects"] = objects
            if preview and preview not in metadata[1]:
                metadata[1].insert(0, preview)
                del metadata[1][4:]
        return path, metadata

    def prepare_upload(self, library, name, path, plate="1"):
        mode = self.mode()
        profile = self.profile(mode)
        prepared = []
        if name.lower().endswith(".3mf"):
            with zipfile.ZipFile(path) as archive:
                entries = {}
                for entry in archive.infolist():
                    match = re.fullmatch(r"Metadata/plate_([1-9][0-9]{0,3})\.gcode", entry.filename)
                    if match:
                        require(match[1] not in entries and len(entries) < 36)
                        entries[match[1]] = entry
                require(plate in entries and sum(e.file_size for e in entries.values()) <= MAX_JOB)
                for index in [plate, *(p for p in entries if p != plate)]:
                    source = path.parent / f"plate_{index}.gcode"
                    extract_gcode(archive, entries[index], source)
                    try:
                        result = self.prepare_plate(source, mode, archive, index)
                        if index != plate:
                            # Omit siblings with an incomplete or repeated print lifecycle.
                            with result[0].open("rb") as stream:
                                for _ in printctl.job_lines(stream, result[0].stat().st_size):
                                    pass
                    except ValueError:
                        if index == plate:
                            raise
                        continue
                    prepared.append(result)
        else:
            prepared.append(self.prepare_plate(path, mode))
        if (
            self.usb
            and library is self.usb.library
            and (library.stored_size() + sum(p.stat().st_size for p, _ in prepared) > usb.MAX_CACHE)
        ):
            raise Failure(507, "Media cache full")
        if mode != self.mode() or profile != self.profile(mode):
            raise Failure(409, "Print profile changed during preparation")
        primary, metadata = prepared[0]
        return library.publish(name, primary, profile, metadata, prepared[1:])

    def store(self, stream, length, boundary, *, local=False):
        with self.exclusive(), tempfile.TemporaryDirectory(dir=self.inbox.name) as tmp:
            name, path, start, plate = receive(stream, length, boundary, Path(tmp), local=local)
            self.writable(name)
            old, identity = self.prepare_upload(self.library, name, path, plate)
            path.unlink()
            change = {
                "item": dict(self.item(name), root="gcodes"),
                "action": "modify_file" if old else "create_file",
            }
            self.events.publish("notify_filelist_changed", change)
            if start:
                self.start(name, identity)
            return dict(change, print_started=start, print_queued=False)

    def stop_flow(self, report):
        # An automatic exchange may hold the job-library lock through the
        # initial feed. Deliver the abort on Klippy's separate control path.
        service = report["status"]["plus4_handover"]
        colour = service.get("colour")
        feed = service.get("feed")
        if colour and colour.get("phase") not in (None, "idle", "ended", "fault", "printing"):
            endpoint = "plus4/colour"
            args = {"action": "abort-change"}
        elif feed and feed.get("phase") in ("to_path", "to_inlet"):
            endpoint = "plus4/feed"
            args = {"action": "abort-feed", "slot": service["slot"]}
        else:
            raise Failure(409, "No active Box flow")
        printctl.request(
            self.work,
            endpoint,
            instance=service["instance"],
            sample=report["eventtime"],
            timeout=3,
            **args,
        )

    def server_info(self):
        try:
            state = self.snapshot()["status"]["webhooks"]["state"]
        except bridge_rpc.KlippyUnavailable:
            state = "disconnected"
        return {
            "moonraker_version": VERSION,
            "components": [
                "klippy_apis",
                "octoprint_compat",
                "extensions",
                "file_manager",
                "history",
                "job_queue",
                "database",
                "machine",
                "proc_stats",
                "announcements",
                "data_store",
                "sensor",
            ]
            + (["notifier"] if self.notifier else [])
            + (["authorization"] if self.accounts else [])
            + (["power"] if self.power_caselight else [])
            + (["update_manager"] if self.updates.names else [])
            + (["wled"] if self.lights.strips else [])
            + (["webcam"] if self.camera else [])
            + (["timelapse"] if self.recorder else []),
            "failed_components": [],
            "registered_directories": ["gcodes"]
            + (["config"] if self.config_items() else [])
            + (["timelapse", "timelapse_frames"] if self.recorder else []),
            "warnings": ["Independent Plus4 bridge with a limited command set"]
            + (
                ["Native print history storage unavailable. Check service state."]
                if self.history.storage == "fault"
                else []
            )
            + (
                ["USB scan incomplete. Check job formats, limits and storage."]
                if self.usb and self.usb.skipped
                else []
            )
            + (
                ["USB mount unavailable. Check the device and read-only mount configuration."]
                if self.usb and self.usb.volume and self.usb.volume.state == "fault"
                else []
            ),
            "websocket_count": self.events.count(),
            "klippy_connected": state != "disconnected",
            "klippy_state": state,
        }

    def service_info(self, dashboard=False):
        report = self.host.system_info()
        info = report["system_info"]
        # These are aliases for the supervised Klippy and this bridge.
        # There is no systemd start or stop permission for either alias.
        services = self.user_services.copy()
        if self.dashboard_restarts and dashboard:
            for name in ("klipper", "moonraker"):
                services.add(name)
                info["service_state"][name] = {"active_state": "active", "sub_state": "running"}
        info["available_services"] = sorted(services)
        for service in self.user_services:
            try:
                output = systemctl(
                    "--user", "show", "--property=ActiveState,SubState", service + ".service"
                )
                values = dict(line.split("=", 1) for line in output.splitlines())
                info["service_state"][service] = {
                    "active_state": values["ActiveState"],
                    "sub_state": values["SubState"],
                }
            except (KeyError, ValueError, OSError, subprocess.SubprocessError):
                info["service_state"][service] = {"active_state": "unknown", "sub_state": "unknown"}
        return report

    def hold(self, profile, sample, *, panel=None):
        ticket = secrets.token_hex(16)
        held = printctl.request(
            self.work,
            "plus4/panel_hold" if panel else "plus4/hold_power",
            instance=self.instance,
            profile=profile,
            sample=sample,
            ticket=ticket,
            timeout=3,
            **({"panel": panel} if panel else {}),
        )
        if held != {"held": ticket}:
            raise Failure(503, "Check host power reservation")
        self.power_pending = True
        return ticket

    def release(self, ticket):
        released = printctl.request(
            self.work, "plus4/reject_power", instance=self.instance, ticket=ticket, timeout=3
        )
        if released != {"released": True}:
            raise Failure(503, "Maintenance lock still held")
        self.power_pending = False

    @contextlib.contextmanager
    def install(self, unit, profile, sample, expected, *, panel=None):
        if self.host_store:
            ticket = self.hold(profile, sample, panel=panel)
            try:
                if self.closing.is_set():
                    raise Failure(409, "Bridge stopping")
                with self.host_store.install(unit, expected):
                    yield
            except (OSError, RuntimeError, ValueError) as exc:
                raise Failure(503, "Check the independent host store") from exc
            finally:
                # This synchronous installer cannot outlive the call.
                self.release(ticket)
            return
        try:
            listing = systemctl(
                "--user", "show", "--property=LoadState,Type,ActiveState,RemainAfterExit", unit
            )
            properties = dict(line.split("=", 1) for line in listing.splitlines())
        except (OSError, subprocess.SubprocessError, ValueError):
            raise Failure(503, "Installer unavailable") from None
        if properties != {
            "LoadState": "loaded",
            "Type": "oneshot",
            "ActiveState": "inactive",
            "RemainAfterExit": "no",
        }:
            raise Failure(503, "Expected an idle one-shot installer")
        ticket = self.hold(profile, sample, panel=panel)
        try:
            if self.closing.is_set() or self.updates.inventory() != expected:
                raise Failure(409, "Update interrupted or inventory changed")
        except Exception:
            self.release(ticket)
            raise
        try:
            systemctl("--user", "start", unit, timeout=180)
        except (FileNotFoundError, PermissionError):
            self.release(ticket)
            raise Failure(503, "Installer launch rejected") from None
        except (OSError, subprocess.SubprocessError):
            raise Failure(503, "Check local installation before releasing the printer") from None
        try:
            yield
        finally:
            self.release(ticket)

    def power_request(self, path, profile, sample):
        if not power_available(path == "/machine/reboot"):
            raise Failure(403, "Host power action requires existing non-interactive authorisation")
        ticket = self.hold(profile, sample)
        try:
            systemctl("--no-block", "reboot" if path == "/machine/reboot" else "poweroff")
        except (FileNotFoundError, PermissionError):
            self.release(ticket)
            raise Failure(503, "Host power request rejected") from None
        except (OSError, subprocess.SubprocessError):
            raise Failure(503, "Unknown host power state. Check supervisor locally") from None
        return "ok"

    def maintenance_state(self):
        if self.restarting or self.power_pending or self.closing.is_set():
            raise Failure(409, "Restart already requested")
        report = self.snapshot()
        if report["status"]["print_stats"]["state"] not in ("standby", "complete", "cancelled"):
            raise Failure(409, "Print job active")
        info = printctl.request(self.work, "plus4/ownership", action="inspect", timeout=3)
        if info.get("idle") is not True or info.get("sealed") is not False:
            raise Failure(409, "Expected a cold idle print service")
        return report, info

    def request_restart(self, reason, profile, stamp, *, panel=None):
        if reason:
            result = printctl.request(
                self.work,
                "plus4/panel_restart" if panel else "plus4/restart",
                instance=self.instance,
                reason=reason,
                sample=stamp,
                profile=profile,
                timeout=5,
                **({"panel": panel} if panel else {}),
            )
            if result != {"accepted": reason}:
                raise Failure(503, "Verify printer state before retrying")
        self.restarting = (self.instance, profile, reason)
        # Allow the caller time to receive acceptance before reopening the bridge.
        timer = threading.Timer(0.5, self.shutdown)
        timer.daemon = True
        timer.start()

    def maintenance(self, path, params, caller):
        # Normalize the two built-in service aliases before checking access.
        # Never pass a core restart through to systemctl.
        if path == "/machine/services/restart" and params in (
            {"service": "klipper"},
            {"service": "moonraker"},
        ):
            path = "/printer/restart" if params["service"] == "klipper" else "/server/restart"
            params = {}
        dashboard_restart = (
            self.dashboard_restarts
            and caller
            and caller.dashboard_login
            and path in bridge_rpc.RESTART_PATHS
        )
        if not (self.control and caller and (caller.admin or dashboard_restart)):
            raise Failure(403, "Operator API key required")
        service = None
        update = path.startswith("/machine/update/")
        if update:
            if not self.updates.names:
                raise Failure(403, "Local updates disabled")
            if self.updates.lock.locked():
                raise Failure(409, "Update already running")
        elif path.startswith("/machine/services/"):
            require(set(params) == {"service"} and isinstance(params["service"], str))
            service = params["service"]
            if service not in self.user_services:
                raise Failure(403, "Service unavailable")
        else:
            require(not params)
        power = path in ("/machine/reboot", "/machine/shutdown")
        enabled = self.host_power if power else self.client_restarts or dashboard_restart
        if not update and not service and not enabled:
            raise Failure(403, "Maintenance operation disabled")
        with self.exclusive():
            report, info = self.maintenance_state()
            if update:
                return self.updates.apply(
                    path.rsplit("/", 1)[1],
                    params,
                    lambda unit, expected: self.install(
                        unit, info["profile"], report["eventtime"], expected
                    ),
                )
            if service:
                try:
                    systemctl("--user", path.rsplit("/", 1)[1], service + ".service")
                except (OSError, subprocess.SubprocessError):
                    raise Failure(503, "Check user service state") from None
                return "ok"
            if power:
                return self.power_request(path, info["profile"], report["eventtime"])
            reason = None if path == "/server/restart" else path.rsplit("/", 1)[1]
            self.request_restart(reason, info["profile"], report["eventtime"])
            return "ok"

    def invoke(self, method, path, params, *, studio=False, caller=None, job_broker=None):
        """Shared allowlist for authenticated HTTP and JSON-RPC requests."""
        received = time.monotonic()
        if method == "GET" and path == "/machine/update/status":
            return self.updates.status(params)
        if method == "POST" and path in bridge_rpc.MAINTENANCE_PATHS:
            return self.maintenance(path, params, caller)
        if (
            (self.restarting or self.power_pending)
            and method != "GET"
            and path != "/printer/emergency_stop"
        ):
            raise Failure(409, "Maintenance in progress")
        if path.startswith("/machine/usb/"):
            if not (self.usb and self.control and caller and caller.admin):
                raise Failure(403, "Managed USB requires the operator API key")
            with self.exclusive() if method != "GET" else contextlib.nullcontext():
                return self.usb.request(method, path, params)
        if path.startswith(("/machine/device_power/", "/machine/wled/")):
            return self.lights.request(method, path, params)
        if path.startswith("/access/") and path != "/access/oneshot_token":
            if not self.accounts or not self.control:
                raise Failure(403, "Local accounts disabled")
            return self.accounts.request(
                method,
                path,
                params,
                admin=bool(caller and caller.admin),
                token=caller.token if caller else None,
            )
        if method == "POST" and path in ("/printer/breakheater", "/printer/breakmacro"):
            if not self.control:
                raise Failure(403, "Read-only bridge")
            require(not params)
            report = self.snapshot()
            reply = printctl.request(
                self.work,
                "plus4/interrupt",
                instance=self.instance,
                action=path.rsplit("/", 1)[1],
                sample=report["eventtime"],
                timeout=3,
            )
            if reply.get("accepted") is not True:
                raise Failure(503, "Verify interrupted operation")
            return "ok"
        if method == "POST" and path == "/printer/emergency_stop":
            if not self.control:
                raise Failure(403, "Read-only bridge")
            require(not params)
            if self.cloud:
                self.cloud.cancelled.set()
            reply = printctl.request(
                self.work, "plus4/emergency_stop", instance=self.instance, timeout=3
            )
            if reply.get("shutdown") is not True:
                raise Failure(503, "Verify printer shutdown")
            return "ok"
        if method == "GET" and path.startswith("/machine/peripherals/"):
            group = path[len("/machine/peripherals/") :]
            require(not params and group in peripherals.GROUPS)
            if group not in self.peripheral_groups:
                raise Failure(403, "Peripheral reporting disabled")
            if not self.peripheral_scan.acquire(blocking=False):
                raise Failure(409, "Peripheral query in progress")
            try:
                return peripherals.inventory(group)
            finally:
                self.peripheral_scan.release()
        if method == "GET" and path == "/server/info":
            return self.server_info()
        if method == "GET" and path == "/server/notifiers/list":
            require(not params)
            return {"notifiers": [self.notifier.public()] if self.notifier else []}
        if method in ("POST", "DELETE") and path == "/server/announcements/feed":
            if not self.control:
                raise Failure(403, "Read-only bridge")
            return self.announcements.change(method, params)
        if method == "GET" and path == "/server/announcements/feeds":
            require(not params)
            return {"feeds": self.announcements.feeds()}
        if method == "GET" and path == "/server/announcements/list":
            include = params.get("include_dismissed", "true")
            require(not set(params) - {"include_dismissed"} and include in ("true", "false"))
            with self.announcements.lock:
                return {
                    "entries": self.announcements.entries(include == "true"),
                    "feeds": self.announcements.feeds(),
                }
        if method == "POST" and path in (
            "/server/announcements/update",
            "/server/announcements/dismiss",
        ):
            if not self.control:
                raise Failure(403, "Read-only bridge")
            if path.endswith("/dismiss"):
                return self.announcements.dismiss(params)
            available = self.announcements.feeds()
            selected = params.get("subscriptions", available)
            if isinstance(selected, str):
                selected = selected.split(",")
            require(
                not set(params) - {"subscriptions"}
                and isinstance(selected, list)
                and selected
                and all(name in available for name in selected)
                and len(selected) == len(set(selected))
            )
            changed = "plus4" in selected and self.announcements.observe(
                self.snapshot(history=True)
            )
            remote = [name for name in selected if name != "plus4"]
            if remote:
                changed = self.announcements.change("refresh", remote) or changed
            return {"entries": self.announcements.entries(), "modified": changed}
        if method == "POST" and path == "/server/extensions/request":
            if not self.control or not self.agent_requests:
                raise Failure(403, "Agent requests disabled")
            return self.events.request_agent(params, self.agent_requests, caller)
        if method == "GET" and path == "/server/extensions/list":
            require(not params)
            return self.events.list_agents()
        if method == "GET" and path == "/server/mqtt/model_config":
            require(not params)
            return self.model_config or {"error": "model_config directory not found"}
        if method in ("GET", "POST") and path == "/server/mqtt/mqtt_status":
            require(not params)
            return {"mqtt_status": "online" if self.broker and self.broker.online else "offline"}
        if (
            method == "POST"
            and path.startswith("/server/mqtt/")
            and "server.mqtt." + path[len("/server/mqtt/") :] in bridge_rpc.MQTT_CONTROL
        ):
            if not self.control or not self.broker or not self.broker.local_control:
                raise Failure(403, "Local broker controls disabled")
            return self.broker.request(path.rsplit("/", 1)[1], params)
        if (
            method == "POST"
            and self.control
            and self.cloud
            and (
                (path == "/printer/print/cancel" and not params)
                or (
                    path == "/printer/gcode/script"
                    and set(params) == {"script"}
                    and isinstance(params["script"], str)
                    and params["script"].strip().upper() == "CANCEL_PRINT"
                )
            )
            and self.cloud.cancel()
        ):
            return "ok"
        report = self.snapshot(
            history=path.startswith("/server/history/")
            or (
                path == "/printer/gcode/script"
                and isinstance(params.get("script"), str)
                and params["script"].strip().upper() == "SDCARD_RESET_FILE"
            )
        )
        if (
            method == "POST"
            and path == "/printer/gcode/script"
            and set(params) == {"script"}
            and isinstance(params["script"], str)
        ):
            command = params["script"].strip().upper()
            if command in self.console.queries:
                self.console.query(command, report["status"], self.control, self.endstops)
                return "ok"
        if path == "/server/database/list" and method == "GET":
            require(not params)
            return self.preferences.listing()
        if path in (
            "/server/database/backup",
            "/server/database/restore",
            "/server/database/compact",
        ):
            if not self.control:
                raise Failure(403, "Read-only bridge")
            with self.exclusive():
                live = self.snapshot()["status"]
                if (
                    live["webhooks"]["state"] != "ready"
                    or live.get("print_stats", {}).get("state")
                    not in ("standby", "complete", "cancelled")
                    or live.get("virtual_sdcard", {}).get("is_active")
                ):
                    raise Failure(409, "Database maintenance needs an idle printer")
                return self.preferences.maintain(method, path.rsplit("/", 1)[1], params)
        if path.startswith("/server/database/config/"):
            action = path[len("/server/database/config/") :]
            if not self.control and action not in ("select", "select_all"):
                raise Failure(403, "Read-only bridge")
            return self.preferences.config(method, action, params)
        if path == "/server/database/item":
            if method != "GET" and not self.control:
                raise Failure(403, "Read-only bridge")
            return self.preferences.item(method, params)
        if path.startswith(LAPSE) and self.recorder:
            if method == "GET" and path in (LAPSE + "settings", LAPSE + "lastframeinfo"):
                require(not params)
                return (
                    self.recorder.settings if path.endswith("/settings") else self.recorder.info()
                )
            if method == "POST" and self.control:
                if path == LAPSE + "settings":
                    return self.recorder.configure(params)
                if path in (LAPSE + "render", LAPSE + "saveframes"):
                    require(not params)
                    return self.recorder.export(path[len(LAPSE) :])
        if method == "POST" and path == "/server/webcams/test":
            if not self.camera:
                raise Failure(404, "Camera disabled")
            return self.camera.test_view(self.views.item("GET", params))
        if path == "/server/webcams/item" and self.camera:
            if method != "GET" and not self.control:
                raise Failure(403, "Read-only bridge")
            return {"webcam": self.views.item(method, params)}
        if method == "GET":
            if path == "/machine/system_info":
                require(not params)
                return self.service_info(caller and caller.dashboard_login)
            if path == "/machine/proc_stats":
                require(not params)
                return self.host.stats(self.events.count())
            if path == "/server/gcode_store":
                return self.console.history(params)
            if path == "/printer/query_endstops/status":
                require(not params)
                return self.endstops(report["status"])
            if path == "/printer/gcode/help":
                require(not params)
                commands = self.console.help(self.control)
                if self.control and self.more:
                    commands.update(
                        BEEP_ON="Enable the job sound preference",
                        BEEP_OFF="Mute the job sound preference",
                    )
                if self.control and self.dashboard_levelling:
                    commands.update(
                        BED_MESH_CALIBRATE="Calibrate cold bed after tramming if needed",
                        BED_MESH_CLEAR="Clear the active cold bed mesh",
                        BED_MESH_PROFILE="Save, load or remove a session mesh",
                        Z_TILT_ADJUST="Clear mesh, tram cold bed and home Z",
                    )
                colour = report["status"]["plus4_handover"].get("colour") or {}
                if self.control and self.manual_controls and colour.get("standalone") is True:
                    commands["LOAD_FILAMENT_CONTROL"] = (
                        "Feed, heat, purge and wipe a commissioned lane"
                    )
                    commands["UNLOAD_FILAMENT_CONTROL"] = "Heat, cut and withdraw the guarded lane"
                    if colour.get("eject_slots"):
                        commands["EJECT_FILAMENT_CONTROL"] = (
                            "Unload if guarded and eject a commissioned spool"
                        )
                if self.control and type(box_view.reload_setting(report["status"])) is bool:
                    commands[box_view.RELOAD] = "Allow commissioned spare lanes for this profile"
                if (
                    self.control
                    and self.manual_controls
                    and report["status"]["plus4_handover"].get("reader_settings")
                ):
                    for name, setting in box_view.READERS.items():
                        commands[name] = "Allow stationary tag reads at " + setting
                if self.readers_available(report["status"]):
                    commands["READ_RFID"] = (
                        "Read one stationary spool on an unambiguous commissioned reader"
                    )
                if self.control and self.box_view.presets:
                    commands[box_view.COMMAND] = (
                        "Label a stationary Box or external spool for display"
                    )
                return commands
            if path == "/access/oneshot_token":
                require(not params)
                return self.tickets.issue(caller.token if caller else None)
            if path == "/server/webcams/list":
                require(not params)
                return {"webcams": self.views.listing() if self.camera else []}
            if path == "/printer/list_endpoints":
                require(not params)
                # Only the Klippy interfaces projected by this bridge. Query
                # scripts remain available even in read-only mode.
                endpoints = [
                    "list_endpoints",
                    "info",
                    "gcode/help",
                    "query_endstops/status",
                    "gcode/script",
                    "objects/list",
                    "objects/query",
                    "objects/subscribe",
                ]
                if self.control:
                    endpoints.extend(("emergency_stop", "multi_color_controller/flow_stop"))
                    if self.box_view.presets:
                        endpoints.append(box_view.ENDPOINT)
                return {"endpoints": endpoints}
            if path == "/printer/info":
                state = report["status"]["webhooks"]
                return {
                    "state": state["state"],
                    "state_message": state.get("state_message", ""),
                    "hostname": "plus4-independent",
                    "software_version": VERSION,
                }
            if path == "/server/cloud/job" and self.cloud:
                require(not params)
                return self.cloud.status()
            if path in (
                "/server/sensors/list",
                "/server/sensors/info",
                "/server/sensors/measurements",
            ):
                return self.temperatures.sensors(path.rsplit("/", 1)[1], params)
            if path == "/server/temperature_store":
                return self.temperatures.read(params)
            if path == "/server/config":
                return {
                    "config": {
                        "server": {"host": self.server_address[0], "port": self.server_port},
                        "job_queue": {"automatic_transition": False},
                        "data_store": {
                            "temperature_store_size": Temperatures.limit,
                            "gcode_store_size": self.console.limit,
                        },
                    }
                }
            if path in ("/printer/objects/list", "/printer/objects/query"):
                projected = {}
                picker = caller.picker if caller else None
                mapping = picker and (path.endswith("/list") or "save_variables" in params)
                if mapping or path.endswith("/list") or params.keys() & set(box_view.OBJECTS):
                    projected = self.box_view.observe(
                        report, studio=studio or self.studio_box_status
                    )
                if mapping:
                    projected["save_variables"] = (
                        {} if path.endswith("/list") else picker.variables(report)
                    )
                if self.more and (path.endswith("/list") or "output_pin sound" in params):
                    # xindi reads this flag separately from general.sound.
                    # It describes the preference, never the beeper waveform.
                    projected = dict(projected)
                    projected["output_pin sound"] = {"value": float(self.more.snapshot()["sound"])}
                fields = params.get("print_stats")
                if fields == "" or (
                    fields and {"filename", "plateindex"}.intersection(fields.split(","))
                ):
                    stats = report["status"].get("print_stats", {})
                    if stats.get("filename"):
                        selected = self.history.selection(stats["filename"])
                        if selected:
                            projected["print_stats"] = dict(
                                stats,
                                filename=selected["filename"],
                                plateindex=selected.get("plateindex", "1"),
                            )
                return query(report, params if path.endswith("/query") else None, projected)
            if path in ("/server/history/list", "/server/history/job", "/server/history/totals"):
                self.history.observe(report, force=True)
                if path.endswith("/totals"):
                    require(not params)
                    return self.history.totals()
                return self.history.jobs(params, single=path.endswith("/job"))
            if path in ("/server/files/metadata", "/server/files/thumbnails"):
                index = params.get("plateindex")
                require(
                    "filename" in params
                    and set(params) <= {"filename", "plateindex"}
                    and (
                        "plateindex" not in params
                        or (
                            type(index) in (str, int)
                            and re.fullmatch("[1-9][0-9]{0,3}", str(index))
                        )
                    )
                )
                return self.source(params["filename"]).metadata(
                    params["filename"],
                    thumbnails=path.endswith("/thumbnails"),
                    plate=str(index) if index is not None else None,
                )
            if path == QUEUE + "status":
                require(not params)
                return self.queue.status()
            if path == "/server/files/roots":
                require(not params)
                roots = [self.library.root_info(self.control)]
                if self.config_items():
                    roots.append(dashboard.ROOT)
                if self.recorder:
                    roots.extend(
                        self.recorder.root_info(name, self.control)
                        for name in ("timelapse", "timelapse_frames")
                    )
                return roots
            if path == "/api/qidiclient/config/offical_filament_list" and self.catalog:
                require(not params)
                return self.catalog.public
            if path in ("/api/qidiclient/files/list", "/api/qidiclient/files/stats"):
                require(not params)
                return self.library.client_files(
                    self.usb.library if self.usb else None, stats=path.endswith("/stats")
                )
            if path == "/server/files/list":
                if params == {"root": "config"}:
                    return self.config_items()
                if self.recorder and params in (
                    {"root": "timelapse"},
                    {"root": "timelapse_frames"},
                ):
                    return self.recorder.files(params["root"], self.control)
                require(params in ({}, {"root": "gcodes"}))
                items = self.library.items(self.control)
                if self.usb:
                    items.update(self.usb.library.items(False))
                return list(items.values())
            if path == "/server/files/directory":
                require(
                    params.keys() <= {"path", "extended", "root"}
                    and params.get("extended", "false") in ("true", "false")
                )
                directory = params.get("path", params.get("root", "gcodes"))
                require(
                    isinstance(directory, str)
                    and ("root" not in params or directory.partition("/")[0] == params["root"])
                )
                if directory.rstrip("/") == "config" and self.config_items():
                    return dashboard.config_directory(self.library.root, self.config_items())
                if self.recorder and directory.partition("/")[0] in (
                    "timelapse",
                    "timelapse_frames",
                ):
                    return self.recorder.directory(directory, self.control)
                if directory.startswith("gcodes//"):
                    directory = "gcodes/" + directory[8:]
                extended = params.get("extended") == "true"
                if self.usb and usb.reserved(directory[7:]) and directory.startswith("gcodes/"):
                    return self.usb.directory(directory, extended)
                result = self.library.directory(directory, self.control, extended)
                if self.usb and self.usb.online and directory.rstrip("/") == "gcodes":
                    result["dirs"].append(
                        {"dirname": "USB", "permissions": "r", "size": 0, "modified": 0}
                    )
                return result
            raise Failure(404, "Unknown endpoint")
        if not self.control:
            raise Failure(403, "Read-only bridge")
        if method == "POST" and path == "/server/files/zip":
            return self.export_zip(params)
        if method == "DELETE" and path.startswith(CONFIG_FILES):
            require(not params)
            name = path[len(CONFIG_FILES) :]
            with self.exclusive():
                if name not in self.exports:
                    raise Failure(404, "Unknown archive")
                self.exports[name][1].unlink()
                del self.exports[name]
                deleted = {
                    "action": "delete_file",
                    "item": {
                        "root": "config",
                        "path": name,
                        "size": 0,
                        "modified": 0,
                        "permissions": "",
                    },
                }
                self.events.publish("notify_filelist_changed", deleted)
                return deleted
        if method == "POST" and path == "/server/files/metascan":
            require(set(params) == {"filename"} and isinstance(params["filename"], str))
            name = params["filename"]
            validate_parts(name.split("/"))
            with self.exclusive():
                self.writable(name)
                return self.library.rescan(name)
        if path in ("/server/files/directory", "/server/files/move", "/server/files/copy"):
            with self.exclusive():
                if path.endswith("/directory"):
                    require(
                        set(params) == {"path"}
                        or (
                            method == "DELETE"
                            and set(params) == {"path", "force"}
                            and params["force"] in ("false", "False", False)
                        )
                    )
                    if self.usb:
                        self.writable(relative(params["path"]))
                    change = self.library.folder(params["path"], method == "POST")
                else:
                    require(method == "POST" and set(params) == {"source", "dest"})
                    if self.usb:
                        source = relative(params["source"])
                        dest = relative(params["dest"], True)
                        self.writable(dest)
                        if usb.reserved(source):
                            if path.endswith("/move"):
                                raise Failure(403, "USB is read only")
                            change = self.usb.copy(source, dest)
                            self.events.publish("notify_filelist_changed", change)
                            return change
                        if not dest and source.rsplit("/", 1)[-1] == "USB":
                            raise Failure(403, "USB is read only")
                    stats = self.snapshot()["status"]["print_stats"]
                    active = (
                        self.history.label(stats.get("filename", ""))
                        if stats["state"] in ("printing", "paused")
                        else None
                    )
                    change = self.library.transfer(
                        params["source"], params["dest"], path.endswith("/move"), active
                    )
                self.events.publish("notify_filelist_changed", change)
                return change
        if method == "DELETE":
            if path == BATCH_DELETE:
                require(set(params) == {"path"})
                paths = params["path"]
                batch = isinstance(paths, list)
                names = [relative(p) for p in (paths if batch else [paths])]
                with self.exclusive():
                    for name in names:
                        self.writable(name)
                    stats = self.snapshot()["status"]["print_stats"]
                    if (
                        stats["state"] in ("printing", "paused")
                        and self.history.label(stats.get("filename", "")) in names
                    ):
                        raise Failure(409, "Job in progress")
                    changes = self.library.delete_many(names)
                    for change in changes:
                        self.events.publish("notify_filelist_changed", change)
                return {"status": "batch_completed", "details": changes} if batch else changes[0]
            if path == "/server/history/job":
                self.history.observe(report, force=True)
                return self.history.delete(params)
            if path == QUEUE + "job":
                require(params == {"all": "true"} or set(params) == {"job_ids"})
                tickets = None if "all" in params else params["job_ids"].split(",")
                require(tickets is None or (len(tickets) <= 256 and all(tickets)))
                with self.exclusive():
                    self.queue.remove(tickets)
                    return self.queue_changed("jobs_removed")
            if self.recorder and path.startswith(MEDIA[0]):
                require(not params)
                name = path[len(MEDIA[0]) :]
                self.recorder.path("timelapse", name).unlink()
                deleted = {
                    "action": "delete_file",
                    "item": {
                        "root": "timelapse",
                        "path": name,
                        "size": 0,
                        "modified": 0,
                        "permissions": "",
                    },
                }
                self.events.publish("notify_filelist_changed", deleted)
                return deleted
            if not path.startswith(FILES):
                raise Failure(404, "Unknown endpoint")
            require(not params)
            with self.exclusive():
                name = unquote(path[len(FILES) :], errors="strict")
                self.writable(name)
                deleted = self.library.delete(name)
                self.events.publish("notify_filelist_changed", deleted)
                return deleted
        require(method == "POST")
        if path == "/server/history/update/one_job_id":
            self.history.observe(report, force=True)
            return self.history.update(params)
        if path == "/server/history/reset_totals":
            require(not params)
            self.history.observe(report, force=True)
            return self.history.totals(reset=True)
        if path.startswith(QUEUE):
            return self.queue_request(path[len(QUEUE) :], params)
        if path == "/printer/" + box_view.ENDPOINT:
            self.box_view.observe(report, params)
        elif path == "/printer/multi_color_controller/flow_stop":
            require(not params)
            self.stop_flow(report)
        elif path == "/printer/print/start":
            if (
                caller
                and caller.fluidd
                and isinstance(params.get("filename"), str)
                and params["filename"].endswith("]")
            ):
                require(set(params) == {"filename"})
                with self.exclusive():
                    status = self.snapshot()["status"]
                    if status["print_stats"]["state"] not in ("standby", "complete", "cancelled"):
                        raise Failure(409, "Printer is busy")
                    selected = self.history.reprint(params["filename"])
                    assignment = None
                    if "consumable" in selected:
                        require(self.job_mapping)
                        assignment = Assignment(status["plus4_handover"], selected["consumable"])
                    self.start(
                        selected["filename"],
                        selected["uuid"],
                        plate=selected.get("plateindex"),
                        assignment=assignment,
                    )
                return "ok"
            if caller and caller.picker:
                return caller.picker.start(params)
            if self.cloud and params.get("fileurl"):
                with self.exclusive():
                    self.cloud.submit(report, params, received, job_broker)
                return "ok"
            # Accept the stock handler's default options for a local job.
            # Job extraction happens once, before publication to the library.
            extract = params.get("need_extract", True)
            plate = params.get("plateindex", "1")
            require(
                set(params)
                <= {"filename", "fileurl", "uid", "plateindex", "need_extract", "consumable"}
                and ("consumable" not in params or self.job_mapping)
                and isinstance(params.get("filename"), str)
                and params.get("fileurl", "") == ""
                and params.get("uid", "native") == "native"
                and (type(extract) is bool or extract in ("true", "false"))
                and type(plate) in (str, int)
                and re.fullmatch(r"[1-9][0-9]{0,3}", str(plate))
            )
            with self.exclusive():
                self.start(
                    params["filename"],
                    plate=str(plate) if "plateindex" in params else None,
                    assignment=Assignment(report["status"]["plus4_handover"], params["consumable"])
                    if "consumable" in params
                    else None,
                )
        else:
            if path == "/printer/gcode/script":
                require(set(params) == {"script"} and isinstance(params["script"], str))
                command = params["script"].strip().upper()
                if caller and caller.picker and command.startswith("SAVE_VARIABLE"):
                    caller.picker.select(report, params["script"])
                    return "ok"
                if self.more and command in ("BEEP_ON", "BEEP_OFF"):
                    require(params["script"].isascii() and params["script"].upper() == command)
                    self.preferences.config(
                        "POST",
                        "update",
                        {"section": "general", "key": "sound", "value": int(command == "BEEP_ON")},
                    )
                    self.console.record(command)
                    return "ok"
                if command.startswith("BED_MESH_PROFILE "):
                    command = "BED_MESH_PROFILE"
                if command in bridge_rpc.LEVELLING:
                    return self.level(command, report, params["script"])
                if params["script"].upper().startswith(tuple(box_view.READERS)):
                    if not self.manual_controls:
                        raise Failure(403, "Manual Box service is disabled")
                    match = re.fullmatch(
                        r'(SET_ENABLE_RFID_READ|SET_ENABLE_INIT_READ_RFID)[ \t]+ENABLE=("?)([01])\2',
                        params["script"],
                        re.ASCII | re.IGNORECASE,
                    )
                    require(match)
                    name = match[1].upper()
                    setting = box_view.READERS[name]
                    if (
                        type(
                            (report["status"]["plus4_handover"].get("reader_settings") or {}).get(
                                setting
                            )
                        )
                        is not bool
                    ):
                        raise Failure(409, "Automatic tag reads not commissioned")
                    with self.exclusive():
                        result = printctl.request(
                            self.work,
                            "plus4/reader-setting",
                            instance=self.instance,
                            setting=setting,
                            enable=match[3],
                            sample=report["eventtime"],
                            timeout=3,
                        )
                        require(result.get(setting) is (match[3] == "1"))
                    self.console.record(name + " ENABLE=" + match[3])
                    return "ok"
                if params["script"].upper().startswith("READ_RFID"):
                    match = re.fullmatch(
                        r"READ_RFID[ \t]+SLOT=([0-3])", params["script"], re.IGNORECASE | re.ASCII
                    )
                    require(match)
                    with self.exclusive():
                        self.scan_tag(report, int(match[1]))
                    self.console.record("READ_RFID SLOT=" + match[1])
                    return "ok"
                if params["script"].upper().startswith(tuple(BOX_SERVICE)):
                    if not self.manual_controls:
                        raise Failure(403, "Manual Box service is disabled")
                    match = re.fullmatch(
                        r"(LOAD_FILAMENT_CONTROL|UNLOAD_FILAMENT_CONTROL|EJECT_FILAMENT_CONTROL)[ \t]+SLOT=([0-3])",
                        params["script"].upper(),
                        re.ASCII,
                    )
                    require(match)
                    colour = report["status"]["plus4_handover"].get("colour") or {}
                    if colour.get("standalone") is not True:
                        raise Failure(409, "No commissioned manual Box route")
                    slot = "slot" + match[2]
                    if match[1] == "EJECT_FILAMENT_CONTROL" and slot not in colour.get(
                        "eject_slots", ()
                    ):
                        raise Failure(409, "No commissioned eject limit")
                    with self.exclusive():
                        accepted = printctl.request(
                            self.work,
                            "plus4/colour",
                            action=BOX_SERVICE[match[1]],
                            instance=self.instance,
                            slot=slot,
                            sample=report["eventtime"],
                            print_time=report["status"]["toolhead"]["print_time"],
                            timeout=3,
                        )
                        if (
                            accepted.get("phase") != "box_start"
                            or accepted.get("operation_slot") != slot
                        ):
                            raise Failure(409, "Box operation refused")
                    self.console.record(match[1] + " SLOT=" + match[2])
                    return "ok"
                if params["script"].upper().startswith(box_view.RELOAD):
                    match = re.fullmatch(
                        box_view.RELOAD + r'[ \t]+ENABLE=("?)([01])\1',
                        params["script"],
                        re.IGNORECASE | re.ASCII,
                    )
                    require(match)
                    if type(box_view.reload_setting(report["status"])) is not bool:
                        raise Failure(409, "No commissioned spare lanes")
                    enable = match[2]
                    with self.exclusive():
                        result = printctl.request(
                            self.work,
                            "plus4/colour",
                            action="auto-reload",
                            enable=enable,
                            instance=self.instance,
                            sample=report["eventtime"],
                            timeout=3,
                        )
                        if result.get("auto_reload") is not (enable == "1"):
                            raise Failure(409, "Automatic reload was not confirmed")
                    self.console.record(box_view.RELOAD + " ENABLE=" + enable)
                    return "ok"
                if params["script"].upper().startswith(box_view.COMMAND):
                    self.box_view.observe(report, params["script"])
                    self.console.record(box_view.COMMAND)
                    return "ok"
                if params["script"].strip().upper() == "SDCARD_RESET_FILE":
                    stats = report["status"]["print_stats"]
                    if stats["state"] not in ("cancelled", "complete") or not stats.get("filename"):
                        raise Failure(409, "No finished print to clear")
                    with self.exclusive():
                        self.history.observe(report, force=True)
                        result = printctl.request(
                            self.work,
                            "plus4/clear_finished",
                            instance=self.instance,
                            filename=stats["filename"],
                            sample=report["eventtime"],
                            timeout=3,
                        )
                        if result.get("cleared") is not True:
                            raise Failure(409, "Could not clear finished print")
                    self.console.record("SDCARD_RESET_FILE")
                    return "ok"
                action = ACTIONS.get(params["script"].strip().upper())
                if not action and self.manual_controls:
                    script = params["script"]
                    op = manual.decode(script)
                    stats = report["status"]["print_stats"]
                    result = printctl.request(
                        self.work,
                        "plus4/manual",
                        command=script,
                        instance=self.instance,
                        state=stats["state"],
                        filename=stats["filename"],
                        sample=report["eventtime"],
                        print_time=report["status"]["toolhead"]["print_time"],
                        timeout=180 if op.kind == "home" else 5,
                    )
                    if result.get("accepted") is not True:
                        raise Failure(409, "Manual gesture rejected")
                    self.console.record(script)
                    return "ok"
                require(action)
            elif path in ("/printer/print/pause", "/printer/print/resume", "/printer/print/cancel"):
                require(not params)
                action = path.rsplit("/", 1)[1]
            else:
                raise Failure(404, "Unknown endpoint")
            self.snapshot()
            printctl.operate(self.work, action)
            if path == "/printer/gcode/script":
                self.console.record(params["script"].strip().upper())
        return "ok"


def query(report, params, projected=None):
    status = report["status"]
    allowed = {
        k: status[k] for k in (*OBJECTS, "configfile") if k in status and k != "plus4_handover"
    }
    if "fan" in allowed:
        allowed["fan_generic cooling_fan"] = allowed["fan"]
    allowed.update(projected or {})
    sd = allowed.get("virtual_sdcard", {})
    allowed["virtual_sdcard"] = {k: v for k, v in sd.items() if k != "file_path"}
    allowed["display_status"] = status.get("display_status") or {"progress": sd.get("progress", 0)}
    if params is None:
        return {"objects": sorted(allowed)}
    require(params)
    result = {}
    for key, value in params.items():
        if key in allowed:
            data = allowed[key]
            result[key] = {k: data[k] for k in value.split(",") if k in data} if value else data
    return {"eventtime": report["eventtime"], "status": result}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = VERSION

    def log_message(self, *args):
        pass

    def reply(self, code, result):
        body = json.dumps(result, allow_nan=False).encode()
        self.close_connection = True
        self.send_response(code)
        if (
            code == 401
            and self.server.dashboard
            and urlsplit(self.path).path in ("/", "/index.html")
        ):
            self.send_header("WWW-Authenticate", 'Basic realm="Plus4"')
        if code == 201:
            location = (
                FILES + quote(result["item"]["path"])
                if "files" not in result
                else result["files"]["local"]["refs"]["resource"]
            )
            self.send_header("Location", location)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def plain_text(self, data, filename=None):
        self.send_response(200)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Type", "text/plain; charset=ascii")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def download(self, name, *, active=None, plate=None):
        library = self.server.source(name)
        with contextlib.ExitStack() as stack:
            if active is not None or ".thumbs" in name.split("/"):
                alias = LIBRARY_PLATE.fullmatch(name)
                if active is not None:
                    data = self.server.active_plate(active)
                elif alias:
                    data = self.server.library_plate(*alias.groups())
                else:
                    data = library.preview(name)
                source = io.BytesIO(data)
                mime, size = ("image/jpeg" if name.endswith(".jpg") else "image/png"), len(data)
            else:
                # Bound runtime staging to one file. Cancellation uses a
                # separate command path and never waits for a download.
                stack.enter_context(self.server.exclusive())
                path = stack.enter_context(library.select(name, None, plate=plate))
                source = stack.enter_context(path.open("rb"))
                mime, size = "application/octet-stream", path.stat().st_size
            self.send_response(200)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(size))
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                shutil.copyfileobj(source, self.wfile, CHUNK)
            except OSError:
                # Headers are committed. The peer can detect a short body.
                self.close_connection = True

    def ranged_file(self, path):
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            start, end = 0, size - 1
            segment = self.headers.get("Range")
            if segment:
                match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", segment)
                if not match or not any(match.groups()):
                    raise Failure(416, "Invalid media range")
                if match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(end, int(match[2]))
                else:
                    start = max(0, size - int(match[2]))
                if start > end:
                    raise Failure(416, "Invalid media range")
            left = end - start + 1
            stream.seek(start)
            self.send_response(206 if segment else 200)
            if segment:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header(
                "Content-Type",
                {".jpg": "image/jpeg", ".mp4": "video/mp4", ".zip": "application/zip"}[path.suffix],
            )
            self.send_header("Content-Length", str(left))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                while left and not self.server.closing.is_set():
                    data = stream.read(min(CHUNK, left))
                    if not data:
                        break
                    self.wfile.write(data)
                    left -= len(data)
            except OSError:
                return

    def dispatch(self):
        self.close_connection = True
        self.checking_headers = True
        server = self.server
        keys = self.headers.get_all("X-Api-Key", [])
        authorized = len(keys) == 1 and hmac.compare_digest(keys[0].encode(), server.key.encode())
        admin = authorized
        token = None
        url = urlsplit(self.path)
        require(not url.scheme and not url.netloc and not url.fragment)
        params = unique(parse_qsl(url.query, keep_blank_values=True, max_num_fields=64))
        path = url.path
        upgrade = self.command == "GET" and path == "/websocket"
        login = (
            self.headers.get_all("Authorization", []) if server.dashboard or server.accounts else []
        )
        if server.accounts and len(login) == 1 and login[0].startswith("Bearer "):
            if keys:
                raise Failure(401, "Conflicting credentials")
            token = login[0][7:]
            server.accounts.identify(token)
            authorized = True
            login = []
        if login:
            if keys or not server.dashboard or not server.dashboard.authenticate(login):
                raise Failure(401, "Invalid dashboard login")
            authorized = True
            if self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin") or (
                (self.command != "GET" or upgrade) and not self.headers.get("Origin")
            ):
                raise Failure(403, "Use the local dashboard origin")
        config_name = path[len(CONFIG_FILES) :] if path.startswith(CONFIG_FILES) else ""
        archive = config_name in server.exports
        public_config = archive or config_name in (dashboard.FILE, dashboard.CATALOG, box_view.FILE)
        active_plate = ACTIVE_PLATE.fullmatch(path)
        log = dashboard.ServiceLogs.PATHS.get(path)
        if (
            self.command == "GET"
            and "token" in params
            and (
                upgrade
                or path in ("/webcam", "/webcam/")
                or path.startswith(FILES)
                or path.startswith(MEDIA)
                or active_plate
                or public_config
                or log
            )
        ):
            if keys and not authorized:
                raise Failure(401, "Invalid key")
            if server.accounts and (login or token or keys):
                raise Failure(401, "Conflicting credentials")
            authorized, token = server.tickets.claim(params.pop("token"))
            if not authorized:
                raise Failure(401, "Invalid ticket")
            if token:
                server.accounts.identify(token)
        if upgrade:
            require(not params)
        public_account = server.accounts and (self.command, path) in (
            ("GET", "/access/info"),
            ("POST", "/access/login"),
            ("POST", "/access/refresh_jwt"),
        )
        if not authorized and (keys or not (upgrade or public_account)):
            raise Failure(401, "API key required")
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if (upgrade or origins or login or server.dashboard or server.accounts) and (
            len(hosts) != 1
            or not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", hosts[0])
            or (origins and origins not in (["http://" + hosts[0]], ["https://" + hosts[0]]))
        ):
            raise Failure(403, "Matching loopback origin required")
        if "Transfer-Encoding" in self.headers or (upgrade and "Content-Length" in self.headers):
            raise Failure(403, "Unsupported transport")
        self.checking_headers = False
        if upgrade:
            return bridge_rpc.websocket(
                self, authorized, admin=admin, token=token, dashboard_login=bool(login)
            )
        if server.dashboard and self.command == "GET":
            asset = "index.html" if path == "/" else path[1:]
            if asset in server.dashboard.assets and "Service-Worker" not in self.headers:
                return server.dashboard.serve(self, asset, hosts[0])
        if self.command == "GET":
            if "date" in params and (
                path.startswith(FILES) or active_plate or public_config or log
            ):
                require(re.fullmatch("[0-9]{1,16}", params.pop("date")))
            if log:
                require(not params)
                return self.plain_text(server.logs.read(log), filename=log + ".log")
            if active_plate:
                require(not params)
                return self.download(path, active=active_plate.group(1))
            if public_config:
                require(not params)
                server.snapshot()
                if archive:
                    with server.exclusive():
                        if config_name not in server.exports:
                            raise Failure(404, "Unknown archive")
                        return self.ranged_file(server.exports[config_name][1])
                view = {
                    dashboard.FILE: server.config_view,
                    dashboard.CATALOG: server.catalog,
                    box_view.FILE: server.box_view.presets,
                }[config_name]
                if not view:
                    raise Failure(404, "No active profile")
                return self.plain_text(view.data)
            if server.recorder and path.startswith(MEDIA):
                require(not params)
                server.snapshot()
                root, name = path[len("/server/files/") :].split("/", 1)
                return self.ranged_file(server.recorder.path(root, name))
            if path in ("/webcam", "/webcam/"):
                if not server.camera:
                    raise Failure(404, "Camera disabled")
                server.snapshot()
                return server.camera.serve(self, params, token=token)
            if path in octoprint.PROBES:
                return 200, octoprint.probe(server, path, params, VERSION)
            if path.startswith(FILES):
                name = unquote(path[len(FILES) :], errors="strict")
                plate = params.pop("plateindex", None)
                require(
                    not params
                    and (
                        plate is None
                        or (
                            ".thumbs" not in name.split("/")
                            and re.fullmatch("[1-9][0-9]{0,3}", plate)
                        )
                    )
                )
                server.snapshot()
                return self.download(name, plate=plate)
        lengths = self.headers.get_all("Content-Length", [])
        require(len(lengths) <= 1)
        length = int(lengths[0]) if lengths else 0
        require(0 <= length <= MAX_JOB + MAX_FIELDS * 12)
        if self.command == "POST" and path == "/server/jsonrpc":
            require(
                not params
                and 0 < length <= bridge_rpc.LIMIT
                and self.headers.get_content_type() == "application/json"
            )
            data = self.rfile.read(length)
            require(len(data) == length)
            response = bridge_rpc.Session(server, admin=admin, token=token).message(data)
            if response is None:
                self.send_response(204)
                self.send_header("Connection", "close")
                self.end_headers()
                return None
            return 200, response
        if self.command == "POST" and path in ("/server/files/upload", "/api/files/local"):
            if not server.control:
                raise Failure(403, "Read-only bridge")
            server.snapshot()
            require(
                not params and length and self.headers.get_content_type() == "multipart/form-data"
            )
            local = path == "/api/files/local"
            change = server.store(self.rfile, length, self.headers.get_boundary(), local=local)
            return 201, octoprint.uploaded(change, FILES) if local else change
        if path.startswith("/access/") and self.command == "POST":
            require(not params)
        if path in ("/server/mqtt/publish", "/server/mqtt/subscribe"):
            for key in ("qos", "timeout", "retain"):
                if key in params:
                    params[key] = json.loads(params[key])
        if length:
            require(
                (
                    self.command == "POST"
                    or (
                        self.command == "DELETE"
                        and path
                        in (
                            BATCH_DELETE,
                            "/server/database/backup",
                            "/server/webcams/item",
                            "/server/announcements/feed",
                            "/access/user",
                        )
                    )
                )
                and length
                <= (
                    bridge_rpc.LIMIT
                    if path
                    in (
                        "/server/database/item",
                        "/server/mqtt/publish",
                        "/server/extensions/request",
                    )
                    else MAX_FIELDS
                )
                and self.headers.get_content_type() == "application/json"
            )
            data = self.rfile.read(length)
            require(len(data) == length)
            body = json.loads(data, object_pairs_hook=unique)
            require(isinstance(body, dict) and not params.keys() & body.keys())
            params.update(body)
        if token:
            server.accounts.identify(token)
        if self.command == "POST":
            if path == "/api/login":
                return 200, octoprint.probe(server, path, params, VERSION)
            if path == "/api/printer/command" or path.startswith(octoprint.RESOURCE):
                return 200, octoprint.control(server, path, params)
        if path.startswith(("/access/", "/machine/usb/")) or path in bridge_rpc.MAINTENANCE_PATHS:
            caller = bridge_rpc.Session(server, admin=admin, token=token)
            return 200, {"result": server.invoke(self.command, path, params, caller=caller)}
        return 200, {"result": server.invoke(self.command, path, params)}

    def do_GET(self):
        try:
            result = self.dispatch()
            if result is None:
                return
            code, body = result
        except Failure as exc:
            code, body = exc.status, {"error": {"code": exc.status, "message": exc.message}}
        except (ValueError, zipfile.BadZipFile, zlib.error, EOFError, RecursionError):
            code, body = 400, {"error": {"code": 400, "message": "Invalid job or printer state"}}
        except (OSError, KeyError, RuntimeError, sqlite3.Error):
            code, body = 503, {"error": {"code": 503, "message": "Check printer before retrying"}}
        self.reply(code, body)
        if self.checking_headers and code in (401, 403) and self.command in ("POST", "DELETE"):
            self.discard_rejected_body()

    def discard_rejected_body(self):
        # Headers and JSON often arrive on separate TCP packets. Closing
        # with unread data can reset the connection and lose the rejection.
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or "Transfer-Encoding" in self.headers
            or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
        ):
            return
        remaining = int(lengths[0])
        if not 0 < remaining <= bridge_rpc.LIMIT:
            return
        deadline = time.monotonic() + 0.15
        with contextlib.suppress(OSError):
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                self.connection.settimeout(timeout)
                block = self.rfile.read1(remaining)
                if not block:
                    break
                remaining -= len(block)

    do_POST = do_DELETE = do_GET


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--control", action="store_true", help="Enable trusted job upload and controls"
    )
    parser.add_argument(
        "--studio-profile",
        action="store_true",
        help="Translate supported Plus4 machine and tool-change sequences on every upload",
    )
    parser.add_argument(
        "--job-mapping",
        action="store_true",
        help="Allow per-job assignments to commissioned automatic Box lanes",
    )
    parser.add_argument("--library", type=Path, help="Retain jobs in a dedicated private directory")
    parser.add_argument(
        "--camera", help="Use the local mjpg-streamer (mjpeg) or a /dev/videoN MJPEG camera"
    )
    parser.add_argument(
        "--timelapse", type=Path, help="Enable recording in a dedicated private directory"
    )
    parser.add_argument(
        "--panel-files", action="store_true", help="Share local job names with a paired display"
    )
    parser.add_argument(
        "--panel-thumbnails",
        action="store_true",
        help="Enable panel browsing with Home and selected job previews (requires Pillow)",
    )
    parser.add_argument(
        "--panel-more",
        action="store_true",
        help="Enable More preferences and short material notices for panel starts with --control",
    )
    parser.add_argument(
        "--panel-chime",
        action="store_true",
        help="Allow a two-pulse job completion and cancellation signal with --panel-more",
    )
    parser.add_argument(
        "--panel-file-icons",
        action="store_true",
        help="Bench only. Transfer 96-pixel file icons to panel RAM with --panel-thumbnails",
    )
    parser.add_argument(
        "--panel-start",
        action="store_true",
        help="Allow paired print starts and recording switches with --control",
    )
    parser.add_argument(
        "--panel-manual",
        action="store_true",
        help="Allow attended page 35 manual controls with --control",
    )
    parser.add_argument(
        "--panel-reload",
        action="store_true",
        help="Allow changes to the automatic reload preference on the paired screen with --control",
    )
    parser.add_argument(
        "--panel-box-service",
        action="store_true",
        help="Allow commissioned Box service and tag reads on the paired panel with --control --manual",
    )
    parser.add_argument(
        "--levelling-bed",
        type=int,
        default=0,
        metavar="TEMP",
        help="Bed target in C for --panel-adjust or --dashboard-levelling mesh (35 to 120, default off)",
    )
    parser.add_argument(
        "--panel-adjust",
        action="store_true",
        help="Allow attended standalone levelling on the paired panel with --control",
    )
    parser.add_argument(
        "--panel-levelling",
        action="store_true",
        help="Allow attended cold preparation from the paired preview with --panel-start",
    )
    parser.add_argument(
        "--usb", type=Path, help="Read trusted jobs from a dedicated mounted directory"
    )
    parser.add_argument(
        "--usb-mount",
        type=Path,
        help="Manage the read-only fstab mount holding --usb with --control",
    )
    parser.add_argument(
        "--job-origin", help="Allow reviewed remote starts from one trusted HTTPS origin"
    )
    parser.add_argument("--job-ca", type=Path, help="Private CA for the job origin")
    parser.add_argument(
        "--dashboard", type=Path, help="Serve a trusted Fluidd web build from a local ZIP"
    )
    parser.add_argument(
        "--dashboard-levelling",
        action="store_true",
        help="Allow attended cold tramming, Z homing and mesh controls with --control",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Allow bounded attended dashboard controls with --control",
    )
    parser.add_argument(
        "--studio-box-status",
        action="store_true",
        help="Include QIDIStudio Box activity fields for all clients, including configured MQTT reports",
    )
    parser.add_argument(
        "--filament-catalog",
        type=Path,
        help="Display a local material list to authenticated clients",
    )
    parser.add_argument(
        "--filament-presets",
        type=Path,
        help="Display local 0.4 mm JSON presets and enable supervised Box labels in control mode",
    )
    parser.add_argument(
        "--peripheral",
        choices=peripherals.GROUPS,
        action="append",
        default=[],
        help="Share local Linux hardware details with authenticated clients. Repeat for another group.",
    )
    parser.add_argument(
        "--network-interface",
        action="append",
        default=[],
        metavar="NAME",
        help="Share addresses and traffic counters for this Linux interface with authenticated dashboard clients. Repeat for another interface.",
    )
    parser.add_argument(
        "--device-report-profile",
        type=Path,
        help="Opt in to periodic HTTPS device reports using an operator-provisioned origin",
    )
    parser.add_argument("--notifier-profile", type=Path, help="Private HTTPS print event profile")
    parser.add_argument(
        "--model-config",
        type=Path,
        action="append",
        default=[],
        help="Publish this public model JSON to authenticated bridge clients (repeatable)",
    )
    parser.add_argument(
        "--mqtt-models",
        action="store_true",
        help="Also share model JSON in replies on the broker uplink",
    )
    parser.add_argument(
        "--mqtt-queries",
        action="store_true",
        help="Allow public object queries and subscription registration via MQTT",
    )
    parser.add_argument(
        "--agent-request",
        action="append",
        default=[],
        metavar="AGENT:METHOD",
        help="Allow one local extension method on a named agent (repeatable)",
    )
    parser.add_argument("--mqtt-profile", type=Path, help="Read-only MQTT reporting profile")
    parser.add_argument(
        "--panel-pairing",
        type=Path,
        help="Provision a new MQTT profile (read-only by default) from Network on the 2.1.3 panel",
    )
    parser.add_argument(
        "--host-store",
        type=Path,
        help="Private independent host releases instead of site installer units",
    )
    parser.add_argument(
        "--update-state",
        type=Path,
        help="Trusted local installer inventory for independently provisioned units",
    )
    parser.add_argument(
        "--user-service",
        action="append",
        default=[],
        help="Auxiliary systemd user service name, without suffix",
    )
    parser.add_argument(
        "--host-power",
        action="store_true",
        help="Allow API-key clients to power off or reboot a cold idle host",
    )
    parser.add_argument(
        "--panel-updates",
        action="store_true",
        help="Allow a confirmed local system update from the cold idle 2.1.3 panel",
    )
    parser.add_argument(
        "--panel-restarts",
        action="store_true",
        help="Allow the connected 2.1.3 panel to request cold idle Klippy and controller restarts",
    )
    parser.add_argument(
        "--dashboard-restarts",
        action="store_true",
        help="Allow the local dashboard login to request cold idle bridge, Klippy and controller restarts",
    )
    parser.add_argument(
        "--client-restarts",
        action="store_true",
        help="Allow API-key clients to restart this bridge and cold idle Klippy",
    )
    parser.add_argument(
        "--power-caselight",
        action="store_true",
        help="Expose the case light as a Klipper power device",
    )
    parser.add_argument(
        "--wled-strip",
        action="append",
        default=[],
        metavar="NAME=HTTPS_ORIGIN",
        help="Trusted WLED JSON endpoint",
    )
    parser.add_argument("--wled-ca", type=Path, help="Trusted CA for WLED")
    parser.add_argument(
        "--panel-accounts",
        action="store_true",
        help="Trust the physically connected 2.1.3 panel to manage local users",
    )
    parser.add_argument(
        "--accounts",
        action="store_true",
        help="Enable local Moonraker accounts with control and PyJWT",
    )
    parser.add_argument(
        "--announcement-origin", help="Trusted HTTPS origin for public announcement feeds"
    )
    parser.add_argument("--announcement-ca", type=Path, help="CA for the announcement origin")
    parser.add_argument(
        "--mqtt-control", action="store_true", help="Allow local MQTT connection controls"
    )
    parser.add_argument(
        "--mqtt-server",
        action="append",
        default=[],
        metavar="NAME=PROFILE",
        help="Alternative TLS broker profile for this binding",
    )
    parser.add_argument(
        "--mqtt-publish",
        action="append",
        default=[],
        metavar="TOPIC",
        help="Permit publishing on one exact application topic",
    )
    parser.add_argument(
        "--mqtt-subscribe",
        action="append",
        default=[],
        metavar="TOPIC",
        help="Permit single-message reads on one exact application topic",
    )
    parser.add_argument(
        "--mqtt-agent-event",
        dest="mqtt_agent_events",
        action="append",
        default=[],
        metavar="AGENT:EVENT",
        help="Forward this agent broadcast to the bound MQTT user (repeatable)",
    )
    parser.add_argument(
        "--mqtt-materials",
        action="store_true",
        help="Include manual and stationary reader labels in the bound user's Box subscriptions",
    )
    parser.add_argument(
        "--mqtt-jobs",
        action="store_true",
        help="Also accept fresh remote job requests on the assigned topic",
    )
    parser.add_argument(
        "--reconnect-job",
        action="store_true",
        help="Retain and reattach to a matching active remote job after bridge restart",
    )
    parser.add_argument(
        "--panel-diagnostics",
        type=Path,
        metavar="MOUNT",
        help="Allow the confirmed idle panel to export a filtered report on this mounted volume",
    )
    parser.add_argument(
        "--panel-network",
        action="store_true",
        help="Show selected wlan0 and eth0 IPv4 addresses on the 2.1.3 panel",
    )
    parser.add_argument(
        "--panel-mqtt",
        action="store_true",
        help="Allow the idle 2.1.3 panel to switch MQTT and choose a provisioned region",
    )
    parser.add_argument(
        "--panel-network-test",
        type=Path,
        help="Allow an idle panel gateway and TLS timing check using this private profile",
    )
    parser.add_argument(
        "--panel-wifi",
        action="store_true",
        help="Allow initial WPA2 setup on an empty dedicated wlan0 supplicant",
    )
    parser.add_argument(
        "--panel-wifi-save",
        action="store_true",
        help="Ask the dedicated supplicant to save a successful panel join",
    )
    parser.add_argument(
        "--panel-wifi-forget",
        action="store_true",
        help="Allow confirmed removal of the sole connected panel Wi-Fi profile",
    )
    args = parser.parse_args()
    if args.panel_diagnostics and not args.control:
        parser.error("--panel-diagnostics requires --control")
    if args.panel_reload and not args.control:
        parser.error("--panel-reload requires --control")
    if args.panel_box_service and not args.manual:
        parser.error("--panel-box-service requires --manual")
    if args.dashboard_levelling and not args.control:
        parser.error("--dashboard-levelling requires --control")
    if args.manual and not args.control:
        parser.error("--manual requires --control")
    if args.panel_levelling and not args.panel_start:
        parser.error("--panel-levelling requires --panel-start")
    if args.levelling_bed and not (
        (args.panel_adjust or args.dashboard_levelling)
        and printing.levelling_temperature(args.levelling_bed)
    ):
        parser.error(
            "--levelling-bed needs --panel-adjust or --dashboard-levelling and 35 to 120 C"
        )
    if args.panel_adjust and not args.control:
        parser.error("--panel-adjust requires --control")
    if args.panel_start and not args.control:
        parser.error("--panel-start requires --control")
    work = printctl.WORK
    if os.geteuid() == 0 or work.stat().st_uid != os.geteuid() or work.stat().st_mode & 0o077:
        parser.error("Run as print service owner with private runtime directory")
    key = secrets.token_hex(32)
    expected = None
    while True:
        restart = serve(args, work, key, expected)
        if not restart:
            return
        expected = wait_restart(work, *restart)


def wait_restart(work, instance, profile, reason):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            current = printctl.request(work, "plus4/restart_status", timeout=2)
            if reason and current["instance"] == instance:
                time.sleep(0.2)
                continue
            if (
                current["profile"] != profile
                or (reason is None and current["instance"] != instance)
                or (reason and (current["previous"] != instance or current["reason"] != reason))
            ):
                raise ValueError("Unrelated print service after restart")
            state = printctl.request(work, "plus4/ownership", action="inspect", timeout=2)
            if state == {"profile": profile, "idle": True, "sealed": False}:
                return current["instance"]
        except (OSError, RuntimeError):
            pass
        time.sleep(0.2)
    raise TimeoutError("Check print service after restart")


def serve(args, work, key, expected):
    with Server(
        work,
        key,
        client_restarts=args.client_restarts,
        dashboard_restarts=args.dashboard_restarts,
        panel_restarts=args.panel_restarts,
        panel_updates=args.panel_updates,
        user_services=args.user_service,
        update_state=args.update_state,
        host_store=args.host_store,
        host_power=args.host_power,
        expected_instance=expected,
        control=args.control,
        studio_profile=args.studio_profile,
        job_mapping=args.job_mapping,
        studio_box_status=args.studio_box_status,
        library=args.library,
        camera_source=args.camera,
        recording=args.timelapse,
        panel_files=args.panel_files,
        panel_thumbnails=args.panel_thumbnails,
        panel_file_icons=args.panel_file_icons,
        panel_more=args.panel_more,
        panel_chime=args.panel_chime,
        panel_start=args.panel_start,
        panel_box_service=args.panel_box_service,
        panel_reload=args.panel_reload,
        panel_diagnostics=args.panel_diagnostics,
        panel_network=args.panel_network,
        panel_mqtt=args.panel_mqtt,
        panel_accounts=args.panel_accounts,
        panel_network_test=args.panel_network_test,
        wifi=args.panel_wifi,
        wifi_save=args.panel_wifi_save,
        wifi_forget=args.panel_wifi_forget,
        panel_manual=args.panel_manual,
        panel_levelling=args.panel_levelling,
        panel_adjust=args.panel_adjust,
        usb_directory=args.usb,
        usb_mount=args.usb_mount,
        job_origin=args.job_origin,
        job_ca=args.job_ca,
        reconnect_job=args.reconnect_job,
        mqtt_profile=args.mqtt_profile,
        panel_pairing=args.panel_pairing,
        notifier_profile=args.notifier_profile,
        device_report_profile=args.device_report_profile,
        mqtt_jobs=args.mqtt_jobs,
        model_config=args.model_config,
        mqtt_models=args.mqtt_models,
        mqtt_queries=args.mqtt_queries,
        mqtt_materials=args.mqtt_materials,
        mqtt_agent_events=args.mqtt_agent_events,
        agent_requests=args.agent_request,
        accounts=args.accounts,
        announcement_origin=args.announcement_origin,
        announcement_ca=args.announcement_ca,
        mqtt_control=args.mqtt_control,
        mqtt_servers=args.mqtt_server,
        mqtt_publish=args.mqtt_publish,
        mqtt_subscribe=args.mqtt_subscribe,
        dashboard_zip=args.dashboard,
        filament_catalog=args.filament_catalog,
        filament_presets=args.filament_presets,
        manual_controls=args.manual,
        power_caselight=args.power_caselight,
        wled_strips=args.wled_strip,
        wled_ca=args.wled_ca,
        dashboard_levelling=args.dashboard_levelling,
        levelling_bed=args.levelling_bed,
        network_interfaces=args.network_interface,
        peripheral_groups=args.peripheral,
    ) as server:
        keyfile = Path(server.inbox.name) / "api-key"
        keyfile.write_text(key, encoding="ascii")
        if server.dashboard:
            password = keyfile.with_name("dashboard-password")
            password.write_text(server.dashboard.password, encoding="ascii")
            print("Dashboard user plus4, temporary password file", password, flush=True)
        print("Loopback API on 17125, temporary key file", keyfile, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return None
        return server.restarting


if __name__ == "__main__":
    main()
