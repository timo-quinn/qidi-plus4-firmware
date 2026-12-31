"""Only typed panel events go to a dedicated local Klippy endpoint."""

import json
import re
import socket
from time import monotonic

from .plus4_panel import FANS, HEATER_OFF, valid_factor
from .status import HEATERS, passive_chamber


def _paired(panel):
    return (
        isinstance(panel, dict)
        and panel.get("profile") == "2.1.3"
        and type(panel.get("job")) is int
        and panel["job"] >= 0
        and isinstance(panel.get("instance"), str)
        and re.fullmatch("[a-f0-9]{32}", panel["instance"]) is not None
    )


def follow_job(previous, page, status):
    """Allow one page transition between consecutive paired status samples."""
    panel = status.get("plus4_panel")
    if not _paired(previous) or not _paired(panel) or previous["instance"] != panel["instance"]:
        return None

    def obj(name):
        data = status.get(name)
        return data if isinstance(data, dict) else {}

    state = obj("print_stats").get("state")
    active = obj("virtual_sdcard").get("is_active")
    if obj("pause_resume").get("is_paused") is not False:
        return None
    if (
        page == 3
        and previous["job"] == 0
        and panel["job"] > 0
        and state == "printing"
        and active is True
        and obj("plus4_job").get("checked") is True
        and obj("plus4_job").get("ok") is True
    ):
        return 17
    if (
        page in (17, 53)
        and previous["job"] > 0
        and panel["job"] == 0
        and state in ("complete", "cancelled")
        and active is False
    ):
        return 3
    return None


def proposal(events, page, previous, status, stamp, *, dialog=False):
    """One deliberate gesture between confirmations, with matching job identity."""
    if not previous or len(events) not in (1, 2):
        return None
    event = events[0]
    if len(events) == 2 and (event.get("kind") != "touch" or events[1] != dict(event, type_id=0)):
        return None
    opening = (
        page in (17, 53) and event.get("page") == 17 and event.get("intent") == "cancel.dialog"
    )
    if not opening and page != event.get("page"):
        return None
    panel = status.get("plus4_panel")
    if not _paired(panel) or previous != panel:
        return None
    job, instance = panel["job"], panel["instance"]

    def obj(name):
        data = status.get(name)
        return data if isinstance(data, dict) else {}

    intent = event.get("intent")
    if event["kind"] == "touch" and event["type_id"] == 1:
        if job > 0 and (opening or (dialog and page == 53 and intent == "cancel.confirm")):
            state = obj("print_stats").get("state")
            if (
                state not in ("printing", "paused")
                or obj("pause_resume").get("is_paused") is not (state == "paused")
                or obj("virtual_sdcard").get("is_active") is not (state == "printing")
            ):
                return None
            action, value = ("cancel.dialog" if opening else "cancel"), 1
        elif (
            page == 3
            and intent == "control.open"
            and not job
            and obj("print_stats").get("state") in ("standby", "complete", "cancelled")
            and obj("pause_resume").get("is_paused") is False
            and obj("virtual_sdcard").get("is_active") is False
        ):
            action, value = "navigate", 35
        elif page in (35, 53) and intent == "main.open":
            action, value = "navigate", 17 if job else 3
        elif intent == "light.toggle" and page in (3, 17):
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
        and job == 0
        and obj("print_stats").get("state") in ("standby", "complete", "cancelled")
        and obj("pause_resume").get("is_paused") is False
        and obj("virtual_sdcard").get("is_active") is False
    ):
        action, value = intent, event["value"]
        if page == 35:
            if action in HEATER_OFF:
                target = obj(HEATER_OFF[action][0]).get("target")
                if value != 0 or type(target) not in (int, float) or not 0 < target <= 999:
                    return None
            elif (
                action not in FANS
                or not 0 <= value <= 100
                or not all(
                    type(obj(k).get("target")) in (int, float) and obj(k)["target"] == 0
                    for k in (HEATERS[:2] if passive_chamber(status) else HEATERS)
                )
            ):
                return None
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
