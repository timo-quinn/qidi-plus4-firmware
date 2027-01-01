"""Public dashboard views for the commissioned loopback bridge."""

import base64
import configparser
import hmac
import io
import ipaddress
import json
import math
import os
import platform
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import zipfile
from collections import deque
from pathlib import Path
from typing import ClassVar

if __package__:
    from .job_library import Failure
else:
    from job_library import Failure


MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
    ".webmanifest": "application/manifest+json",
}


class Dashboard:
    """Serve a trusted operator-provided web build, without extracting it."""

    def __init__(self, path):
        self.password = secrets.token_hex(32)
        self.auth = b"Basic " + base64.b64encode(("plus4:" + self.password).encode())
        self.assets = {}
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 64 * 1024**2:
            raise ValueError("Expected a trusted Fluidd ZIP up to 64 MiB")
        self.archive = zipfile.ZipFile(path)
        try:
            total = 0
            for item in self.archive.infolist():
                name = item.filename
                if item.is_dir() or name == "sw.js":
                    continue
                if (
                    name.startswith(("server/", "printer/", "machine/", "access/", "webcam/"))
                    or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", name)
                    or any(part.startswith(".") for part in name.split("/"))
                ):
                    continue
                mime = MIME.get(Path(name).suffix)
                if not mime:
                    continue
                total += item.file_size
                if (
                    name in self.assets
                    or len(self.assets) >= 4096
                    or item.file_size > 16 * 1024**2
                    or total > 128 * 1024**2
                    or item.flag_bits & 1
                    or stat.S_ISLNK(item.external_attr >> 16)
                    or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                ):
                    raise ValueError("Unsupported or oversized dashboard member")
                self.assets[name] = (item, mime)
            if not {"index.html", "config.json"} <= self.assets.keys():
                raise ValueError(
                    "Expected index.html and config.json at the root of the dashboard ZIP"
                )
        except Exception:
            self.archive.close()
            raise

    def authenticate(self, headers):
        return len(headers) == 1 and hmac.compare_digest(headers[0].encode(), self.auth)

    def serve(self, handler, name, host):
        item, mime = self.assets[name]
        data = self.archive.read(item)
        handler.send_response(200)
        handler.send_header("Content-Type", mime)
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self' ws://"
            + host
            + " wss://"
            + host
            + "; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'; "
            "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
            "worker-src 'self' blob:; img-src 'self' data: blob:; font-src 'self' data:; media-src 'self' blob:",
        )
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(data)


# No arbitrary config sections, serial paths, pins or executable macro text.
AXIS = ("position_min", "position_max", "position_endstop", "homing_speed")
HEAT = ("min_temp", "max_temp", "max_power")
VISIBLE = {
    "printer": (
        "kinematics",
        "max_velocity",
        "max_accel",
        "max_z_velocity",
        "max_z_accel",
        "minimum_cruise_ratio",
        "square_corner_velocity",
    ),
    "stepper_x": AXIS,
    "stepper_y": AXIS,
    "stepper_z": AXIS,
    "extruder": HEAT
    + (
        "nozzle_diameter",
        "filament_diameter",
        "min_extrude_temp",
        "max_extrude_only_distance",
        "pressure_advance",
        "pressure_advance_smooth_time",
    ),
    "heater_bed": HEAT,
    "heater_generic chamber": HEAT,
    "fan": ("max_power", "off_below"),
    "fan_generic auxiliary_cooling_fan": ("max_power", "off_below"),
    "fan_generic chamber_circulation_fan": ("max_power", "off_below"),
    "output_pin caselight": ("scale",),
    "probe": ("x_offset", "y_offset", "z_offset"),
    "idle_timeout": ("timeout",),
}


def profile(source, *, levelling=False):
    settings, config = {}, {}
    for section, fields in VISIBLE.items():
        for name in fields:
            value = source.get("settings", {}).get(section, {}).get(name)
            if name == "kinematics":
                if value != "corexy":
                    continue
            elif type(value) not in (int, float) or not math.isfinite(value):
                continue
            settings.setdefault(section, {})[name] = value
            raw = source.get("config", {}).get(section, {}).get(name)
            # Keep the written representation only if it is the same number.
            text = str(value)
            if (
                type(value) in (int, float)
                and isinstance(raw, str)
                and re.fullmatch(r"[-+0-9.eE]{1,32}", raw)
            ):
                try:
                    if float(raw) == value:
                        text = raw
                except ValueError:
                    pass
            config.setdefault(section, {})[name] = text
    # Fluidd checks section presence on startup. A marker reveals no
    # virtual SD directory, macro contents or private service options.
    present = {k.lower() for group in ("settings", "config") for k in source.get(group, {})}
    markers = ["virtual_sdcard", "pause_resume", "display_status", "gcode_macro CANCEL_PRINT"]
    if levelling:
        markers.extend(("z_tilt", "bed_mesh"))
    for name in markers:
        if name.lower() in present:
            config[name] = {}
            settings[name.lower()] = {}
    return {"settings": settings, "config": config}


ROOT = {"name": "config", "path": "/config", "permissions": "r"}
FILE = "plus4-view.cfg"


CATALOG = "officiall_filas_list.cfg"


def model_config(paths, private=()):
    """Snapshot only the public JSON resources selected by the operator."""

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        remaining = 256 * 1024
        models = {}
        if len(paths) > 32:
            raise ValueError
        for path in paths:
            key = path.stem
            if (
                path.suffix != ".json"
                or path.is_symlink()
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,95}", key)
                or key == "error"
                or key in models
            ):
                raise ValueError
            with open(
                path,
                "rb",
                opener=lambda name, mode: os.open(
                    name, mode | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                ),
            ) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or any(
                    path is not None and os.path.samestat(info, os.stat(path)) for path in private
                ):
                    raise ValueError
                raw = source.read(remaining + 1)
            remaining -= len(raw)
            if remaining < 0:
                raise ValueError
            models[key] = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
        # Leave room for the enclosing RPC and broker envelopes on every
        # supported Python interpreter, independent of its recursion limit.
        level = [models]
        for _ in range(33):
            children = []
            for item in level:
                if isinstance(item, dict):
                    children.extend(item.values())
                elif isinstance(item, list):
                    children.extend(item)
            if not children:
                break
            level = children
        else:
            raise ValueError
        # Verify that every transport can encode this snapshot.
        json.dumps(models, ensure_ascii=False, allow_nan=False).encode("utf8")
        return models
    except (OSError, ValueError, RecursionError):
        raise ValueError("Invalid public model config") from None


class Catalog:
    """A display-only snapshot. No profile or heater reads these values."""

    def __init__(self, path):
        try:
            with open(
                path,
                "rb",
                opener=lambda name, flags: os.open(
                    name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                ),
            ) as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise ValueError
                raw = source.read(65537)
            if len(raw) > 65536:
                raise ValueError
            config = configparser.ConfigParser(interpolation=None)
            config.read_string(raw.decode("utf-8-sig"))
            self.public = self.parse(config)
            text = io.StringIO()
            config.write(text)
            self.data = text.getvalue().encode("ascii")
        except (ValueError, configparser.Error, OSError):
            raise ValueError("Invalid filament catalog") from None
        self.item = {
            "path": CATALOG,
            "size": len(self.data),
            "modified": time.time(),
            "permissions": "r",
        }

    @staticmethod
    def parse(config):
        fields = ("filament", "type", "min_temp", "max_temp", "box_min_temp", "box_max_temp")
        result = {field: {} for field in fields + ("colordict", "vendor_list")}
        if config.defaults():
            raise ValueError
        label = r"[a-zA-Z0-9 .#+_/-]{1,96}"
        for section in config.sections():
            row = config[section]
            if section in ("colordict", "vendor_list"):
                pattern = r"#[0-9a-fA-F]{6}" if section == "colordict" else label
                for key, value in row.items():
                    if not re.fullmatch(r"0|[1-9][0-9]{0,2}", key) or not re.fullmatch(
                        pattern, value
                    ):
                        raise ValueError
                    result[section][key] = value
                continue
            match = re.fullmatch(r"fila([1-9][0-9]?)", section)
            if not match or set(row) != set(fields):
                raise ValueError
            if not any(row.values()):
                continue
            index = match[1]
            for field in fields:
                value = row[field]
                numeric = field.endswith("_temp")
                if not re.fullmatch(r"[0-9]{1,3}" if numeric else label, value):
                    raise ValueError
                result[field][index] = int(value) if numeric else value
            for prefix in ("", "box_"):
                if result[prefix + "min_temp"][index] > result[prefix + "max_temp"][index]:
                    raise ValueError
        if not all(result.values()):
            raise ValueError
        return result


class ConfigView:
    def __init__(self, source, *, levelling=False):
        self.public = profile(source, levelling=levelling)
        lines = ["# Selected running Plus4 settings. Incomplete, for display only."]
        for section, fields in self.public["config"].items():
            lines.extend(("", "[" + section + "]"))
            lines.extend(f"{name}: {value}" for name, value in fields.items())
        self.data = ("\n".join(lines) + "\n").encode("ascii")
        self.item = {
            "path": FILE,
            "size": len(self.data),
            "modified": time.time(),
            "permissions": "r",
        }


def config_directory(storage, items):
    return {
        "dirs": [],
        "files": [dict(item, filename=item["path"]) for item in items],
        "disk_usage": shutil.disk_usage(storage)._asdict(),
        "root_info": ROOT,
    }


def read(path):
    try:
        return Path(path).read_text(encoding="ascii", errors="replace")
    except OSError:
        return ""


def memory(text):
    return {
        field: int(amount)
        for field, amount in re.findall(
            r"^(MemTotal|MemAvailable|VmRSS):\s+(\d+) kB", text, re.MULTILINE
        )
    }


def cpu_times(text):
    result = {}
    for line in text.splitlines():
        if not line.startswith("cpu"):
            continue
        name, *ticks = line.split()
        if len(ticks) >= 4 and all(v.isdigit() for v in ticks[:8]):
            fields = [int(v) for v in ticks[:8]]
            result[name] = (sum(fields), sum(fields[3:5]))
    return result


def ip_snapshot():
    ip = shutil.which("ip", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if not ip:
        raise OSError("Missing iproute2")
    return subprocess.check_output(
        [ip, "-json", "-det", "address"], timeout=1, stderr=subprocess.DEVNULL
    )


def links(interfaces):
    data = json.loads(ip_snapshot())
    result = {}
    if not isinstance(data, list):
        return result
    for link in data:
        if not isinstance(link, dict):
            continue
        name = link.get("ifname")
        mac = link.get("address")
        addresses = link.get("addr_info")
        if (
            not isinstance(name, str)
            or name not in interfaces
            or link.get("operstate") != "UP"
            or link.get("link_type") != "ether"
            or not isinstance(mac, str)
            or not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac)
            or not isinstance(addresses, list)
        ):
            continue
        ips = []
        for entry in addresses:
            if not isinstance(entry, dict) or not isinstance(entry.get("local"), str):
                continue
            value = entry["local"]
            if "%" in value:
                continue
            try:
                version = ipaddress.ip_address(value).version
            except ValueError:
                continue
            if entry.get("family") == ("inet" if version == 4 else "inet6"):
                ips.append(
                    {
                        "family": "ipv" + str(version),
                        "address": value,
                        "is_link_local": entry.get("scope") == "link",
                    }
                )
        if ips:
            result[name] = {"mac_address": mac, "ip_addresses": ips}
    return result


def traffic(interfaces, previous, elapsed):
    result = {}
    for line in read("/proc/net/dev").splitlines():
        name, _, text = line.strip().partition(":")
        if name not in interfaces:
            continue
        tokens = text.split()
        if len(tokens) != 16 or not all(re.fullmatch("[0-9]{1,20}", v) for v in tokens):
            continue
        row = {
            prefix + "_" + field: int(tokens[offset + i])
            for prefix, offset in (("rx", 0), ("tx", 8))
            for i, field in enumerate(("bytes", "packets", "errs", "drop"))
        }
        row["bandwidth"] = 0.0
        if name in previous and elapsed > 0:
            delta = [row[k] - previous[name][k] for k in ("rx_bytes", "tx_bytes")]
            if min(delta) >= 0:
                row["bandwidth"] = round(sum(delta) / elapsed, 2)
        result[name] = row
    return result


def system_info(network):
    values = memory(read("/proc/meminfo"))
    distro = {
        k: v.strip('"')
        for k, v in re.findall(
            r"^(ID|VERSION_ID|PRETTY_NAME)=(.*)$", read("/etc/os-release"), re.MULTILINE
        )
    }
    return {
        "system_info": {
            "machine_name": "plus4-independent",
            "provider": "none",
            "python": {
                "version": list(sys.version_info),
                "version_string": sys.version.replace("\n", " "),
            },
            "cpu_info": {
                "cpu_count": os.cpu_count() or 1,
                "bits": str(struct.calcsize("P") * 8) + "bit",
                "processor": platform.machine(),
                "total_memory": values.get("MemTotal"),
                "memory_units": "kB",
                "serial_number": "",
                "cpu_desc": "",
                "model": "",
                "hardware_desc": "",
            },
            "distribution": {
                "name": distro.get("PRETTY_NAME", platform.system()),
                "id": distro.get("ID", platform.system().lower()),
                "version": distro.get("VERSION_ID", platform.release()),
                "kernel_version": platform.release(),
            },
            "virtualization": {"virt_type": "unknown", "virt_identifier": "unknown"},
            "available_services": [],
            "service_state": {},
            "sd_info": {},
            "network": network,
            "canbus": {},
        }
    }


class ServiceLogs:
    """Record public state transitions without accepting any free-text log messages."""

    PATHS: ClassVar = {
        "/server/files/klippy.log": "klippy",
        "/server/files/moonraker.log": "moonraker",
    }

    def __init__(self):
        self.lock = threading.Lock()
        self.lines = {name: deque(maxlen=256) for name in self.PATHS.values()}
        self.previous = {}

    def observe(self, server, status):
        if status is None:
            service = "disconnected"
            printer = "service=disconnected"
        else:
            service = status.get("webhooks", {}).get("state")
            if service not in ("ready", "startup", "shutdown", "error"):
                service = "unknown"
            stats = status.get("print_stats")
            job = stats.get("state") if isinstance(stats, dict) else None
            if job not in ("standby", "printing", "paused", "complete", "cancelled", "error"):
                job = "unknown"
            handover = status.get("plus4_handover", {})
            fault = any(
                isinstance(handover.get(key), dict) and handover[key].get("phase") == "fault"
                for key in ("colour", "feed")
            )
            printer = f"service={service} print={job} box_fault={'yes' if fault else 'no'}"
        mqtt = ("online" if server.broker.online else "offline") if server.broker else "disabled"
        history = server.history.storage
        if history not in ("ready", "memory", "fault"):
            history = "unknown"
        bridge = f"service={service} mqtt={mqtt} history={history}"
        with self.lock:
            for name, message in (("klippy", printer), ("moonraker", bridge)):
                if self.previous.get(name) != message:
                    self.previous[name] = message
                    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    self.lines[name].append(f"{now} {message}\n")

    def read(self, name):
        with self.lock:
            header = f"# Plus4 independent {name} filtered state transitions (UTC)\n"
            return (header + "".join(self.lines[name])).encode("ascii")


class Host:
    """Measure this process and the Linux host once per second."""

    def __init__(self, interfaces=()):
        if isinstance(interfaces, str) or not all(
            isinstance(s, str) and re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", s)
            for s in interfaces
        ):
            raise ValueError("Expected exact Linux interface names")
        self.interfaces = frozenset(interfaces)
        self.network_lock = threading.Lock()
        self.network_due = 0
        self.network = {}
        self.lock = threading.Lock()
        self.samples = deque(maxlen=30)
        self.last = time.monotonic()
        self.process = time.process_time()
        self.cpus = cpu_times(read("/proc/stat"))
        self.current = {}

    def system_info(self):
        # Fetch only on demand. The addresses and the independent process
        # counters have different cadences and never share a sampling lock.
        with self.network_lock:
            now = time.monotonic()
            if self.interfaces and now >= self.network_due:
                try:
                    self.network = links(self.interfaces)
                except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
                    self.network = {}
                self.network_due = now + 10
            snapshot = self.network
        return system_info(snapshot)

    def observe(self):
        now = time.monotonic()
        elapsed = now - self.last
        if self.samples and elapsed < 0.95:
            return
        proc = time.process_time()
        usage = (
            round(100 * (proc - self.process) / elapsed, 2) if elapsed > 0 and self.samples else 0.0
        )
        self.process, self.last = proc, now
        cpus = cpu_times(read("/proc/stat"))
        rates = {}
        for name, (total, idle) in cpus.items():
            previous, rest = self.cpus.get(name, (total, idle))
            if total > previous and 0 <= idle - rest <= total - previous:
                rates[name] = round(100 * (1 - (idle - rest) / (total - previous)), 2)
        self.cpus = cpus
        mem = memory(read("/proc/meminfo"))
        system = {}
        if "MemTotal" in mem and "MemAvailable" in mem:
            system = {
                "total": mem["MemTotal"],
                "available": mem["MemAvailable"],
                "used": mem["MemTotal"] - mem["MemAvailable"],
            }
        temp = read("/sys/class/thermal/thermal_zone0/temp").strip()
        sample = {
            "cpu_usage": usage,
            "time": time.time(),
            "mem_units": "kB",
            "memory": memory(read("/proc/self/status")).get("VmRSS"),
        }
        network = (
            traffic(self.interfaces, self.current.get("network", {}), elapsed)
            if self.interfaces
            else {}
        )
        with self.lock:
            self.samples.append(sample)
            self.current = {
                "system_memory": system,
                "system_cpu_usage": rates,
                "network": network,
                "cpu_temp": int(temp) / 1000 if re.fullmatch("-?[0-9]{1,6}", temp) else None,
            }

    def stats(self, connections, live=False):
        with self.lock:
            result = dict(
                self.current,
                websocket_connections=connections,
                moonraker_stats=self.samples[-1] if live else list(self.samples),
            )
        if not live:
            uptime = read("/proc/uptime").split()
            result.update(throttled_state=None, system_uptime=float(uptime[0]) if uptime else None)
        return result


class Console:
    limit = 1000
    commands: ClassVar = {
        "PAUSE": "Pause the current print",
        "RESUME": "Resume an ordinary pause",
        "CANCEL_PRINT": "Cancel the current print or pending download",
        "SDCARD_RESET_FILE": "Clear a completed or cancelled job from the display",
    }
    queries: ClassVar = {
        "M105": "Report heater temperatures",
        "M114": "Report G-code position",
        "M119": "Query endstop states",
        "QUERY_ENDSTOPS": "Query endstop states",
        "STATUS": "Report Klipper state",
        "HELP": "List available commands",
    }

    def __init__(self, events, manual=None):
        self.manual = manual or {}
        self.lock = threading.Lock()
        self.events = events
        self.entries = deque(maxlen=self.limit)

    def help(self, control):
        return {**self.queries, **self.commands, **self.manual} if control else self.queries.copy()

    def history(self, params):
        count = str(params.get("count", 0))
        if set(params) - {"count"} or not re.fullmatch("[0-9]{1,9}", count):
            raise Failure(400, "Invalid console history count")
        with self.lock:
            return {"gcode_store": list(self.entries)[-int(count) :]}

    def record(self, command, response=None):
        with self.lock:
            self.entries.append({"type": "command", "message": command, "time": time.time()})
            if response is not None:
                self.entries.append({"type": "response", "message": response, "time": time.time()})
                self.events.publish("notify_gcode_response", response)

    def query(self, command, status, control, endstops):
        if command == "M105":
            readings = []
            for name, label in (
                ("extruder", "T"),
                ("heater_bed", "B"),
                ("heater_generic chamber", "C"),
            ):
                sensor = status.get(name) or {}
                if all(
                    type(sensor.get(k)) in (float, int) and math.isfinite(sensor[k])
                    for k in ("temperature", "target")
                ):
                    readings.append(f"{label}:{sensor['temperature']:.1f} /{sensor['target']:.1f}")
            if not readings:
                raise Failure(409, "No heater samples")
            response = " ".join(readings)
        elif command in ("M119", "QUERY_ENDSTOPS"):
            response = " ".join(f"{name}:{state}" for name, state in endstops(status).items())
        elif command == "M114":
            position = status.get("gcode_move", {}).get("gcode_position")
            if not position or len(position) < 4:
                raise Failure(409, "No position sample")
            response = " ".join(f"{axis}:{v:.3f}" for axis, v in zip("XYZE", position))
        elif command == "STATUS":
            response = "Klipper state: " + status["webhooks"]["state"]
        elif command == "HELP":
            response = "\n".join(f"{name}: {desc}" for name, desc in self.help(control).items())
        else:
            raise Failure(400, "Unknown status query")
        self.record(command, response)
