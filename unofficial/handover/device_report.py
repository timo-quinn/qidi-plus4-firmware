"""Optional device status reports to a single operator-provisioned HTTPS origin."""

import contextlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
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
