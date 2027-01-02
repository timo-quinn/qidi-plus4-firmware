"""Publish Plus4 status through an explicitly provisioned TLS broker."""

import argparse
import json
import os
import re
import signal
import ssl
import stat
import sys
import threading
import time
from pathlib import Path

if __package__:
    from . import printctl, reporting
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import printctl
    import reporting

REQUIRED = {
    "host",
    "port",
    "client_id",
    "serial",
    "version",
    "ver",
    "shard",
    "user",
    "bound",
    "username",
    "password",
    "mapping",
}
FOCUS = {"focus.start", "focus.renew", "focus.full"}


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate key")
    return obj


def validate(record):
    if not isinstance(record, dict) or not REQUIRED <= record.keys() <= REQUIRED | {
        "ca",
        "focus_topic",
        "panel_alias",
    }:
        raise ValueError("Invalid report profile")
    for k, v in record.items():
        if k not in ("port", "bound", "mapping", "user") and (
            not isinstance(v, str) or not v or len(v) > 4096 or "\0" in v
        ):
            raise ValueError("Missing report parameter")
    if (
        not re.fullmatch("[a-zA-Z0-9.-]{1,253}", record["host"])
        or (
            "panel_alias" in record
            and not re.fullmatch("[a-zA-Z0-9 ._-]{1,24}", record["panel_alias"])
        )
        or type(record["port"]) is not int
        or not 1 <= record["port"] <= 65535
        or type(record["bound"]) is not bool
        or not isinstance(record["user"], str)
        or ("ca" in record and not Path(record["ca"]).is_absolute())
    ):
        raise ValueError("Invalid broker settings")
    reporting.route("up/", record["shard"])
    user = reporting.route("u/", record["user"])
    if "focus_topic" in record and (
        not user
        or not record["bound"]
        or not re.fullmatch(r"d/[A-Za-z0-9_-]{1,128}", record["focus_topic"])
    ):
        raise ValueError("Invalid focus subscription")
    mapping = record["mapping"]
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("Missing work states")
    for pair in mapping.values():
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or pair[0] not in ("jobState", "summary", "klipper")
            or type(pair[1]) not in (str, int)
        ):
            raise ValueError("Invalid work state")
    return record


def revocation(path):
    path = Path(path)
    return path.with_name(path.name + ".unbound")


def read(path):
    marker = revocation(path)
    try:
        marker.lstat()
    except FileNotFoundError:
        return validate(private_json(path))
    raise ValueError("Broker binding unavailable. Check the .unbound marker")


def private_json(path):
    with open(
        path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    ) as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 32768
        ):
            raise ValueError("Expected private broker profile")
        return json.loads(source.read(32769), object_pairs_hook=unique)


def sample(work=printctl.WORK, *, studio_box_status=False, local_plate=None):
    fields = {
        name: list(keys)
        for name, keys in reporting.PUBLIC.items()
        if name not in reporting.BOX_FIELDS
    }
    fields["plus4_box box1"].append("lane_changes")
    if studio_box_status:
        # Distinguish supervised path releases from unexpected trips locally.
        # The reason remains outside the public field selection.
        fields["plus4_box_guard"].append("reason")
    # The job route uses the supplied ID, never the local filename. Keep
    # this identifier out of the user-selectable focus fields.
    fields["print_stats"].append("uid")
    # Use the SD name only as a private lookup key in the integrated bridge.
    if local_plate is not None:
        fields["print_stats"].append("filename")
    fields["print_stats"].remove("plateindex")
    del fields["fan_generic cooling_fan"]
    fields["plus4_handover"] = ["instance", "job_uid", "slot", "box_activity"]
    report = printctl.request(work, "objects/query", objects=fields, timeout=3)
    status = report["status"].copy()
    if "fan" in status:
        status["fan_generic cooling_fan"] = status["fan"]
    uid = status.get("plus4_handover", {}).get("job_uid")
    if "print_stats" in status:
        stats = status["print_stats"].copy()
        stats.pop("plateindex", None)
        source = stats.pop("filename", None)
        if (
            local_plate is not None
            and isinstance(source, str)
            and source
            and uid in (None, "native")
            and stats.get("state") in ("printing", "paused")
        ):
            plate = local_plate(source)
            if isinstance(plate, str) and re.fullmatch("[1-9][0-9]{0,3}", plate):
                stats["plateindex"] = plate
        if uid:
            stats["uid"] = uid
        status["print_stats"] = stats
    return dict(report, status=status)


def focus_request(session, frame):
    """Recognise focus traffic before job dispatch. Never flatten an RPC."""
    data = frame.get("data", {})
    outer = frame.get("action")
    inner = data.get("action") if isinstance(data, dict) else None
    if outer not in FOCUS and inner not in FOCUS:
        return False
    # A stock client can put the action and timing fields alongside or
    # inside data. Refuse conflicting envelopes instead of choosing a side.
    if not isinstance(data, dict) or frame.keys() & data.keys() or "data" in data:
        return True
    params = {**frame, **data}
    if (
        "method" in params
        or params.get("event", "request") != "request"
        or ("serialNumber" in params and params["serialNumber"] != session.identity["serialNumber"])
    ):
        return True
    params.pop("data", None)
    action = params.pop("action")
    session.focus(action, params)
    return True


def receive(session, topic, message, broker=None):
    """Standalone sessions accept focus only. Job admission requires the bridge."""
    if not topic or message.retain or message.topic != topic or len(message.payload) > 16384:
        return
    try:
        params = json.loads(message.payload.decode("utf8"), object_pairs_hook=unique)
        if (
            isinstance(params, dict)
            and not focus_request(session, params)
            and broker
            and session.up
        ):
            broker.handle(session, params)
    except (ValueError, TypeError, RecursionError):
        return


def connected(profile, stop, query, *, broker=None):
    """One clean connection. Never replay queued reports across sessions."""
    import paho.mqtt.client as mqtt

    validate(profile)
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=profile["client_id"],
        clean_session=True,
        reconnect_on_failure=False,
    )
    client.tls_set_context(ssl.create_default_context(cafile=profile.get("ca")))
    client.username_pw_set(profile["username"], profile["password"])
    client.max_queued_messages_set(8)
    session = reporting.Session(
        client,
        serial=profile["serial"],
        version=profile["version"],
        ver=profile["ver"],
        studio_box_status=bool(broker and broker.studio_box_status),
    )
    topic = profile.get("focus_topic")
    ready = False

    def subscribed(client, userdata, mid, codes, properties):
        nonlocal ready
        if ready and broker:
            broker.exchange.subscribed(mid, len(codes) == 1 and not codes[0].is_failure)
            return
        if len(codes) != 1 or codes[0].is_failure:
            raise PermissionError("Focus subscription rejected")
        ready = True

    def accepted(client, userdata, flags, reason, properties):
        nonlocal ready
        if reason.is_failure:
            raise PermissionError("Report connection refused")
        if topic:
            if client.subscribe(topic, qos=1)[0] != mqtt.MQTT_ERR_SUCCESS:
                raise OSError("Subscription unavailable")
        else:
            ready = True

    client.on_connect = accepted
    client.on_subscribe = subscribed

    def incoming(client, userdata, msg):
        if not stop.is_set():
            if broker and msg.topic != topic:
                broker.exchange.incoming(msg)
                return
            receive(session, topic, msg, broker)

    client.on_message = incoming
    started = False
    try:
        client.connect(profile["host"], profile["port"], keepalive=30)
        deadline = time.monotonic() + 10
        due = 0
        while not stop.is_set():
            if client.loop(timeout=0.1) != mqtt.MQTT_ERR_SUCCESS:
                raise OSError("Broker connection lost")
            if stop.is_set():
                break
            now = time.monotonic()
            if not ready:
                if now >= deadline:
                    raise TimeoutError("Broker handshake timed out")
                continue
            if now >= due:
                sample_data = query()
                if stop.is_set():
                    break
                if not started:
                    session.connect(
                        shard=profile["shard"],
                        user=profile["user"],
                        materials=broker.materials if broker else None,
                    )
                    started = True
                    if broker:
                        broker.online = True
                now = time.monotonic()
                session.observe(now, sample_data, profile["mapping"], bound=profile["bound"])
                due = now + 0.5
            else:
                session.poll(now)
            if broker and started:
                broker.exchange.poll(client)
                broker.flush_event(session)
        return started
    finally:
        if broker:
            broker.online = False
        try:
            if started and client.is_connected():
                # Even a local state error may have reset the session's routes.
                session.publish("up/" + profile["shard"], {"server": "offline"}, retain=True)
                client.loop_write()
        finally:
            client.disconnect()
            session.reset()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    if os.name != "posix" or os.geteuid() == 0 or printctl.WORK.stat().st_uid != os.geteuid():
        parser.error("Run as the local print service user")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    delay = 2
    while not stop.is_set():
        try:
            profile = read(args.profile)
        except (ValueError, OSError, RecursionError):
            parser.error("Check the broker profile and its permissions")
        try:
            connected(profile, stop, sample)
        except (PermissionError, ssl.SSLError, ValueError, KeyError):
            parser.error("Check TLS, broker access, print service and state mapping")
        except (RuntimeError, OSError):
            print("Reporting interrupted. Retrying with a fresh session.", file=sys.stderr)
            stop.wait(delay)
            delay = min(delay * 2, 60)


if __name__ == "__main__":
    main()
