"""Optional broker session for the commissioned bridge. No general RPC forwarding."""

import json
import re
import sqlite3
import ssl
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path

if __package__:
    from . import mqtt_controls, mqtt_report, printctl, reporting
    from .job_library import Failure
else:
    import mqtt_controls
    import mqtt_report
    import printctl
    import reporting
    from job_library import Failure


DISCOVERY = ("printer.info", "server.info", "printer.objects.list", "server.mqtt.mqtt_status")


class Connection:
    """An individual connection can stop without clearing a binding revocation."""

    def __init__(self, stop):
        self.stop = stop
        self.cancel = threading.Event()

    def is_set(self):
        return self.stop.is_set() or self.cancel.is_set()


class Broker:
    def __init__(
        self,
        server,
        path,
        jobs,
        agent_events=(),
        *,
        materials=False,
        models=False,
        queries=False,
        control=False,
        panel=False,
        regions=None,
        pairing=None,
        publish=(),
        subscribe=(),
    ):
        self.server = server
        self.studio_box_status = getattr(server, "studio_box_status", False)
        self.profile = mqtt_report.read(path)
        self.local_control = control
        if control and not (server.control and self.profile["bound"] and self.profile["user"]):
            raise ValueError("Local MQTT controls require a bound profile and control")
        self.paths = {"default": path}
        self.profiles = {"default": self.profile}
        self.region = "default"
        for name, other in (regions or {}).items():
            record = mqtt_report.read(other)
            if any(
                record.get(k) != self.profile.get(k)
                for k in ("serial", "version", "ver", "user", "bound", "focus_topic")
            ):
                raise ValueError("MQTT region must use the same device and binding")
            self.paths[name] = other
            self.profiles[name] = record
        self.exchange = mqtt_controls.Exchange(self, publish, subscribe)
        if jobs and (not self.profile.get("focus_topic") or not server.cloud or not server.control):
            raise ValueError(
                "Broker job requests need a bound device topic and a trusted job origin"
            )
        if models and not (
            server.model_config
            and self.profile.get("focus_topic")
            and self.profile["bound"]
            and self.profile["user"]
        ):
            raise ValueError("Model replies require a bound device topic and public models")
        if queries and not (
            self.profile.get("focus_topic") and self.profile["bound"] and self.profile["user"]
        ):
            raise ValueError("Status queries require a bound device topic")
        self.queries = queries
        self.models = models
        self.jobs = jobs
        self.pairing = pairing
        if materials and not (
            server.control and self.profile.get("focus_topic") and server.box_view.presets
        ):
            raise ValueError(
                "Material reports need control, filament presets and a bound device topic"
            )
        self.materials = server.box_view if materials else None
        if agent_events and not (server.control and self.profile["bound"] and self.profile["user"]):
            raise ValueError("Agent forwarding requires control and a bound user")
        self.routes = set()
        for rule in agent_events:
            match = re.fullmatch(r"([a-zA-Z0-9_.-]{1,128}):([a-zA-Z0-9_.-]{1,128})", rule)
            if not match or match[2] in ("connected", "disconnected"):
                raise ValueError("Use an exact AGENT:EVENT pair")
            self.routes.add(match.groups())
        self.lock = threading.Condition()
        self.transition = threading.Lock()
        self.stop = None
        self.connection = None
        self.enabled = True
        self.failed = False
        self.retry_at = 0
        self.outbox = deque(maxlen=8)
        self._online = False
        self.panel_token = None
        if panel:
            self.panel_token = uuid.uuid4().hex
            with server.library.connect() as db:
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mqtt_selection'"
                ).fetchone():
                    db.execute(
                        "CREATE TABLE mqtt_selection (id INTEGER PRIMARY KEY CHECK(id=1),"
                        "region TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN(0,1)))"
                    )
                    db.execute("INSERT INTO mqtt_selection VALUES(1,'default',1)")
                row = db.execute("SELECT region,enabled FROM mqtt_selection WHERE id=1").fetchone()
                if not row or row[0] not in self.paths or row[1] not in (0, 1):
                    raise ValueError("Invalid saved MQTT region or switch")
                self.region, self.enabled = row[0], bool(row[1])
                self.profile = self.profiles[self.region]

    def panel_status(self):
        with self.lock:
            return {
                "route": Path(self.server.inbox.name).name,
                "names": list(self.paths),
                "region": self.region,
                "enabled": self.enabled,
                "online": self.online,
                "busy": self.transition.locked(),
                "token": self.panel_token,
            }

    def save_selection(self):
        if self.panel_token:
            with self.server.library.connect() as db:
                changed = db.execute(
                    "UPDATE mqtt_selection SET region=?,enabled=? WHERE id=1",
                    (self.region, self.enabled),
                )
                if changed.rowcount != 1:
                    raise Failure(503, "MQTT settings unavailable")

    @property
    def online(self):
        return self._online

    @online.setter
    def online(self, value):
        with self.lock:
            if value and self.connection and self.connection.is_set():
                return
            if self.panel_token and value != self._online:
                self.panel_token = uuid.uuid4().hex
            self._online = value
            if not value:
                self.outbox.clear()
                self.exchange.cancel()
            self.lock.notify_all()

    def broadcast(self, name, detail):
        if (name, detail["event"]) not in self.routes:
            return
        with self.lock:
            if self.online and len(self.outbox) < self.outbox.maxlen:
                self.outbox.append((time.monotonic() + 5, detail))

    def flush_event(self, session):
        """Only the reporter thread touches Paho. Never replay across connections."""
        with self.lock:
            if not self.outbox or self.server.closing.is_set():
                return
            expires, detail = self.outbox.popleft()
        if time.monotonic() < expires and session.user:
            rpc = {"jsonrpc": "2.0", "method": "notify_agent_event", "params": [detail]}
            session.publish(session.user, session.envelope("notify_from_printer", rpc))

    def local_plate(self, source):
        # A missing remote UID must never turn a cloud job into a local one.
        try:
            selected = self.server.history.selection(source)
        except (sqlite3.Error, ValueError):
            return None
        if selected and "uid" not in selected:
            return selected.get("plateindex", "1")

    def sample(self):
        sample = mqtt_report.sample(
            self.server.work,
            studio_box_status=self.studio_box_status,
            local_plate=self.local_plate if getattr(self.server, "history", None) else None,
        )
        status = sample["status"]
        service = status["plus4_handover"]
        if service["instance"] != self.server.instance:
            raise ValueError("Print service changed")
        stats = status.get("print_stats", {})
        uid = service.get("job_uid")
        if (
            uid
            and uid != "native"
            and stats.get("state") in ("paused", "printing")
            and self.server.cloud
        ):
            transfer = self.server.cloud.status()
            plate = transfer.get("plateIndex")
            if (
                transfer.get("uid") == uid
                and transfer.get("jobState") == "started"
                and isinstance(plate, str)
                and re.fullmatch("[1-9][0-9]{0,3}", plate)
            ):
                stats["plateindex"] = plate
        return sample

    def stopping(self):
        return (
            self.failed
            or self.server.closing.is_set()
            or (self.stop and self.stop.is_set())
            or not self.enabled
        )

    def check_binding(self, region):
        for name in {"default", region}:
            if mqtt_report.read(self.paths[name]) != self.profiles[name]:
                raise ValueError("Broker provisioning changed")

    def request(self, action, args, *, panel=None):
        if not self.local_control:
            raise Failure(403, "Local MQTT controls disabled")
        if action in ("publish", "subscribe"):
            return self.exchange.request(action, args)
        if not self.transition.acquire(False):
            raise Failure(409, "Broker transition in progress")
        try:
            with self.lock:
                if panel is not None:
                    token, name = panel
                    if not self.panel_token or token != self.panel_token:
                        raise Failure(409, "Stale panel selection")
                    if (
                        action == "mqtt-region"
                        and self.enabled
                        and isinstance(name, str)
                        and name in self.paths
                    ):
                        action, args = "server_change", {"server": name}
                    elif name is None and action == (
                        "mqtt-disconnect" if self.enabled else "mqtt-connect"
                    ):
                        action = action[5:]
                    else:
                        raise Failure(400, "Invalid panel selection")
                return self.change(action, args)
        finally:
            self.transition.release()

    def change(self, action, args):
        region = self.region
        if action == "server_change":
            region = args.get("server", "")
            if not isinstance(region, str) or args.keys() - {"server"}:
                raise Failure(400, "Expected a region")
            if region not in self.paths:
                return {
                    "result": "error",
                    "msg": "Region is not existed!" if region else "Region cannot be empty!",
                }
        elif action not in ("connect", "disconnect") or args:
            raise Failure(400, "Unexpected broker request")
        if self.panel_token:
            self.panel_token = uuid.uuid4().hex
            if action != "disconnect":
                if self.failed:
                    raise Failure(503, "MQTT unavailable")
                try:
                    self.check_binding(region)
                except (ValueError, OSError) as exc:
                    raise Failure(503, "MQTT binding unavailable") from exc
        deadline = time.monotonic() + 12
        if action == "disconnect" or region != self.region:
            self.disable()
            self.save_selection()
            if not self.lock.wait_for(lambda: self.connection is None, timeout=12):
                raise Failure(504, "Broker disconnect timed out")
            if action == "disconnect":
                return {"mqtt_status": "offline"}
        previous = self.region
        activating = self.panel_token and not self.enabled
        self.region = region
        self.profile = self.profiles[region]
        self.enabled = True
        self.lock.notify_all()
        try:
            while not self.online and not self.stopping():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Failure(504, "Broker connection timed out")
                self.lock.wait(min(0.1, remaining))
            if self.stopping():
                raise Failure(503, "MQTT unavailable")
            if activating:
                self.save_selection()
        except (Failure, sqlite3.Error):
            if activating:
                self.disable()
                self.region = previous
                self.profile = self.profiles[previous]
            raise
        return {"server": region} if action == "server_change" else {"mqtt_status": "online"}

    def disable(self):
        self.enabled = False
        self.retry_at = 0
        if self.connection:
            self.connection.cancel.set()
        self.online = False
        self.lock.notify_all()

    def run(self, stop):
        delay = 2
        with self.lock:
            self.stop = stop
        while not stop.is_set():
            with self.lock:
                if not self.enabled:
                    self.retry_at = 0
                    self.lock.wait(0.1)
                    continue
                if time.monotonic() < self.retry_at:
                    self.lock.wait(0.1)
                    continue
                self.connection = Connection(stop)
            try:
                if self.local_control:
                    self.check_binding(self.region)
                mqtt_report.connected(self.profile, self.connection, self.sample, broker=self)
            except (ImportError, PermissionError, ssl.SSLError, ValueError, KeyError):
                with self.lock:
                    self.failed = True
                print(
                    "MQTT disabled. Check Paho, TLS, permissions and the commissioned service.",
                    file=sys.stderr,
                )
                return
            except (RuntimeError, OSError):
                self.retry_at = time.monotonic() + delay
                delay = min(delay * 2, 60)
            finally:
                with self.lock:
                    self.online = False
                    if self.connection.cancel.is_set():
                        self.retry_at = 0
                        delay = 2
                    self.connection = None
                    self.lock.notify_all()

    def handle(self, session, frame):
        if (
            not (self.jobs or self.models or self.queries)
            or not self.online
            or self.server.closing.is_set()
        ):
            return
        stamp = frame.get("ts")
        rpc = frame.get("data")
        if not (
            frame.get("event") == "request"
            and frame.get("serialNumber") == self.profile["serial"]
            and type(stamp) is int
            and -1000 <= int(time.time() * 1000) - stamp <= 10000
            and isinstance(rpc, dict)
        ):
            return
        identity = rpc.get("id")
        method = rpc.get("method")
        args = rpc.get("params", {})
        if not (
            (type(identity) is int and abs(identity) < 2**53)
            or (isinstance(identity, str) and re.fullmatch("[A-Za-z0-9_.:-]{1,128}", identity))
        ):
            return
        if not isinstance(method, str) or not re.fullmatch("[a-z_.]{1,80}", method):
            return
        reply = {"jsonrpc": "2.0", "id": identity}
        try:
            if rpc.get("jsonrpc", "2.0") != "2.0" or not isinstance(args, dict):
                raise Failure(-32602, "Invalid request")
            if self.queries and method in DISCOVERY:
                if args or not session.user:
                    raise Failure(400, "Expected a bound discovery request")
                reply["result"] = self.discover(session, method)
            elif self.queries and method in ("printer.objects.query", "printer.objects.subscribe"):
                reply["result"] = self.objects(session, method, args, identity)
            else:
                reply["result"] = self.dispatch(method, args, identity)
        except Failure as exc:
            reply["error"] = {
                "code": -32602 if exc.status == 400 else exc.status,
                "message": "Request refused",
            }
        except (TypeError, ValueError, OverflowError, RecursionError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        except (KeyError, sqlite3.Error, RuntimeError, OSError):
            reply["error"] = {"code": -32603, "message": "Check printer status"}
        payload = session.envelope("ack", reply)
        payload["action"] = method
        session.publish(session.up, payload, qos=1)

    def objects(self, session, method, args, identity):
        if set(args) != {"objects"} or not session.user:
            raise Failure(400, "Expected a bound object selection")
        if method == "printer.objects.subscribe":
            return session.register(identity, args["objects"])
        fields = reporting.selection(args["objects"])
        sample = self.query_sample(session)
        return {"eventtime": sample["eventtime"], "status": session.snapshot(sample, fields)}

    def query_sample(self, session):
        sample = self.sample()
        if session.instance != self.server.instance or self.server.closing.is_set():
            raise Failure(409, "Changed printer")
        return sample

    def discover(self, session, method):
        # Never forward local endpoints. They can contain paths, configuration
        # errors, machine identities and capabilities unavailable on this topic.
        sample = self.query_sample(session)
        if method == "printer.objects.list":
            return {"objects": sorted(session.snapshot(sample, reporting.PUBLIC))}
        if method == "server.mqtt.mqtt_status":
            return {"mqtt_status": "online"}
        state = sample["status"]["webhooks"]["state"]
        if state not in ("ready", "startup", "shutdown", "error", "disconnected"):
            raise Failure(409, "Unknown service state")
        if method == "printer.info":
            return {
                "state": state,
                "state_message": "",
                "hostname": "plus4-independent",
                "software_version": self.server.version,
            }
        return {
            "moonraker_version": self.server.version,
            "klippy_connected": state != "disconnected",
            "klippy_state": state,
            "components": ["klippy_apis", "mqtt"],
            "failed_components": [],
            "registered_directories": [],
            "warnings": [],
        }

    def check_job_access(self):
        if self.stopping():
            raise Failure(403, "Broker stopped")
        if self.pairing:
            try:
                self.pairing.check_jobs(self.profile)
                self.check_binding(self.region)
            except (ValueError, OSError, RecursionError) as exc:
                raise Failure(403, "Job binding unavailable") from exc

    def control(self, action, args, identity):
        uid = args.get("uid")
        if (
            set(args) != {"uid"}
            or not isinstance(uid, str)
            or uid == "native"
            or uid != self.server.cloud.status().get("uid")
            or (self.pairing and not self.server.cloud.owns(self, uid))
        ):
            raise Failure(409, "Different remote job")
        with self.server.library.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cloud_controls (uid TEXT, request TEXT, PRIMARY KEY(uid,request))"
            )
            if not db.execute(
                "INSERT OR IGNORE INTO cloud_controls VALUES(?,?)", (uid, json.dumps(identity))
            ).rowcount:
                raise Failure(409, "Duplicate request")
        self.check_job_access()
        if action == "cancel" and self.server.cloud.cancel(uid):
            return "ok"
        sample = self.sample()
        self.check_job_access()
        printctl.request(
            self.server.work,
            "plus4/remote_control",
            instance=self.server.instance,
            uid=uid,
            sample=sample["eventtime"],
            action=action,
            timeout=3,
        )
        return "ok"

    def dispatch(self, method, args, identity):
        if self.models and method == "server.mqtt.model_config":
            if args:
                raise Failure(400, "Unexpected model request parameters")
            return self.server.model_config
        if not self.jobs:
            raise Failure(-32601, "Unsupported broker operation")
        self.check_job_access()
        if method in ("printer.print.pause", "printer.print.resume", "printer.print.cancel"):
            return self.control(method.rsplit(".", 1)[1], args, identity)
        if method == "printer.print.start":
            if not args.get("fileurl"):
                raise Failure(400, "Expected remote job")
            return self.server.invoke("POST", "/printer/print/start", args, job_broker=self)
        if method == "server.cloud.job" and not args:
            info = self.server.cloud.status()
            if self.pairing and not self.server.cloud.owns(self, info.get("uid")):
                return {}
            return {k: v for k, v in info.items() if k != "filename"}
        if method == "server.mqtt.mqtt_status" and not args:
            return {"mqtt_status": "online"}
        raise Failure(-32601, "Unsupported broker operation")
