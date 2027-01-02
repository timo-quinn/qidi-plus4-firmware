"""One attended Plus4 enrolment through a provisioned HTTPS origin and local signer."""

import contextlib
import http.client
import json
import os
import re
import socket
import sqlite3
import stat
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

if __package__:
    from . import dashboard, device_report, mqtt_report, panel_images
    from .job_library import Failure
else:
    import dashboard
    import device_report
    import mqtt_report
    import panel_images
    from job_library import Failure


CODE = "/auth/v1/device/get/bindCode"
STATUS = "/auth/v1/get/bind/status"
CALLBACK = "/auth/v1/device/bind/callback"
HEADERS = {"X-Signature", "X-DeviceId", "X-Timezone", "X-Nonce", "X-Timestamp"}
VERSION = "01.02.01.03"
LIMIT = 65536
ACTIVE = {"opening", "scan", "used", "confirming"}


def check(condition):
    if not condition:
        raise ValueError("Invalid pairing exchange")


def document(data):
    value = json.loads(data, object_pairs_hook=mqtt_report.unique)
    check(isinstance(value, dict))
    return value


def result_body(response):
    length = response.length
    raw = response.read(LIMIT + 1)
    check(len(raw) <= LIMIT and (length is None or length == len(raw)))
    result = document(raw) if raw else {}
    code = result.get("code", 200)
    check(result.get("success", True) is True and type(code) is int and code in (0, 200))
    return result


def events(stream):
    """Bound both individual lines and the entire one-shot SSE exchange."""
    remaining = LIMIT * 4
    event = None
    data = []
    while remaining:
        raw = stream.readline(min(remaining, LIMIT) + 1)
        if not raw:
            check(not data and event is None)
            return
        remaining -= len(raw)
        check(remaining >= 0 and len(raw) <= LIMIT and raw.endswith(b"\n"))
        line = raw.decode("utf8").rstrip("\r\n")
        if not line:
            if event:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        name, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value  # noqa: FURB188 - Python 3.7
        if name == "event":
            check(event is None and re.fullmatch("[A-Za-z0-9_-]{1,64}", value))
            event = value
        elif name == "data":
            data.append(value)
    raise ValueError("Pairing stream too large")


def picture(serial, region, code):
    import qrcode

    check(isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9._~+/=-]{1,512}", code))
    # The spelling of regin and the fragment order are part of the app format.
    link = (
        "https://download_aliyun.qidi3dprinter.com/#/?api=CN&model=X-PLUS4"
        f"&regin={region}&sn={serial}&v=1&ver={VERSION}&t={quote(code, safe='')}&deviceName=QIDI_PRINTER"
    )
    qr = qrcode.QRCode(border=4)
    qr.add_data(link)
    cells = qr.get_matrix()
    scale = 256 // len(cells)
    check(scale >= 2)
    margin = (256 - scale * len(cells)) // 2
    pixels = [65535] * (256 * 256)
    for y, row in enumerate(cells):
        for x, black in enumerate(row):
            if black:
                for dy in range(scale):
                    start = (margin + y * scale + dy) * 256 + margin + x * scale
                    pixels[start : start + scale] = [0] * scale
    return panel_images.encode(pixels, 256)


def private_directory(path):
    info = path.lstat()
    check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def publish(path, profile):
    """No replacement of an existing profile, even if two sessions raced."""
    private_directory(path.parent)
    data = json.dumps(mqtt_report.validate(profile)).encode()
    check(len(data) <= 32768)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / "binding"
        with pending.open("xb") as dst:
            os.fchmod(dst.fileno(), 0o600)
            dst.write(data)
            dst.flush()
            os.fsync(dst.fileno())
        check(not os.path.lexists(mqtt_report.revocation(path)))
        os.link(pending, path)
        device_report.sync_parent(path)


def settings_for(config, jobs):
    settings = mqtt_report.private_json(config)
    check(
        isinstance(settings, dict)
        and set(settings) in ({"signer", "broker"}, {"signer", "broker", "job_user"})
    )
    if "job_user" in settings:
        user = settings["job_user"]
        check(isinstance(user, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user))
    if jobs:
        check(
            "job_user" in settings
            and isinstance(settings["broker"], dict)
            and settings["broker"].get("focus_topic")
        )
    return settings


class Client(device_report.Settings):
    def __init__(self, settings, report, output):
        super().__init__(report)
        self.job_user = settings.get("job_user")
        self.output = Path(output)
        check(self.output.is_absolute() and not os.path.lexists(self.output))
        private_directory(self.output.parent)
        check(not os.path.lexists(mqtt_report.revocation(self.output)))
        self.signer = Path(settings["signer"])
        check(self.signer.is_absolute())
        self.template = settings["broker"]
        check(
            isinstance(self.template, dict)
            and not self.template.keys() & {"bound", "username", "password", "user", "panel_alias"}
        )
        mqtt_report.validate(
            dict(self.template, bound=True, username="pending", password="pending", user="pending")
        )
        self.serial = self.template["serial"]
        check(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.serial))

    def sign(self, path, body):
        # Exact bytes to an operator-authorised signer. No token, no executable
        # from a request and no vendor key material in the bridge.
        message = json.dumps(
            {"origin": self.base.geturl(), "path": path, "body": body.decode()}
        ).encode()
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(3)
            peer.connect(str(self.signer))
            _, uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            check(uid in (0, os.geteuid()))
            peer.sendall(message + b"\n")
            with peer.makefile("rb") as stream:
                raw = stream.readline(8193)
        check(len(raw) <= 8192 and raw.endswith(b"\n"))
        headers = document(raw)
        check(
            set(headers) == HEADERS
            and all(
                isinstance(v, str) and re.fullmatch(r"[!-~]{1,1024}", v) for v in headers.values()
            )
        )
        return headers

    @contextlib.contextmanager
    def request(self, path, payload, token=None, watch=None, guard=None):
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        headers = self.sign(path, body)
        headers.update(
            {
                "X-Platform": "3DPrinter",
                "X-DeviceType": "QD_PLUS4",
                "X-Version": VERSION,
                "X-Region": self.region,
                "Accept-Language": "zh_CN",
                "Content-Type": "application/json",
            }
        )
        if path == STATUS:
            headers.update({"Accept": "text/event-stream", "Cache-Control": "no-cache"})
        if token:
            headers["Authorization"] = "Bearer " + token
        with contextlib.closing(
            http.client.HTTPSConnection(
                self.base.hostname, self.base.port, timeout=5, context=self.tls
            )
        ) as conn:
            if guard:
                guard()
            conn.request("POST", path, body, headers)
            if path == STATUS:
                watch(conn.sock)
                conn.sock.settimeout(120)
            with conn.getresponse() as response:
                check(200 <= response.status < 300)
                if path == STATUS:
                    check(response.headers.get_content_type() == "text/event-stream")
                yield response

    def register(self, user, network, guard):
        check(user.get("serialNumber", self.serial) == self.serial)
        token = user.get("token")
        check(isinstance(token, str) and re.fullmatch(r"[!-~]{1,8192}", token))
        identity = user.get("userId")
        check(isinstance(identity, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identity))
        check(self.job_user is None or identity == self.job_user)
        mac, ip = network
        payload = {
            "serialNumber": self.serial,
            "bind": True,
            "macAddress": mac,
            "ipAddress": ip,
            "firmwareVersion": self.template["version"],
            "region": self.region,
            "directMqtt": True,
        }
        with self.request(CALLBACK, payload, token, guard=guard) as response:
            result_body(response)
        alias = user.get("nickname")
        if (
            not isinstance(alias, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,23}", alias)
            or alias == token
        ):
            alias = "Linked"
        return identity, alias

    def profile(self, account, granted):
        identity, alias = account
        check(
            granted.get("serialNumber", self.serial) == self.serial
            and granted.get("userId", identity) == identity
        )
        host = self.template["host"]
        check(granted.get("mqttIp") in (host, f"{host}:{self.template['port']}"))
        return mqtt_report.validate(
            dict(
                self.template,
                bound=True,
                user=identity,
                panel_alias=alias,
                username=granted.get("mqttAccount"),
                password=granted.get("mqttPassword"),
            )
        )


class Controller:
    """Only the private panel socket may open or extend a QR session."""

    def __init__(self, server, config, report, output, *, jobs=False):
        self.jobs = jobs
        self.config = config
        self.policy = settings_for(config, jobs) if jobs else None
        if jobs:
            check(server.cloud is not None)
        self.server = server
        self.output = Path(output)
        self.client = None
        self.report = report
        self.directory = Path(server.inbox.name)
        self.lock = threading.RLock()
        self.worker = None
        self.phase = "idle"
        self.request = ""
        self.panel = None
        self.logout = None
        self.visible = False
        self.connection = None
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.alias = ""
        if os.path.lexists(mqtt_report.revocation(self.output)):
            self.change("revoked")
        elif os.path.lexists(self.output):
            self.request = uuid.uuid4().hex
            self.bound(mqtt_report.read(self.output))
        else:
            import paho.mqtt.client as mqtt
            import qrcode

            check(callable(qrcode.QRCode) and hasattr(mqtt, "CallbackAPIVersion"))
            self.client = Client(self.policy or settings_for(config, False), report, output)

    def check_jobs(self, profile):
        # Pin the assigned device route and account across activation and restart.
        # The service supplies credentials and the optional display alias only.
        check(
            self.jobs and not self.stop.is_set() and settings_for(self.config, True) == self.policy
        )
        dynamic = {"bound", "user", "username", "password", "panel_alias"}
        check(
            profile["user"] == self.policy["job_user"]
            and {k: v for k, v in profile.items() if k not in dynamic} == self.policy["broker"]
        )

    def bound(self, profile):
        if __package__:
            from .mqtt_bridge import Broker
        else:
            from mqtt_bridge import Broker
        if self.jobs:
            self.check_jobs(profile)
        broker = Broker(self.server, self.output, self.jobs, pairing=self)
        check(profile == broker.profile and profile["bound"] and profile["user"])
        reporter = device_report.Reporter(self.report, broker, self.output)
        if self.client:
            check(reporter.base == self.client.base and reporter.region == self.client.region)
            if self.jobs and self.server.reconnect_job:
                self.server.cloud.configure_link(broker, paired=True)
        self.server.reporter = reporter
        self.server.broker = broker
        self.alias = profile.get("panel_alias", "Linked")
        self.change("paired")
        self.ready.set()

    def activate(self, stop):
        if stop.is_set():
            return
        reporter = self.server.reporter
        broker = self.server.broker
        worker = threading.Thread(target=reporter.run, args=(stop,), daemon=True)
        worker.start()
        try:
            broker.run(stop)
        finally:
            stop.set()
            worker.join(timeout=6)

    def watch(self, connection):
        with self.lock:
            check(self.current())
            self.connection = connection

    def current(self):
        return (
            self.phase in ACTIVE
            and not self.server.closing.is_set()
            and time.monotonic() < min(self.deadline, self.heartbeat + 4)
        )

    def image(self):
        return self.directory / ("pair-" + self.request)

    def change(self, phase):
        self.phase = phase
        if phase != "scan":
            with contextlib.suppress(FileNotFoundError):
                self.image().unlink()
        if phase not in ACTIVE and self.connection:
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_RDWR)

    def snapshot(self):
        with self.lock:
            if self.phase in ACTIVE and not self.current():
                self.change("expired")
            if self.phase == "paired":
                if self.server.reporter.marker_failed:
                    self.alias = "Retry logout"
                elif os.path.lexists(mqtt_report.revocation(self.output)):
                    self.stop.set()
                    self.server.broker.online = False
                    self.change("revoked")
            return [
                self.directory.name,
                self.request,
                self.phase,
                self.alias if self.phase == "paired" else "",
            ]

    def handle(self, request, stamp, panel, action, reference):
        with self.lock:
            if action in ("pair-ask", "pair-back", "pair-drop"):
                check(self.phase == "paired" and reference == self.request)
                previous, self.logout = self.logout, None
                if action == "pair-ask":
                    self.logout = (panel, time.monotonic() + 15)
                    return
                if action == "pair-back":
                    return
                check(previous and panel == previous[0] and time.monotonic() < previous[1])
                self.stop.set()
                self.server.broker.online = False
                self.server.reporter.block_reconnect()
                if self.server.reporter.marker_failed or not os.path.lexists(
                    mqtt_report.revocation(self.output)
                ):
                    self.alias = "Retry logout"
                    raise ValueError("Could not persist local logout")
                self.change("revoked")
                return
            if action == "pair-open":
                check(
                    reference is None
                    and self.client is not None
                    and self.phase in ("idle", "failed", "expired", "cancelled")
                    and not (self.worker and self.worker.is_alive())
                )
                check(
                    not os.path.lexists(self.client.output)
                    and not os.path.lexists(mqtt_report.revocation(self.client.output))
                )
                self.request = request
                self.stamp = stamp
                self.panel = panel
                self.visible = False
                self.heartbeat = time.monotonic()
                self.deadline = self.heartbeat + 120
                self.phase = "opening"
                self.worker = threading.Thread(target=self.run, daemon=True, name="plus4-pair")
                self.worker.start()
                return
            check(reference == self.request and panel == self.panel and self.current())
            if action == "pair-stop":
                self.change("cancelled")
            else:
                self.stamp = stamp
                self.heartbeat = time.monotonic()
                if action == "pair-visible" and self.phase == "scan":
                    self.visible = True

    def address(self):
        return device_report.address(
            dashboard.links(self.client.interfaces), self.client.interfaces
        )

    def guard(self):
        check(self.address() == self.network)
        with self.lock:
            check(self.current() and self.visible)
            stamp = self.stamp
        state = self.server.check_panel(self.panel, stamp, permission=True)
        check(state["plus4_handover"]["panel"] == "connected")
        check(
            not os.path.lexists(self.client.output)
            and not os.path.lexists(mqtt_report.revocation(self.client.output))
        )
        with self.lock:
            check(self.current())

    def run(self):
        try:
            self.network = self.address()
            check(self.network)
            data = {"serialNumber": self.client.serial}
            with self.client.request(CODE, data) as response:
                image = picture(
                    self.client.serial, self.client.region, result_body(response).get("data")
                )
            with self.lock:
                check(self.current())
            with self.client.request(STATUS, data, watch=self.watch) as response:
                with self.lock:
                    check(self.current())
                    panel_images.replace(self.image(), image)
                    self.phase = "scan"
                self.accept(response)
        except (
            Failure,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            OSError,
            http.client.HTTPException,
            subprocess.SubprocessError,
            sqlite3.Error,
        ):
            pass  # Never publish exceptions containing service bodies or credentials.
        finally:
            with self.lock:
                self.connection = None
                if self.phase in ACTIVE:
                    self.change("failed")

    def accept(self, response):
        identity = None
        for event, payload in events(response):
            with self.lock:
                check(self.current())
                if event == "qr_invalid":
                    self.change("expired")
                    return
                if event == "qr_used":
                    check(self.visible and self.phase == "scan")
                    self.change("used")
                    continue
            if event == "user_info":
                self.guard()
                with self.lock:
                    check(self.current() and self.phase in ("scan", "used"))
                    self.change("confirming")
                identity = self.client.register(document(payload), self.network, self.guard)
            elif event == "bind_success":
                self.guard()
                check(identity and self.phase == "confirming")
                profile = self.client.profile(identity, document(payload))
                with self.lock:
                    check(self.current())
                    if self.jobs:
                        self.check_jobs(profile)
                    publish(self.client.output, profile)
                    self.bound(profile)
                return
        raise ValueError("Premature end of enrolment")

    def close(self):
        with self.lock:
            if self.phase in ACTIVE:
                self.change("cancelled")
        if self.worker:
            self.worker.join(timeout=6)
