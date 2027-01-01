"""Optional device status reports to a single operator-provisioned HTTPS origin."""

import contextlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

if __package__:
    from . import cloud, dashboard, mqtt_report
else:
    import cloud
    import dashboard
    import mqtt_report


PATH = "/community/v1/device/status/report"
HOUR = 3600
LIMIT = 65536


class Schedule:
    def __init__(self, now, bound):
        self.bound = bound
        self.finished(now)

    def finished(self, now):
        self.last = now

    def due(self, now, bound):
        if self.bound != bound:
            self.bound = bound
            self.finished(now)
        return now - self.last >= (HOUR if bound else 12 * HOUR)


def address(links, interfaces):
    for name in interfaces:
        link = links.get(name)
        if link:
            for item in link["ip_addresses"]:
                if item["family"] == "ipv4" and not item["is_link_local"]:
                    return link["mac_address"], item["address"]
    return None


def binding_lost(body):
    if len(body) > LIMIT:
        return False

    def invalid(_):
        raise ValueError("Invalid JSON constant")

    try:
        data = json.loads(body, object_pairs_hook=mqtt_report.unique, parse_constant=invalid)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and type(data.get("code")) is int and data["code"] == 40004


class Settings:
    def __init__(self, path):
        config = mqtt_report.private_json(path)
        if not isinstance(config, dict) or not {
            "origin",
            "region",
            "interfaces",
        } <= config.keys() <= {"origin", "region", "interfaces", "ca"}:
            raise ValueError("Expected device report origin, region and interfaces")
        self.base = cloud.origin(config["origin"])
        self.region = config["region"]
        self.interfaces = config["interfaces"]
        if (
            not isinstance(self.region, str)
            or not re.fullmatch("[A-Za-z0-9_-]{1,32}", self.region)
            or not isinstance(self.interfaces, list)
            or not 1 <= len(self.interfaces) <= 2
            or not all(
                isinstance(s, str) and re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", s)
                for s in self.interfaces
            )
            or len(set(self.interfaces)) != len(self.interfaces)
            or (
                "ca" in config
                and (not isinstance(config["ca"], str) or not Path(config["ca"]).is_absolute())
            )
        ):
            raise ValueError("Invalid device report settings")
        self.tls = ssl.create_default_context(cafile=config.get("ca"))


def sync_parent(path):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def gateway_latency(interface):
    """One echo to the selected interface's unique current IPv4 gateway."""
    tools = "/usr/sbin:/sbin:/usr/bin:/bin"
    ip, ping = (shutil.which(name, path=tools) for name in ("ip", "ping"))
    if not ip or not ping or interface not in ("eth0", "wlan0"):
        raise ValueError
    routes = json.loads(
        subprocess.check_output(
            [ip, "-json", "-4", "route", "show", "default", "dev", interface],
            timeout=1,
            stderr=subprocess.DEVNULL,
        )
    )
    if not isinstance(routes, list) or len(routes) != 1 or not isinstance(routes[0], dict):
        raise ValueError
    route = routes[0]
    if (
        route.get("dst") != "default"
        or route.get("dev", interface) != interface
        or not isinstance(route.get("gateway"), str)
    ):
        raise ValueError("Expected one IPv4 gateway for the selected interface")
    gateway = ipaddress.IPv4Address(route["gateway"])
    if gateway.is_unspecified or gateway.is_multicast or gateway.is_loopback or gateway.is_reserved:
        raise ValueError
    output = subprocess.check_output(
        [ping, "-4", "-n", "-c", "1", "-W", "1", "-I", interface, str(gateway)],
        env={"LC_ALL": "C"},
        timeout=2,
        stderr=subprocess.DEVNULL,
    )
    match = re.search(rb"\btime[=<]([0-9]{1,4}(?:\.[0-9]+)?) ms", output)
    if not match:
        raise ValueError
    return max(1, round(float(match[1])))


class NetworkTest(Settings):
    """An attended measurement. No HTTP request, identity or credentials."""

    def __init__(self, path, interfaces):
        super().__init__(path)
        if not set(self.interfaces) <= {"eth0", "wlan0"}.intersection(interfaces):
            raise ValueError("Choose enabled panel interfaces for --panel-network-test")
        self.worker = None
        self.result = ("", None, None)
        self.cancelled = threading.Event()
        self.next_test = 0

    def start(self, request, panel, interface, ip, guard):
        if (
            interface not in self.interfaces
            or not isinstance(ip, str)
            or time.monotonic() < self.next_test
            or (self.worker and self.worker.is_alive())
        ):
            raise ValueError
        self.next_test = time.monotonic() + 5
        self.cancelled.clear()
        self.panel = panel
        self.result = (request, None, None)
        self.worker = threading.Thread(
            target=self.measure, args=(request, interface, ip, guard), daemon=True
        )
        self.worker.start()

    def measure(self, request, interface, ip, guard):
        def current():
            if self.cancelled.is_set():
                return False
            current_ip = address(dashboard.links([interface]), [interface])
            return current_ip and current_ip[1] == ip and guard() and not self.cancelled.is_set()

        try:
            if not current():
                return
            try:
                router = gateway_latency(interface)
            except (OSError, ValueError, subprocess.SubprocessError):
                router = -1
            if not current():
                return
            self.result = (request, router, None)
            start = time.monotonic()
            try:
                with contextlib.closing(
                    http.client.HTTPSConnection(
                        self.base.hostname,
                        self.base.port,
                        context=self.tls,
                        timeout=3,
                        source_address=(ip, 0),
                    )
                ) as conn:
                    conn.connect()
                elapsed = max(1, round((time.monotonic() - start) * 1000))
            except (OSError, ValueError, http.client.HTTPException):
                elapsed = -1
            if current():
                self.result = (request, router, elapsed if elapsed <= 30000 else -1)
        except (OSError, KeyError, ValueError, subprocess.SubprocessError):
            return

    def close(self):
        self.cancelled.set()
        if self.worker:
            self.worker.join(timeout=4)


class Reporter(Settings):
    def __init__(self, path, broker, broker_path):
        super().__init__(path)
        self.broker = broker
        self.marker = mqtt_report.revocation(broker_path)
        self.marker_failed = False
        self.schedule = Schedule(time.monotonic(), broker.profile["bound"])

    def run(self, stop):
        while not stop.wait(HOUR):
            self.tick(stop)

    def tick(self, stop):
        profile = self.broker.profile
        if stop.is_set() or not self.schedule.due(time.monotonic(), profile["bound"]):
            return
        try:
            pair = address(dashboard.links(self.interfaces), self.interfaces)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            return
        if not pair or stop.is_set():
            return
        mac, ip = pair
        payload = {
            "serialNumber": profile["serial"],
            "bind": profile["bound"],
            "macAddress": mac,
            "ipAddress": ip,
            "firmwareVersion": profile["version"],
            "region": self.region,
        }
        try:
            lost = self.post(payload)
        except (OSError, http.client.HTTPException, ValueError):
            print("Device status report unavailable", file=sys.stderr)
            return
        finally:
            self.schedule.finished(time.monotonic())
        if lost and profile["bound"]:
            stop.set()
            self.broker.online = False
            self.block_reconnect()

    def post(self, payload):
        with contextlib.closing(
            http.client.HTTPSConnection(
                self.base.hostname, self.base.port, timeout=5, context=self.tls
            )
        ) as conn:
            conn.request(
                "POST",
                PATH,
                json.dumps(payload).encode("utf8"),
                {"Content-Type": "application/json"},
            )
            with conn.getresponse() as response:
                if not 400 <= response.status < 600:
                    return False
                length = response.length
                body = response.read(LIMIT + 1)
                return (length is None or length == len(body)) and binding_lost(body)

    def block_reconnect(self):
        # Do not alter or copy credentials. An explicit operator rebind is required.
        try:
            try:
                fd = os.open(self.marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass  # Even an empty marker blocks access. Retry the directory sync.
            else:
                with os.fdopen(fd, "wb") as f:
                    f.write(b"unbound\n")
                    f.flush()
                    os.fsync(f.fileno())
            sync_parent(self.marker)
            self.marker_failed = False
        except OSError:
            self.marker_failed = True
            print(
                "Could not persist binding loss. Disable the MQTT profile before restart.",
                file=sys.stderr,
            )
        print(
            "Device binding lost. MQTT stopped. Check the local profile before restarting.",
            file=sys.stderr,
        )
