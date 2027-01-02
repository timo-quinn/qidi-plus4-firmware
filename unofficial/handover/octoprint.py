"""OctoPrint HTTP representations for the authenticated local slicer bridge."""

import math
from urllib.parse import quote, unquote

if __package__:
    from .job_library import Failure, relative
else:
    from job_library import Failure, relative

COMPAT_VERSION = "1.5.0"
RESOURCE = "/api/files/moonraker/"
PROBES = {
    "/api/version",
    "/api/server",
    "/api/currentuser",
    "/api/printerprofiles",
    "/api/printer",
    "/api/job",
    "/api/settings",
}


def require(condition):
    if not condition:
        raise Failure(400, "Invalid OctoPrint request")


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def printer_state(status):
    state = status["webhooks"]["state"]
    if state != "ready":
        return "Offline" if state in ("startup", "disconnected") else "Error"
    return {
        "standby": "Operational",
        "complete": "Operational",
        "printing": "Printing",
        "paused": "Paused",
    }.get(status["print_stats"]["state"], "Error")


def printer(status, state):
    temps = {}
    for name, key in (("heater_bed", "bed"), ("extruder", "tool0")):
        heater = status.get(name, {})
        if number(heater.get("temperature")) and number(heater.get("target")):
            temps[key] = {
                "actual": round(heater["temperature"], 2),
                "target": heater["target"],
                "offset": 0,
            }
    unavailable = state in ("Offline", "Error")
    flags = {
        "operational": not unavailable,
        "closedOrError": unavailable,
        "paused": state == "Paused",
        "ready": state == "Operational",
        "printing": state == "Printing",
        "error": state == "Error",
        "pausing": False,
        "cancelling": False,
    }
    return {"temperature": temps, "state": {"text": state, "flags": flags}}


def job(status, state):
    stats = status["print_stats"]
    sd = status.get("virtual_sdcard", {})
    progress = {
        "completion": None,
        "filepos": None,
        "printTime": None,
        "printTimeLeft": None,
        "printTimeOrigin": None,
    }
    if state in ("Printing", "Paused"):
        fraction = sd.get("progress")
        if number(fraction) and 0 <= fraction <= 1:
            progress["completion"] = 100 * fraction
        if type(sd.get("file_position")) is int and sd["file_position"] >= 0:
            progress["filepos"] = sd["file_position"]
        if number(stats.get("print_duration")) and stats["print_duration"] >= 0:
            progress["printTime"] = int(stats["print_duration"])
    return {
        "state": state,
        "progress": progress,
        "job": {
            "file": {"name": None},
            "user": None,
            "filament": {"length": None},
            "estimatedPrintTime": None,
        },
    }


def probe(server, path, params, version):
    if path == "/api/login":
        require(not params or set(params) == {"passive"} and params["passive"] is True)
    else:
        require(not params)
    status = server.snapshot()["status"]
    if path == "/api/version":
        return {"api": "0.1", "server": COMPAT_VERSION, "text": f"OctoPrint (Moonraker {version})"}
    if path == "/api/server":
        return {
            "server": COMPAT_VERSION,
            "safemode": None if status["webhooks"]["state"] == "ready" else "settings",
        }
    if path in ("/api/login", "/api/currentuser"):
        return {
            "_is_external_client": False,
            "_login_mechanism": "apikey",
            "active": True,
            "name": "_api",
            "user": True,
            "apikey": None,
            "admin": False,
            "permissions": [],
            "groups": ["users"],
        }
    if path == "/api/settings":
        return {
            "plugins": {},
            "feature": {"sdSupport": False, "temperatureGraph": False},
            "webcam": {
                "flipH": False,
                "flipV": False,
                "rotate90": False,
                "streamUrl": "/webcam/?action=stream",
                "webcamEnabled": bool(server.camera),
            },
        }
    if path == "/api/printerprofiles":
        return {
            "profiles": {
                "_default": {
                    "id": "_default",
                    "name": "Plus4",
                    "color": "default",
                    "model": "Plus4",
                    "default": True,
                    "current": True,
                    "heatedBed": bool(status.get("heater_bed")),
                    "heatedChamber": bool(status.get("heater_generic chamber")),
                    "axes": {
                        axis: {"speed": 300 if axis == "e" else 6000, "inverted": False}
                        for axis in "xyze"
                    },
                }
            }
        }
    state = printer_state(status)
    return printer(status, state) if path == "/api/printer" else job(status, state)


def uploaded(change, download):
    path = change["item"]["path"]
    refs = {"resource": RESOURCE + "gcodes/" + quote(path), "download": download + quote(path)}
    return {
        **change,
        "done": True,
        "files": {
            "local": {"name": path.split("/")[-1], "origin": "local", "path": path, "refs": refs}
        },
    }


def control(server, path, params):
    if not server.control:
        raise Failure(403, "Read-only bridge")
    if path == "/api/printer/command":
        commands = params.get("commands")
        require(
            set(params) == {"commands"}
            and isinstance(commands, list)
            and len(commands) == 1
            and isinstance(commands[0], str)
        )
        server.invoke("POST", "/printer/gcode/script", {"script": commands[0]})
    else:
        require(
            set(params) <= {"command", "print", "uid", "need_extract", "plateindex"}
            and params.get("command") == "select"
            and params.get("uid", "native") == "native"
            and type(params.get("print", False)) is bool
            and type(params.get("need_extract", True)) is bool
        )
        name = relative(unquote(path[len(RESOURCE) :], errors="strict"))
        selection = {"filename": name}
        if "plateindex" in params:
            selection["plateindex"] = params["plateindex"]
        if params.get("print"):
            selection["need_extract"] = params.get("need_extract", True)
            server.invoke("POST", "/printer/print/start", selection)
        else:
            server.invoke("GET", "/server/files/metadata", selection)
    return {}
