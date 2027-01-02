"""Moonraker JSON-RPC subset shared by HTTP and live status sessions."""

import copy
import hmac
import json
import secrets
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import Future, TimeoutError
from urllib.parse import quote

if __package__:
    from .box_view import FluiddBox
    from .job_library import Failure
else:
    from box_view import FluiddBox
    from job_library import Failure

LEVELLING = {
    "BED_MESH_PROFILE": "dashboard-profile",
    "BED_MESH_CLEAR": "dashboard-clear",
    "Z_TILT_ADJUST": "dashboard-tram",
    "BED_MESH_CALIBRATE": "dashboard-mesh",
}
LIMIT = 64 * 1024
AGENT_TIMEOUT = 5
READ = {
    "machine.update.status",
    "machine.device_power.devices",
    "machine.device_power.status",
    "machine.wled.strips",
    "machine.wled.status",
    "server.info",
    "server.extensions.list",
    "server.notifiers.list",
    "server.announcements.list",
    "server.announcements.feeds",
    "api.qidiclient.files.list",
    "api.qidiclient.config.offical_filament_list",
    "api.qidiclient.files.stats",
    "machine.proc_stats",
    "machine.system_info",
    "machine.peripherals.serial",
    "machine.peripherals.usb",
    "machine.usb.status",
    "machine.peripherals.video",
    "server.gcode_store",
    "printer.gcode.help",
    "printer.query_endstops.status",
    "server.database.list",
    "server.cloud.job",
    "server.mqtt.mqtt_status",
    "server.mqtt.model_config",
    "server.temperature_store",
    "server.sensors.list",
    "server.sensors.info",
    "server.sensors.measurements",
    "server.webcams.list",
    "machine.timelapse.lastframeinfo",
    "access.oneshot_token",
    "server.config",
    "printer.info",
    "printer.list_endpoints",
    "printer.objects.list",
    "printer.objects.query",
    "server.files.list",
    "server.files.roots",
    "server.files.metadata",
    "server.files.thumbnails",
    "server.history.list",
    "server.history.totals",
    "server.job_queue.status",
}
MQTT_CONTROL = {
    "server.mqtt.publish",
    "server.mqtt.subscribe",
    "server.mqtt.connect",
    "server.mqtt.disconnect",
    "server.mqtt.server_change",
}
RESTARTS = {"printer.restart", "printer.firmware_restart", "server.restart"}
RESTART_PATHS = {"/" + name.replace(".", "/") for name in RESTARTS}
UPDATES = {
    "machine.update." + action
    for action in ("full", "moonraker", "klipper", "system", "client", "recover")
}
MAINTENANCE = (
    RESTARTS
    | UPDATES
    | {
        "machine.reboot",
        "machine.shutdown",
        "machine.services.start",
        "machine.services.stop",
        "machine.services.restart",
    }
)
MAINTENANCE_PATHS = {"/" + name.replace(".", "/") for name in MAINTENANCE}
CONTROL = {
    *MAINTENANCE,
    "machine.usb.mount",
    "machine.usb.eject",
    "machine.device_power.on",
    "machine.device_power.off",
    "machine.wled.on",
    "machine.wled.off",
    "machine.wled.toggle",
    "server.extensions.request",
    *MQTT_CONTROL,
    "server.announcements.update",
    "server.announcements.dismiss",
    "printer.breakheater",
    "printer.breakmacro",
    "printer.emergency_stop",
    "printer.print.start",
    "server.files.metascan",
    "server.files.zip",
    "server.files.move",
    "server.files.copy",
    "machine.timelapse.render",
    "machine.timelapse.saveframes",
    "printer.print.pause",
    "printer.print.resume",
    "printer.print.cancel",
    "printer.multi_color_controller.flow_stop",
    "printer.multi_color_controller.set_filament_info",
    "printer.gcode.script",
    "server.history.reset_totals",
    "server.history.update.one_job_id",
    "server.database.restore",
    "server.database.compact",
    "server.database.config.select",
    "server.database.config.select_all",
    "server.database.config.update",
    "server.database.config.update_batch",
    "server.job_queue.pause",
    "server.job_queue.start",
    "server.job_queue.jump",
}
SPECIAL = {
    "machine.device_power.get_device": ("GET", "/machine/device_power/device"),
    "machine.device_power.post_device": ("POST", "/machine/device_power/device"),
    "machine.wled.get_strip": ("GET", "/machine/wled/strip"),
    "machine.wled.post_strip": ("POST", "/machine/wled/strip"),
    "access.get_user": ("GET", "/access/user"),
    "access.post_user": ("POST", "/access/user"),
    "access.delete_user": ("DELETE", "/access/user"),
    "access.users.list": ("GET", "/access/users/list"),
    "access.user.password": ("POST", "/access/user/password"),
    "access.user.password_by_name": ("POST", "/access/user/password_by_name"),
    "server.announcements.post_feed": ("POST", "/server/announcements/feed"),
    "server.announcements.delete_feed": ("DELETE", "/server/announcements/feed"),
    "server.database.post_backup": ("POST", "/server/database/backup"),
    "server.database.delete_backup": ("DELETE", "/server/database/backup"),
    "server.database.config.delete": ("DELETE", "/server/database/config/delete"),
    "server.database.get_item": ("GET", "/server/database/item"),
    "server.database.post_item": ("POST", "/server/database/item"),
    "server.database.delete_item": ("DELETE", "/server/database/item"),
    "server.files.delete_batch_file": ("DELETE", "/server/files/delete_batch_file"),
    "machine.timelapse.get_settings": ("GET", "/machine/timelapse/settings"),
    "machine.timelapse.post_settings": ("POST", "/machine/timelapse/settings"),
    "server.webcams.get_item": ("GET", "/server/webcams/item"),
    "server.webcams.post_item": ("POST", "/server/webcams/item"),
    "server.webcams.delete_item": ("DELETE", "/server/webcams/item"),
    "server.webcams.test": ("POST", "/server/webcams/test"),
    "server.files.post_directory": ("POST", "/server/files/directory"),
    "server.files.delete_directory": ("DELETE", "/server/files/directory"),
    "server.files.get_directory": ("GET", "/server/files/directory"),
    "server.history.get_job": ("GET", "/server/history/job"),
    "server.history.delete_job": ("DELETE", "/server/history/job"),
    "server.job_queue.post_job": ("POST", "/server/job_queue/job"),
    "server.job_queue.delete_job": ("DELETE", "/server/job_queue/job"),
}


def require(value):
    if not value:
        raise ValueError("Invalid parameters")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def error(code, message, number=None):
    return {"jsonrpc": "2.0", "error": {"code": code, "message": message}, "id": number}


def select_fields(params):
    require(
        set(params) == {"objects"}
        and isinstance(params["objects"], dict)
        and len(params["objects"]) <= 64
    )
    result = {}
    for name, fields in params["objects"].items():
        if fields is None:
            result[name] = ""
        else:
            require(
                isinstance(fields, list)
                and len(fields) <= 128
                and all(isinstance(x, str) and x and "," not in x for x in fields)
            )
            result[name] = ",".join(fields) if fields else ","
    return result


class KlippyUnavailable(Failure):
    """The private status query failed or belongs to a different instance."""


class Notifications:
    """Never let a slow browser stall a file operation or print command."""

    def __init__(self):
        self.lock = threading.RLock()
        self.listeners = {}
        self.agents = {}
        self.calls = {}
        self.klippy_state = None
        self.klippy_sample = -1
        self.last_disconnect = -1
        self.generation = 0

    def klippy(self, started, state):
        # An older socket timeout must not supersede a more recent success.
        with self.lock:
            if started <= self.klippy_sample:
                return state == self.klippy_state and started > self.last_disconnect
            self.klippy_sample = started
            previous, self.klippy_state = self.klippy_state, state
            if previous is not None and previous != state:
                if state == "disconnected":
                    self.last_disconnect = started
                    self.generation += 1
                if state in ("ready", "shutdown", "disconnected"):
                    self.publish("notify_klippy_" + state, None)
            return True

    def count(self):
        with self.lock:
            return len(self.listeners)

    def connect(self, session):
        with self.lock:
            self.listeners[session] = deque(maxlen=16)

    def disconnect(self, session):
        with self.lock:
            self.listeners.pop(session, None)
            for target, future in self.calls.values():
                if target is session and not future.done():
                    future.set_exception(Failure(503, "Agent disconnected"))
            public = self.agents.pop(session, None)
            if public:
                self.publish(
                    "notify_agent_event", {"agent": public["name"], "event": "disconnected"}
                )

    def list_agents(self):
        with self.lock:
            return {"agents": list(self.agents.values())}

    def request_agent(self, args, allowed, caller=None):
        name = args.get("agent")
        method = args.get("method")
        arguments = args.get("arguments")
        require(
            isinstance(name, str)
            and isinstance(method, str)
            and set(args) <= {"agent", "method", "arguments"}
            and (arguments is None or isinstance(arguments, (list, dict)))
        )
        if (name, method) not in allowed:
            raise Failure(403, "Agent method disabled")
        with self.lock:
            target = next((s for s, info in self.agents.items() if info["name"] == name), None)
            if target is None:
                raise Failure(404, "Agent not connected")
            if caller is target:
                raise Failure(409, "Cannot call the requesting agent")
            outbox = self.listeners[target]
            if outbox is None or len(outbox) == outbox.maxlen or len(self.calls) >= 8:
                raise Failure(503, "Agent busy")
            number = secrets.randbits(52)
            while number in self.calls:
                number = secrets.randbits(52)
            item = {"jsonrpc": "2.0", "id": number, "method": method}
            if arguments is not None:
                item["params"] = arguments
            require(len(json.dumps(item, allow_nan=False)) <= 16384)
            future = Future()
            self.calls[number] = (target, future)
            outbox.append(item)
        try:
            return future.result(timeout=AGENT_TIMEOUT)
        except TimeoutError:
            raise Failure(504, "Agent request timed out") from None
        finally:
            with self.lock:
                self.calls.pop(number, None)
                if item in outbox:
                    outbox.remove(item)

    def agent_reply(self, session, item):
        number = item.get("id")
        if type(number) is not int:
            return
        with self.lock:
            target, future = self.calls.get(number, (None, None))
            if target is not session or future.done():
                return
            try:
                require(
                    set(item) == {"jsonrpc", "id", "result"}
                    and len(json.dumps(item, allow_nan=False)) <= 16384
                )
            except (ValueError, RecursionError):
                future.set_exception(Failure(502, "Agent request failed"))
            else:
                future.set_result(item["result"])

    def register_agent(self, session, info):
        # Never include authentication parameters in shared metadata.
        name = info["client_name"]
        public = {"name": name, "type": "agent", "version": info["version"], "url": info["url"]}
        require(all(v.isprintable() and len(v) <= 256 for v in public.values()))
        with self.lock:
            require(session in self.listeners and session not in self.agents)
            if any(a["name"].casefold() == name.casefold() for a in self.agents.values()):
                raise Failure(409, "Agent already connected")
            self.agents[session] = public
            session.authorized = True
            self.publish(
                "notify_agent_event", {"agent": name, "event": "connected", "data": public}
            )

    def agent_event(self, session, args, broadcast):
        with self.lock:
            if session not in self.agents or not session.server.control:
                raise Failure(403, "Agent connection required")
            name = self.agents[session]["name"]
            event = args.get("event")
            require(
                set(args) <= {"event", "data"}
                and isinstance(event, str)
                and 0 < len(event) <= 128
                and event.isprintable()
                and event not in ("connected", "disconnected")
            )
            detail = {"event": event}
            if not broadcast:
                detail["agent"] = name
            if args.get("data") is not None:
                detail["data"] = args["data"]
            try:
                require(len(json.dumps(detail, allow_nan=False)) <= 16384)
            except RecursionError:
                raise ValueError("Invalid event") from None
            self.publish("notify_agent_event", detail)
            if broadcast and session.server.broker:
                session.server.broker.broadcast(name, detail)
            return "ok"

    def publish(self, method, detail):
        with self.lock:
            for session, outbox in self.listeners.items():
                if session.authorized and outbox is not None:
                    # Coalesce unsent intermediate percentages on a fast link.
                    # Keep the initial receipt and terminal result distinct.
                    if (
                        method == "notify_slice_download_print"
                        and outbox
                        and outbox[-1]["method"] == method
                    ):
                        previous = outbox[-1]["params"][0]
                        if (
                            previous["uid"] == detail["uid"]
                            and previous["jobState"] == detail["jobState"] == "downloading"
                            and previous["progress"] != "downloading_0%"
                        ):
                            outbox.pop()
                    if len(outbox) == outbox.maxlen:
                        self.listeners[session] = None
                    else:
                        # Studio dispatches lifecycle events only when params is present.
                        params = [] if detail is None else [detail]
                        outbox.append({"jsonrpc": "2.0", "method": method, "params": params})

    def pending(self, session):
        with self.lock:
            outbox = self.listeners[session]
            if outbox is None:
                raise Failure(503, "Reconnect and reload state")
            events = list(outbox)
            outbox.clear()
            return events


def script_name(payload):
    if isinstance(payload, dict) and payload.get("method") == "printer.gcode.script":
        params = payload.get("params")
        if isinstance(params, dict) and isinstance(params.get("script"), str):
            return params["script"].strip().upper().partition(" ")[0]
    return ""


class Session:
    def __init__(
        self, server, *, live=False, authorized=True, admin=False, token=None, dashboard_login=False
    ):
        self.server = server
        self.admin = admin
        self.dashboard_login = live and authorized and dashboard_login
        self.token = token
        self.live = live
        self.authorized = authorized
        self.identity = secrets.randbits(52)
        self.subscription = {}
        self.generation = None
        self.stats_sample = None
        self.sensor_sample = None
        self.services = {}
        self.identified = False
        self.failed_mesh_save = False
        self.fluidd = False
        self.picker = None
        self.studio_incidents = None
        self.flush_at = None
        self.previous = {}

    def message(self, data, *, submit=None):
        try:
            payload = json.loads(
                data, object_pairs_hook=unique, parse_constant=lambda _: require(False)
            )
        except (ValueError, RecursionError):
            return error(-32700, "Parse error")
        if isinstance(payload, list):
            if not 1 <= len(payload) <= 16 or any(
                script_name(item) in LEVELLING for item in payload
            ):
                return error(-32600, "Invalid batch")
            replies = [self.respond(item) for item in payload]
            return [r for r in replies if r is not None] or None
        script = script_name(payload)
        if (
            submit
            and self.authorized
            and isinstance(payload, dict)
            and (
                payload.get("method")
                in (
                    "machine.wled.on",
                    "machine.wled.off",
                    "machine.wled.toggle",
                    "machine.wled.get_strip",
                    "machine.wled.post_strip",
                    "machine.wled.status",
                    "machine.wled.strips",
                    "server.announcements.post_feed",
                    "server.announcements.update",
                    "printer.print.start",
                    "server.job_queue.start",
                    "server.extensions.request",
                    *MQTT_CONTROL,
                    *UPDATES,
                )
                or script.startswith("G28")
                or script.split(maxsplit=1)[:1] == ["READ_RFID"]
                or script in ("BED_MESH_CALIBRATE", "Z_TILT_ADJUST")
            )
        ):
            return submit(payload)
        return self.respond(payload)

    def respond(self, item):
        if (
            self.live
            and self.authorized
            and isinstance(item, dict)
            and item.get("jsonrpc") == "2.0"
            and "method" not in item
            and ("result" in item or "error" in item)
        ):
            self.server.events.agent_reply(self, item)
            return None
        if (
            not isinstance(item, dict)
            or item.get("jsonrpc") != "2.0"
            or not isinstance(item.get("method"), str)
            or type(item.get("id")) not in (int, str, type(None))
        ):
            return error(-32600, "Invalid request")
        number = item.get("id")
        try:
            args = item.get("params", {})
            require(isinstance(args, dict))
            result = self.call(item["method"], args)
            reply = {"jsonrpc": "2.0", "id": number, "result": result}
        except Failure as exc:
            reply = error(-32602 if exc.status == 400 else exc.status, exc.message, number)
        except (ValueError, TypeError, OverflowError):
            reply = error(-32602, "Invalid parameters", number)
        except (OSError, RuntimeError, KeyError, sqlite3.Error):
            reply = error(-32603, "Check printer before retrying", number)
        return reply if "id" in item else None

    def query(self, fields):
        return self.server.invoke(
            "GET",
            "/printer/objects/query",
            fields,
            studio=self.studio_incidents is not None,
            caller=self if self.picker else None,
        )

    def call(self, method, args):
        if self.picker and method == "printer.gcode.script":
            self.picker.pending = None
        if self.token:
            self.server.accounts.identify(self.token)
        if self.live and method == "server.connection.identify":
            require(
                all(
                    isinstance(args.get(k), str) and args[k]
                    for k in ("client_name", "version", "type", "url")
                )
            )
            if self.identified:
                raise Failure(409, "Already identified")
            kind = args["type"].lower()
            require(kind in ("web", "mobile", "desktop", "display", "bot", "agent", "other"))
            if (
                not self.authorized
                and "api_key" not in args
                and "access_token" in args
                and self.server.accounts
            ):
                self.server.accounts.identify(args["access_token"])
                self.token = args["access_token"]
            elif not self.authorized or "api_key" in args:
                key = args.get("api_key")
                if not isinstance(key, str) or not hmac.compare_digest(
                    key.encode(), self.server.key.encode()
                ):
                    raise Failure(401, "API key required")
                self.admin = True
            if kind == "agent":
                if not self.server.control:
                    raise Failure(403, "Read-only bridge")
                self.server.events.register_agent(self, args)
            self.authorized = self.identified = True
            if kind == "desktop" and args["client_name"].lower() == "qidistudio":
                # Send the first available sample even without a machine.proc_stats request.
                self.stats_sample = {}
                self.studio_incidents = {}
            self.fluidd = kind == "web" and args["client_name"].lower() in (
                "qidi tech",
                "fluidd",
            )
            if (
                self.fluidd
                and args["client_name"].lower() == "qidi tech"
                and self.server.job_mapping
                and self.server.catalog
                and self.server.mode() == "start-auto"
            ):
                self.picker = FluiddBox(self.server)
            return {"connection_id": self.identity}
        if not self.authorized:
            raise Failure(401, "API key required")
        if self.live and method in (
            "connection.send_event",
            "printer.connection.send_event_to_all",
        ):
            return self.server.events.agent_event(
                self, args, method == "printer.connection.send_event_to_all"
            )
        if self.live and method == "server.websocket.id":
            return {"websocket_id": self.identity}
        if self.live and method == "printer.objects.subscribe":
            fields = select_fields(args)
            if fields:
                initial = self.query(fields)
            else:
                initial = {"eventtime": self.server.snapshot()["eventtime"], "status": {}}
            self.flush_at = None
            self.subscription = fields
            self.generation = self.server.events.generation
            self.previous = initial["status"]
            return initial
        if method == "printer.objects.query":
            return self.query(select_fields(args))
        elif method == "server.files.delete_file":
            require(
                set(args) == {"path"}
                and isinstance(args["path"], str)
                and args["path"].startswith(("gcodes/", "timelapse/", "config/"))
            )
            return self.server.invoke("DELETE", "/server/files/" + quote(args["path"]), {})
        elif method == "server.job_queue.delete_job" and isinstance(args.get("job_ids"), list):
            require(
                all(isinstance(ticket, str) and "," not in ticket for ticket in args["job_ids"])
            )
            args = dict(args, job_ids=",".join(args["job_ids"]))
        if method in READ or method in CONTROL:
            verb, path = ("GET" if method in READ else "POST"), "/" + method.replace(".", "/")
        elif method in SPECIAL:
            verb, path = SPECIAL[method]
        else:
            raise Failure(-32601, "Method not found")
        if not method.startswith(("machine.device_power.", "machine.wled.")) and method not in (
            *MQTT_CONTROL,
            "access.get_user",
            "access.post_user",
            "access.delete_user",
            "access.users.list",
            "access.user.password",
            "access.user.password_by_name",
            "server.extensions.request",
            "server.announcements.update",
            "server.announcements.dismiss",
            "server.announcements.post_feed",
            "server.announcements.delete_feed",
            "server.job_queue.post_job",
            "printer.print.start",
            "printer.multi_color_controller.set_filament_info",
            "server.files.zip",
            "server.files.delete_batch_file",
            "server.webcams.post_item",
            "server.database.post_backup",
            "server.database.delete_backup",
            "server.database.restore",
            "server.database.get_item",
            "server.database.post_item",
            "server.database.delete_item",
            "server.database.config.select",
            "server.database.config.update",
            "server.database.config.update_batch",
        ):
            require(all(type(value) in (str, int, float, bool) for value in args.values()))
            args = {k: str(v).lower() if type(v) is bool else str(v) for k, v in args.items()}
        # Fluidd can send Save As and Remove default in adjacent frames.
        # Keep profile edits synchronous, and retain the original on a failed save.
        saving = False
        if self.live and method == "printer.gcode.script":
            instruction = args.get("script", "").strip().upper().partition("=")[0]
            saving = instruction.split() == ["BED_MESH_PROFILE", "SAVE"]
            if saving:
                self.failed_mesh_save = True
            elif self.failed_mesh_save and instruction.split() == ["BED_MESH_PROFILE", "REMOVE"]:
                raise Failure(409, "Profile save failed. Check the existing mesh before removal.")
        if self.fluidd and method == "printer.print.start":
            try:
                return self.server.invoke(verb, path, args, caller=self)
            finally:
                if self.picker:
                    self.picker.pending = None
        if (
            method in MAINTENANCE
            or (self.dashboard_login and method == "machine.system_info")
            or (self.picker and method in ("printer.objects.list", "printer.gcode.script"))
            or method.startswith(("machine.usb.", "access."))
            or (self.live and method == "server.extensions.request")
        ):
            return self.server.invoke(verb, path, args, caller=self)
        result = self.server.invoke(verb, path, args)
        if (
            self.picker
            and method == "server.files.get_directory"
            and args.get("extended") == "true"
        ):
            root = args.get("path", args.get("root", "gcodes")).rstrip("/")
            if root == "gcodes" or root.startswith("gcodes/"):
                for i, item in enumerate(result["files"]):
                    name = (root[6:].strip("/") + "/" + item["filename"]).lstrip("/")
                    result["files"][i] = self.picker.describe(name, item)
        if self.picker and method == "server.files.metadata" and "plateindex" not in args:
            return self.picker.describe(args["filename"], result)
        if self.fluidd and method == "server.history.list":
            return dict(
                result, jobs=[self.server.history.fluidd_job(job) for job in result["jobs"]]
            )
        if self.fluidd and method == "server.history.get_job":
            return dict(result, job=self.server.history.fluidd_job(result["job"]))
        if saving:
            self.failed_mesh_save = False
        if self.live and method == "server.sensors.list":
            self.sensor_sample = {
                name: entry["values"] for name, entry in result["sensors"].items()
            }
        if self.live and method == "machine.proc_stats":
            self.stats_sample = result["moonraker_stats"][-1]
        if self.live and method == "server.mqtt.mqtt_status":
            self.services["mqtt"] = {"status": result["mqtt_status"]}
        if self.live and method == "machine.timelapse.get_settings":
            self.services["timelapse"] = {"enabled": result["enabled"]}
        return result

    def notifications(self):
        # Expand each transfer after coalescing, so both views share one queue slot.
        for event in self.server.events.pending(self):
            if self.fluidd and event["method"] == "notify_history_changed":
                detail = event["params"][0]
                job = self.server.history.fluidd_job(detail["job"])
                event = dict(event, params=[dict(detail, job=job)])
            yield event
            if event["method"] != "notify_slice_download_print":
                continue
            transfer = event["params"][0]
            state = transfer["jobState"]
            if state == "failed":
                cause = transfer["failCause"]
                data = {"jobState": "ERROR", "progress": cause, "failCause": cause}
            else:
                data = {"jobState": state, "progress": transfer["progress"].partition("_")[2]}
            yield {
                "jsonrpc": "2.0",
                "method": "notify_cloud_job_state",
                "params": [{"data": data}],
            }

        if self.authorized and self.studio_incidents is not None:
            for data in self.server.announcements.studio_changes(self.studio_incidents):
                yield {
                    "jsonrpc": "2.0",
                    "method": "notify_agent_event",
                    "params": [{"agent": "plus4", "event": "error", "data": data}],
                }

    def service_update(self):
        """Track service changes separately from Klipper object subscriptions."""
        if not self.services or not self.authorized:
            return None
        changes = {}
        for name, previous in self.services.items():
            if name == "mqtt":
                broker = self.server.broker
                current = {"status": "online" if broker and broker.online else "offline"}
            else:
                current = {"enabled": self.server.recorder.settings["enabled"]}
            if previous != current:
                changes[name] = current
        if changes:
            self.services.update(changes)
            return {
                "jsonrpc": "2.0",
                "method": "notify_moonraker_status_update",
                "params": [changes, time.monotonic()],
            }
        return None

    def sensor_update(self):
        if self.sensor_sample is None or not self.authorized:
            return None
        current = self.server.temperatures.sensor_values()
        changes = {name: v for name, v in current.items() if v != self.sensor_sample.get(name)}
        # Omission means unchanged. Clear each lost field exactly once,
        # including when an entire probe drops out of the current snapshot.
        for name, previous in self.sensor_sample.items():
            missing = previous.keys() - current.get(name, {}).keys()
            if missing:
                changes[name] = {**current.get(name, {}), **dict.fromkeys(missing)}
        self.sensor_sample = current
        if changes:
            return {"jsonrpc": "2.0", "method": "notify_sensor_update", "params": [changes]}
        return None

    def stats_update(self):
        if self.stats_sample is None or not self.authorized:
            return None
        stats = self.server.host.stats(self.server.events.count(), live=True)
        sample = stats["moonraker_stats"]
        if sample is self.stats_sample:
            return None
        self.stats_sample = sample
        stats["mqtt_state"] = {
            "mqtt_status": "online"
            if self.server.broker and self.server.broker.online
            else "offline"
        }
        stats["timelapse"] = (
            self.server.recorder.settings if self.server.recorder else {"enabled": False}
        )
        values = self.server.client_settings.copy()
        view = self.server.config_view
        if view:
            diameter = view.public["settings"].get("extruder", {}).get("nozzle_diameter")
            if diameter and 0 < diameter <= 2:
                values["nozzle.diameter"] = str(diameter)
        stats["config_items"] = values
        return {"jsonrpc": "2.0", "method": "notify_proc_stat_update", "params": [stats]}

    def update(self):
        if not self.authorized or not self.subscription:
            return None
        generation = self.server.events.generation
        try:
            result = self.query(self.subscription)
        except KlippyUnavailable:
            # Keep the transport alive. Only poll the already bound instance.
            self.flush_at = None
            return None
        if generation != self.server.events.generation:
            return None
        if self.generation != generation:
            self.generation = generation
            self.previous = {}
        changes = {}
        for name, values in result["status"].items():
            before = self.previous.get(name, {})
            changed = {k: v for k, v in values.items() if k not in before or v != before[k]}
            if changed:
                changes[name] = changed
        self.previous = result["status"]
        # Fluidd 1.30.4 publishes its accumulated changes only on a later
        # event at least one second after the first. Flush quiet transitions.
        if changes and self.fluidd:
            self.flush_at = result["eventtime"] + 1
        flush = self.flush_at is not None and result["eventtime"] >= self.flush_at
        if flush:
            self.flush_at = None
        if changes or flush:
            return {
                "jsonrpc": "2.0",
                "method": "notify_status_update",
                "params": [changes, result["eventtime"]],
            }
        return None


def websocket(handler, authorized, *, admin=False, token=None, dashboard_login=False):
    """Upgrade a loopback connection. Websockets is optional for HTTP hosts."""
    import select
    from concurrent.futures import ThreadPoolExecutor

    try:
        from websockets.frames import Opcode
        from websockets.server import ServerProtocol
    except ImportError as exc:
        raise Failure(503, "Install the optional WebSocket dependency") from exc

    server = handler.server
    client = None
    upgraded = False
    if not server.sockets.acquire(False):
        raise Failure(503, "Too many live sessions")
    worker = ThreadPoolExecutor(max_workers=1)
    pending = None

    def start(payload):
        # Keep the WebSocket available for status and cancellation during
        # a Box operation, home or calibration. Never enqueue a second operation.
        nonlocal pending
        receiver = client
        if client.picker and payload["method"] == "printer.print.start":
            # Detach before scheduling. A later frame can neither change this
            # start nor reuse a selection rejected while the worker was busy.
            receiver = copy.copy(client)
            receiver.picker = copy.copy(client.picker)
            client.picker.pending = None
        if pending is not None:
            if "id" in payload:
                return error(409, "Operation in progress", payload.get("id"))
            return None
        pending = worker.submit(receiver.respond, payload)
        return None

    try:
        # Give the protocol parser the original upgrade headers. Exclude
        # credentials and unrelated HTTP headers from the handshake.
        handshake = bytearray(handler.raw_requestline)
        for key, value in handler.headers.raw_items():
            if key.lower() in (
                "connection",
                "host",
                "upgrade",
                "sec-websocket-key",
                "sec-websocket-version",
            ):
                handshake.extend(f"{key}: {value}\r\n".encode("latin1"))
        protocol = ServerProtocol(max_size=LIMIT)
        protocol.receive_data(bytes(handshake) + b"\r\n")
        requests = protocol.events_received()
        if len(requests) != 1:
            raise Failure(400, "Invalid WebSocket handshake")
        response = protocol.accept(requests[0])
        protocol.send_response(response)
        for data in protocol.data_to_send():
            handler.wfile.write(data)
        if response.status_code != 101:
            return

        upgraded = True
        client = Session(
            server,
            live=True,
            authorized=authorized,
            admin=admin,
            token=token,
            dashboard_login=dashboard_login,
        )
        server.events.connect(client)
        deadline = time.monotonic() + 10
        refresh = time.monotonic() + 0.5
        message = bytearray()
        while not server.closing.is_set():
            now = time.monotonic()
            if client.token:
                server.accounts.identify(client.token)
            if not client.authorized and now >= deadline:
                protocol.send_close(1008, "Authentication required")
                break
            if pending is not None and pending.done():
                reply = pending.result()
                pending = None
                if reply is not None:
                    protocol.send_text(json.dumps(reply, allow_nan=False).encode())
            if now >= refresh:
                refresh = now + 0.5
                # Queue any lifecycle edge from this sample before its object update.
                update = client.update()
                for notice in client.notifications():
                    protocol.send_text(json.dumps(notice, allow_nan=False).encode())
                if client.generation != server.events.generation:
                    update = None
                for event in (
                    update,
                    client.stats_update(),
                    client.service_update(),
                    client.sensor_update(),
                ):
                    if event:
                        protocol.send_text(json.dumps(event, allow_nan=False).encode())
            for data in protocol.data_to_send():
                if not data:
                    return
                handler.wfile.write(data)
            delay = max(0, refresh - time.monotonic())
            ready, _, _ = select.select(
                [handler.connection], [], [], min(0.05, delay) if pending else delay
            )
            if not ready:
                continue
            incoming = handler.rfile.read1(16384)
            if not incoming:
                return
            protocol.receive_data(incoming)
            for frame in protocol.events_received():
                if frame.opcode == Opcode.BINARY:
                    protocol.send_close(1003, "Text messages required")
                    break
                if frame.opcode not in (Opcode.TEXT, Opcode.CONT):
                    continue
                message.extend(frame.data)
                if frame.fin:
                    reply = client.message(message.decode("utf-8"), submit=start)
                    message.clear()
                    if reply is not None:
                        protocol.send_text(json.dumps(reply, allow_nan=False).encode())
            if protocol.close_sent is not None or protocol.parser_exc is not None:
                break
        for data in protocol.data_to_send():
            if data:
                handler.wfile.write(data)
    except (Failure, OSError, ValueError, RuntimeError, KeyError, sqlite3.Error):
        if not upgraded:
            raise
        # Once upgraded, never append an HTTP error or retry a command.
    finally:
        if client is not None:
            server.events.disconnect(client)
        worker.shutdown()
        server.sockets.release()
