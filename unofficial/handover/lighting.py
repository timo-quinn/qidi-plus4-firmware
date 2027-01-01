"""Optional Moonraker lighting interfaces for a commissioned bridge."""

import contextlib
import http.client
import json
import re
import ssl
import threading
import time

if __package__:
    from . import cloud
    from .job_library import Failure
else:
    import cloud
    from job_library import Failure


def check(valid):
    if not valid:
        raise Failure(400, "Invalid lighting request")


def level(value, low=-1, high=255):
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,3}", value):
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise ValueError
    return value


def command(action, params):
    check(action in ("on", "off", "toggle", "control"))
    settings = {"on": {"on": True, "off": False, "toggle": "t", "control": True}[action]}
    options = {}
    for key, field in (
        ("preset", "ps"),
        ("brightness", "bri"),
        ("speed", "sx"),
        ("intensity", "ix"),
    ):
        number = level(params.get(key, -1), high=250 if key == "preset" else 255)
        if number == -1:
            continue
        check(action in ("on", "control"))
        if field in ("sx", "ix"):
            options[field] = number
        else:
            check(number > 0)
            settings[field] = number
    if options:
        settings["seg"] = [{"id": 0, **options}]
    return settings


class Lights:
    def __init__(self, server, strips, ca):
        self.server = server
        self.strips = {}
        self.lock = threading.Lock()
        for rule in strips:
            name, _, url = rule.partition("=")
            if (
                not re.fullmatch("[A-Za-z0-9_-]{1,48}", name)
                or name in self.strips
                or len(self.strips) >= 4
            ):
                raise ValueError("Expected up to four unique WLED strip names")
            self.strips[name] = cloud.origin(url)
        if ca and not strips:
            raise ValueError("WLED CA requires a strip")
        self.tls = ssl.create_default_context(cafile=str(ca) if ca else None) if strips else None

    def request(self, method, path, args):
        if method not in ("GET", "POST"):
            raise Failure(404, "Unsupported lighting request")
        if method == "POST" and not self.server.control:
            raise Failure(403, "Read-only bridge")
        if not self.lock.acquire(False):
            raise Failure(409, "Lighting request in progress")
        try:
            if path.startswith("/machine/device_power/"):
                return self.power(method, path[len("/machine/device_power/") :], args)
            return self.wled(method, path[len("/machine/wled/") :], args)
        finally:
            self.lock.release()

    def power(self, method, operation, args):
        if operation == "devices":
            check(method == "GET" and not args)
            return {
                "devices": [self.info(self.light_status())] if self.server.power_caselight else []
            }
        if operation == "device":
            check(set(args) == ({"device"} if method == "GET" else {"device", "action"}))
            if args["device"] != "caselight" or not self.server.power_caselight:
                raise Failure(404, "Unknown power device")
            action = args.get("action", "status")
            check(method == "GET" or action in ("on", "off", "toggle"))
            return {"caselight": self.light(action)}
        check(
            operation in (("status",) if method == "GET" else ("on", "off")) and 0 < len(args) <= 32
        )
        return {
            name: self.light(operation)
            if name == "caselight" and self.server.power_caselight
            else "device_not_found"
            for name in args
        }

    def info(self, status):
        return {
            "device": "caselight",
            "type": "klipper_device",
            "status": status,
            "locked_while_printing": False,
        }

    def light_status(self):
        value = self.server.snapshot()["status"]["output_pin caselight"]["value"]
        if type(value) not in (int, float) or value not in (0, 1):
            raise Failure(503, "Check case light state")
        return "on" if value else "off"

    def light(self, action):
        if action != "status" and not self.server.manual_controls:
            raise Failure(403, "Case light control disabled")
        state = self.light_status()
        if action == "status" or action == state:
            return state
        target = "off" if state == "on" else "on"
        script = "SET_PIN PIN=caselight VALUE=" + ("1" if target == "on" else "0")
        self.server.invoke("POST", "/printer/gcode/script", {"script": script})
        deadline = time.monotonic() + 0.5
        while self.light_status() != target:
            if time.monotonic() >= deadline:
                raise Failure(503, "Case light state unconfirmed")
            time.sleep(0.05)
        self.server.events.publish("notify_power_changed", self.info(target))
        return target

    def wled(self, method, operation, args):
        if operation == "strips":
            check(method == "GET" and not args)
            return {"strips": {name: self.strip(name) for name in self.strips}}
        if operation == "strip":
            name = args.get("strip")
            check(isinstance(name, str))
            if name not in self.strips:
                raise Failure(404, "Unknown WLED strip")
            if method == "GET":
                check(set(args) == {"strip"})
                return {name: self.strip(name)}
            check(set(args) <= {"strip", "action", "preset", "brightness", "speed", "intensity"})
            return {name: self.strip(name, command(args.get("action"), args))}
        check(
            operation in (("status",) if method == "GET" else ("on", "off", "toggle"))
            and 0 < len(args) <= 32
        )
        update = command(operation, {}) if method == "POST" else None
        return {
            name: self.strip(name, update) if name in self.strips else {"error": "strip_not_found"}
            for name in args
        }

    def transfer(self, origin, update):
        with contextlib.closing(
            http.client.HTTPSConnection(origin.hostname, origin.port, context=self.tls, timeout=3)
        ) as conn:
            if update:
                conn.request(
                    "POST", "/json/state", json.dumps(update), {"Content-Type": "application/json"}
                )
            else:
                conn.request("GET", "/json")
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError
                raw = response.read(65537)
                if response.length or len(raw) > 65536:
                    raise ValueError
                result = json.loads(raw.decode("utf8"))
                if (
                    not isinstance(result, dict)
                    or result.get("success") is False
                    or result.get("error")
                ):
                    raise ValueError
                return result

    def strip(self, name, update=None):
        origin = self.strips[name]
        try:
            if update:
                self.transfer(origin, update)
            data = self.transfer(origin, None)
            state = data["state"]
            if type(state["on"]) is not bool:
                raise ValueError
            first = state["seg"][0]
            return {
                "strip": name,
                "status": "on" if state["on"] else "off",
                "chain_count": level(data["info"]["leds"]["count"], 1, 65535),
                "brightness": level(state["bri"], 0),
                "preset": level(state.get("ps", -1)),
                "intensity": level(first["ix"], 0),
                "speed": level(first["sx"], 0),
                "error": None,
            }
        except (
            KeyError,
            ValueError,
            TypeError,
            IndexError,
            RecursionError,
            AttributeError,
            OSError,
            http.client.HTTPException,
        ):
            raise Failure(502, "Check WLED device status before retrying") from None
