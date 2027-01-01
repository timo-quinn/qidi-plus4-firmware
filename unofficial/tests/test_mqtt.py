"""Read-only transport checks. All broker traffic stays on loopback."""

import json
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from unofficial.handover import mqtt_report as bridge


def profile(**changes):
    return dict(
        {
            "host": "127.0.0.1",
            "port": 8883,
            "client_id": "bench",
            "serial": "test-printer",
            "version": "test",
            "ver": "one",
            "shard": "test",
            "user": "example",
            "bound": True,
            "username": "fixture",
            "password": "disposable",
            "mapping": {"printing": ["jobState", "busy"], "standby": ["summary", "idle"]},
            "focus_topic": "d/fixture",
        },
        **changes,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "http://test"},
        {"shard": "#"},
        {"user": "a/b"},
        {"port": True},
        {"mapping": {"unknown": ["exec", "state"]}},
        {"focus_topic": "d/+"},
        {"password": ""},
        {"verify": False},
        {"bound": "true"},
        {"focus_topic": "u/example"},
        {"user": ""},
    ],
)
def test_reject_ambiguous_routes_and_credentials(changes):
    with pytest.raises(ValueError):
        bridge.validate(profile(**changes))


@pytest.mark.skipif(os.name != "posix", reason="POSIX profile ownership")
def test_provisioning_requires_private_regular_file(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile()), encoding="utf8")
    path.chmod(0o644)
    with pytest.raises(ValueError):
        bridge.read(path)
    path.chmod(0o600)
    assert bridge.read(path) == profile()
    link = tmp_path / "symlink"
    link.symlink_to(path)
    with pytest.raises((ValueError, OSError)):
        bridge.read(link)


def test_focus_has_no_control_channel_or_retained_replay():
    calls = []
    session = SimpleNamespace(focus=lambda *args: calls.append(args))
    request = {"action": "focus.start", "objects": {"extruder": []}, "expireAt": 123}

    def deliver(payload, topic="d/fixture", retain=False):
        bridge.receive(
            session, "d/fixture", SimpleNamespace(topic=topic, payload=payload, retain=retain)
        )

    valid = json.dumps(request).encode()
    deliver(valid, retain=True)
    deliver(valid, topic="d/other")
    for data in (
        b"\x80",
        b'{"action":"printer.print.start"}',
        b'{"action":"focus.full","action":"focus.start"}',
        b"[]",
        b"[" * 2000,
        b" " * 17000 + valid,
    ):
        deliver(data)
    assert not calls
    deliver(valid)
    assert calls == [("focus.start", {"objects": {"extruder": []}, "expireAt": 123})]


def test_sample_never_queries_arbitrary_fields(monkeypatch):
    def query(work, method, *, objects, timeout):
        assert method == "objects/query" and timeout <= 3
        assert objects["plus4_handover"] == ["instance", "job_uid"]
        assert "filename" not in objects["print_stats"]
        assert "temperature" in objects["extruder"]
        assert objects["display_status"] == ["progress"]
        assert objects["temperature_sensor chamber_guard"] == ["temperature"]
        assert "uid" in objects["print_stats"]
        assert "configfile" not in objects
        return {"status": {}}

    monkeypatch.setattr(bridge.printctl, "request", query)
    assert bridge.sample()["status"] == {}


@pytest.fixture
def broker(tmp_path):
    if os.name != "posix" or not all(
        shutil.which(cmd) for cmd in ("mosquitto", "openssl", "mosquitto_passwd")
    ):
        pytest.skip("Needs local Mosquitto and OpenSSL")
    import pwd

    pytest.importorskip("paho.mqtt.client")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ca = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    passwords = tmp_path / "users"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(ca),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        timeout=10,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        ["mosquitto_passwd", "-b", "-c", str(passwords), "fixture", "disposable"],
        check=True,
        timeout=10,
    )
    config = tmp_path / "broker.conf"
    config.write_text(
        f"user {pwd.getpwuid(os.getuid()).pw_name}\nlistener {port} 127.0.0.1\ncertfile {ca}\nkeyfile {key}\npassword_file {passwords}\nallow_anonymous false\n"
    )
    with subprocess.Popen(["mosquitto", "-c", str(config)]) as proc:
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
            yield profile(port=port, ca=str(ca))
        finally:
            proc.terminate()
            proc.wait(5)


def test_authenticated_tls_broker_round_trip(broker):
    import paho.mqtt.client as mqtt

    observer = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="observer")
    observer.tls_set(ca_certs=broker["ca"])
    observer.username_pw_set("fixture", "disposable")
    inbox = queue.Queue()
    ready = threading.Event()
    observer.on_connect = lambda c, *args: c.subscribe([("up/test", 1), ("u/example", 1)])
    observer.on_subscribe = lambda *args: ready.set()
    observer.on_message = lambda c, u, m: inbox.put((m.topic, json.loads(m.payload), m.qos))
    observer.connect(broker["host"], broker["port"])
    observer.loop_start()
    stop = threading.Event()
    reports = []
    state = {
        "webhooks": {"state": "ready"},
        "plus4_handover": {"instance": "private"},
        "print_stats": {"state": "printing", "filename": "private.gcode"},
        "extruder": {"temperature": 211},
    }

    def run():
        reports.append(bridge.connected(broker, stop, lambda: {"status": state, "eventtime": 1}))

    worker = threading.Thread(target=run, daemon=True)
    try:
        assert ready.wait(5)
        worker.start()
        assert inbox.get(timeout=5) == ("up/test", {"server": "online"}, 0)
        topic, msg, qos = inbox.get(timeout=6)
        assert topic == "up/test" and qos == 1 and msg["event"] == "jobState"
        assert msg["data"]["job"]["uid"] == "native"
        assert msg["data"]["workState"] == "busy" and "private" not in str(msg)

        def focus(action, **params):
            observer.publish(
                "d/fixture", json.dumps(dict(params, action=action)), qos=1
            ).wait_for_publish(3)

        focus("focus.start", objects={"extruder": []}, expireAt=int(time.time() * 1000) + 20000)
        topic, msg, qos = inbox.get(timeout=4)
        assert topic == "u/example" and msg["data"]["status"] == {"extruder": {"temperature": 211}}
        focus("focus.full")
        assert inbox.get(timeout=4)[1]["data"] == msg["data"]
        stop.set()
        assert inbox.get(timeout=4) == ("up/test", {"server": "offline"}, 0)
    finally:
        stop.set()
        if worker.ident is not None:
            worker.join(5)
        observer.disconnect()
        observer.loop_stop()
    assert reports == [True]


def test_untrusted_certificate_or_bad_password_stops_session(broker):
    import ssl

    stop = threading.Event()
    with pytest.raises(ssl.SSLCertVerificationError):
        bridge.connected(
            {k: v for k, v in broker.items() if k != "ca"}, stop, lambda: pytest.fail("queried")
        )
    with pytest.raises(PermissionError):
        bridge.connected(dict(broker, password="incorrect"), stop, lambda: pytest.fail("queried"))


def test_isolated_script_entrypoint():
    import sys

    result = subprocess.run(
        [sys.executable, "-IB", bridge.__file__, "--help"],
        check=True,
        stdout=subprocess.PIPE,
        timeout=10,
    )
    assert b"profile" in result.stdout
