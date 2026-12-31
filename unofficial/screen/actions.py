"""Only typed panel events go to a dedicated local Klippy endpoint."""

import json
import re
import socket
from time import monotonic

from .plus4_panel import FANS, valid_factor
from .status import HEATERS, passive_chamber


def proposal(events, page, previous, status, stamp):
    """One deliberate gesture between confirmations, with matching job identity."""
    if not previous or len(events) not in (1, 2):
        return None
    event = events[0]
    if len(events) == 2 and (event.get("kind") != "touch" or events[1] != dict(event, type_id=0)):
        return None
    if page != event.get("page"):
        return None
    panel = status.get("plus4_panel")
    if not isinstance(panel, dict) or panel.get("profile") != "2.1.3" or previous != panel:
        return None
    job = panel.get("job")
    instance = panel.get("instance")
    if (
        type(job) is not int
        or job < 0
        or not isinstance(instance, str)
        or not re.fullmatch("[a-f0-9]{32}", instance)
    ):
        return None

    def obj(name):
        data = status.get(name)
        return data if isinstance(data, dict) else {}

    intent = event.get("intent")
    if event["kind"] == "touch" and event["type_id"] == 1:
        if intent == "light.toggle" and page in (3, 17):
            light = obj("output_pin caselight").get("value")
            if type(light) not in (int, float) or light not in (0, 1):
                return None
            action, value = "light", 1 - int(light)
        elif (
            intent == "print.pause_resume"
            and page == 17
            and job > 0
            and obj("print_stats").get("state") == "printing"
            and obj("pause_resume").get("is_paused") is False
            and obj("virtual_sdcard").get("is_active") is True
        ):
            action, value = "pause", 1
        else:
            return None
    elif (
        event["kind"] == "setting"
        and page == 17
        and valid_factor(intent, event["value"])
        and job > 0
        and obj("print_stats").get("state") == "printing"
        and obj("pause_resume").get("is_paused") is False
        and obj("virtual_sdcard").get("is_active") is True
        and obj("plus4_job").get("checked") is True
        and obj("plus4_job").get("ok") is True
        and obj("gcode_macro M600").get("pending") is False
        and ("plus4_box_guard" not in status or obj("plus4_box_guard").get("latched") is False)
    ) or (
        event["kind"] == "setting"
        and page == 35
        and intent in FANS
        and 0 <= event["value"] <= 100
        and obj("print_stats").get("state") in ("standby", "complete", "cancelled")
        and obj("pause_resume").get("is_paused") is False
        and obj("virtual_sdcard").get("is_active") is False
        and all(
            type(obj(k).get("target")) in (int, float) and obj(k)["target"] == 0
            for k in (HEATERS[:2] if passive_chamber(status) else HEATERS)
        )
    ):
        action, value = intent, event["value"]
    else:
        return None
    return {"action": action, "value": value, "sample": stamp, "job": job, "instance": instance}


def send(path, event):
    # No HTTP fallback or retry. A missing reply cannot prove non-delivery.
    data = {"id": 1, "method": "plus4/panel", "params": {"event": event}}
    deadline = monotonic() + 2.0
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(1.0)
        conn.connect(str(path))
        conn.sendall(json.dumps(data, allow_nan=False).encode() + b"\x03")
        reply = bytearray()
        while b"\x03" not in reply:
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError("Panel acknowledgement timed out")
            conn.settimeout(left)
            part = conn.recv(1024)
            if not part or len(reply) + len(part) > 4096:
                raise ValueError("Missing or oversized panel acknowledgement")
            reply.extend(part)
    if (
        reply.count(b"\x03") != 1
        or reply[-1] != 3
        or json.loads(reply[:-1]) != {"id": 1, "result": {"accepted": True}}
    ):
        raise ValueError("Klipper did not confirm the panel action")
