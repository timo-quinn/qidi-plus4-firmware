"""Bounded local requests. Only the reporting thread drives the MQTT client."""

import json
import re
import threading
import time

if __package__:
    from .job_library import Failure
else:
    from job_library import Failure


def encode(value):
    try:
        if value is None:
            return b""
        if not isinstance(value, str):
            value = json.dumps(value, allow_nan=False, ensure_ascii=False)
        payload = value.encode("utf8")
        if len(payload) <= 16384:
            return payload
    except (ValueError, TypeError, RecursionError):
        pass
    raise Failure(400, "Invalid MQTT payload")


def decode(data):
    if len(data) > 16384:
        raise ValueError
    text = data.decode("utf8")
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        return text
    # Keep non-finite floats and unpaired surrogates out of RPC replies.
    json.dumps(result, allow_nan=False, ensure_ascii=False).encode("utf8")
    return result


class Request:
    def __init__(self, action, args, allowed):
        self.topic = args.get("topic")
        self.read = action == "subscribe"
        if not isinstance(self.topic, str) or self.topic not in allowed:
            raise Failure(403, "MQTT topic not enabled")
        fields = {"topic", "timeout", "qos"}
        if not self.read:
            fields.update(("retain", "payload"))
        self.qos = args.get("qos", 0)
        self.retain = args.get("retain", False)
        timeout = args.get("timeout", 5)
        if (
            args.keys() - fields
            or type(self.qos) is not int
            or self.qos not in (0, 1, 2)
            or type(self.retain) is not bool
            or type(timeout) not in (float, int)
            or not 0 < timeout <= 30
        ):
            raise Failure(400, "Invalid MQTT parameters")
        self.payload = encode(args.get("payload"))
        self.expires = time.monotonic() + timeout
        self.done = threading.Event()
        self.status = None
        self.result = {"topic": self.topic}
        self.mid = None
        self.receipt = None
        self.accepted = False


class Exchange:
    def __init__(self, broker, publish, subscribe):
        self.broker = broker
        self.allowed = {"publish": set(publish), "subscribe": set(subscribe)}
        for topic in self.allowed["publish"] | self.allowed["subscribe"]:
            if (
                not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", topic)
                or len(topic) > 256
                or topic.startswith(("d/", "u/", "up/"))
            ):
                raise ValueError("Use exact application topics outside the device namespace")
        self.pending = []

    def request(self, action, args):
        req = Request(action, args, self.allowed[action])
        with self.broker.lock:
            if not self.broker.online or self.broker.stopping():
                raise Failure(503, "MQTT unavailable")
            if len(self.pending) >= 8 or (
                req.read and any(item.read and item.topic == req.topic for item in self.pending)
            ):
                raise Failure(409, "MQTT request in progress")
            self.pending.append(req)
        if not req.done.wait(req.expires - time.monotonic()):
            with self.broker.lock:
                # A timed wait can expire between clock ticks. Cancel unsent
                # work before returning and leave wire cleanup to the worker.
                if req in self.pending:
                    if req.mid is None:
                        self.pending.remove(req)
                    else:
                        req.expires = 0
            raise Failure(504, "MQTT request timed out")
        if req.status == 504:
            raise Failure(504, "MQTT request timed out")
        if req.status != 200:
            raise Failure(req.status, "MQTT request failed")
        return req.result

    def cancel(self):
        # Called with the broker lock held. Nothing survives a reconnect.
        for req in self.pending:
            req.status = 503
            req.done.set()
        self.pending.clear()

    def subscribed(self, mid, ok):
        with self.broker.lock:
            for req in self.pending:
                if req.mid == mid:
                    req.accepted = ok
                    if not ok:
                        req.status = 403
                    return

    def incoming(self, msg):
        with self.broker.lock:
            for req in self.pending:
                if req.accepted and req.status is None and req.topic == msg.topic:
                    try:
                        req.result["payload"] = decode(msg.payload)
                        req.status = 200
                    except (ValueError, RecursionError):
                        req.status = 502
                    return

    def poll(self, client):
        with self.broker.lock:
            if self.broker.stopping():
                return
            for req in self.pending.copy():
                if time.monotonic() >= req.expires:
                    req.status = 504
                elif req.read:
                    if req.mid is None:
                        code, req.mid = client.subscribe(req.topic, qos=req.qos)
                        if code:
                            req.status = 503
                else:
                    if req.receipt is None:
                        req.receipt = client.publish(
                            req.topic, req.payload, qos=req.qos, retain=req.retain
                        )
                    if req.receipt.rc:
                        req.status = 503
                    elif req.receipt.is_published():
                        req.status = 200
                if req.status:
                    if req.mid is not None and client.unsubscribe(req.topic)[0]:
                        raise OSError("MQTT subscription cleanup failed")
                    self.pending.remove(req)
                    req.done.set()
