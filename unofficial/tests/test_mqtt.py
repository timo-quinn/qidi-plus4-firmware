"""Read-only transport checks. All broker traffic stays on loopback."""

import json
import os
import queue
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


@pytest.mark.parametrize(
    "topic", ["d/fixture", "u/operator", "up/report", "x/#", "$SYS/a", "+", "a\x00b", ""]
)
def test_application_topics_cannot_share_service_routes(topic):
    from unofficial.handover.mqtt_controls import Exchange

    for publish, subscribe in (([topic], []), ([], [topic])):
        with pytest.raises(ValueError):
            Exchange(None, publish, subscribe)


@pytest.mark.parametrize(
    "values",
    [
        {"qos": True},
        {"qos": -1},
        {"qos": 3},
        {"retain": 1},
        {"timeout": float("nan")},
        {"timeout": False},
        {"timeout": 31},
        {"timeout": 0},
        {"payload": [float("inf")]},
        {"payload": "å" * 8193},
        {"host": "example.invalid"},
    ],
)
def test_invalid_mqtt_request_never_queued(values):
    from unofficial.handover.job_library import Failure
    from unofficial.handover.mqtt_controls import Exchange

    exchange = Exchange(None, ["example"], [])
    with pytest.raises(Failure) as exc:
        exchange.request("publish", dict(values, topic="example"))
    assert exc.value.status == 400
    assert not exchange.pending


def test_mqtt_session_rejects_cross_binding_and_commands_from_broker(monkeypatch):
    from unofficial.handover import bridge_rpc, mqtt_bridge
    from unofficial.handover.job_library import Failure

    server = SimpleNamespace(control=True, closing=threading.Event(), cloud=True)
    monkeypatch.setattr(
        bridge, "read", lambda path: profile() if path == "base" else profile(user="other")
    )
    with pytest.raises(ValueError):
        mqtt_bridge.Broker(server, "base", False, control=True, regions={"lab": "other"})
    broker = mqtt_bridge.Broker(server, "base", True, control=True)
    for method in bridge_rpc.MQTT_CONTROL:
        with pytest.raises(Failure) as exc:
            broker.dispatch(method, {}, 1)
        assert exc.value.status == -32601
    broker.stop = threading.Event()
    broker.stop.set()
    with pytest.raises(Failure) as exc:
        broker.request("connect", {})
    assert exc.value.status == 503 and broker.stop.is_set()


def test_timeout_cannot_replay_unsent_publish_or_late_message(monkeypatch):
    from unofficial.handover import mqtt_controls
    from unofficial.handover.job_library import Failure
    from unofficial.handover.mqtt_controls import Exchange, Request

    broker = SimpleNamespace(lock=threading.Lock(), online=True, stopping=lambda: False)
    exchange = Exchange(broker, ["test"], ["test"])
    # Simulate a timed wait returning before the next monotonic clock tick.
    monkeypatch.setattr(mqtt_controls, "time", SimpleNamespace(monotonic=lambda: 100.0))
    with pytest.raises(Failure) as exc:
        exchange.request("publish", {"topic": "test", "timeout": 0.001})
    assert exc.value.status == 504
    exchange.poll(None)
    assert not exchange.pending
    closed = []
    client = SimpleNamespace(
        subscribe=lambda topic, qos: (0, 17), unsubscribe=lambda topic: (closed.append(topic), 18)
    )
    for data, status in [(b"bad\xff", 502), (b"x" * 17000, 502), (b"123", 200), (b"1e999", 502)]:
        req = Request("subscribe", {"topic": "test"}, {"test"})
        exchange.pending.append(req)
        exchange.poll(client)
        exchange.incoming(SimpleNamespace(topic="test", payload=b"late"))
        exchange.subscribed(17, True)
        exchange.incoming(SimpleNamespace(topic="test", payload=data))
        exchange.incoming(SimpleNamespace(topic="test", payload=b"extra"))
        exchange.poll(client)
        assert req.status == status and req.done.is_set() and not exchange.pending
        if status == 200:
            assert req.result["payload"] == 123
    assert closed == ["test"] * 4


def test_studio_mqtt_guard_release_classification_stays_private(monkeypatch):
    from unofficial.handover import reporting

    def query(work, method, *, objects, timeout):
        assert "reason" in objects["plus4_box_guard"]
        return {
            "eventtime": 5,
            "status": {
                "webhooks": {"state": "ready"},
                "plus4_handover": {
                    "instance": "private",
                    "slot": "slot0",
                    "box_activity": {"colour": {"phase": "box_withdraw"}},
                },
                "plus4_box box1": {
                    "online": True,
                    "present": [True] * 4,
                    "path_occupied": False,
                    "lane_changes": [0] * 4,
                    "motion_edges": 3,
                },
                "plus4_box_guard": {
                    "state": "runout",
                    "latched": True,
                    "reason": "filament",
                    "lost_slot": "slot0",
                },
            },
        }

    monkeypatch.setattr(bridge.printctl, "request", query)
    sample = bridge.sample(studio_box_status=True)
    session = reporting.Session(
        None, serial="test", version="1", ver="test", studio_box_status=True
    )
    fields = reporting.selection({"multi_color_controller": ["box"], "plus4_box_guard": None})
    values = session.snapshot(sample, fields)
    flat = values["multi_color_controller"]["box"]
    assert (flat["box0_flow_state"], flat["box0_error_status"]) == (2, 0)
    assert "reason" not in values["plus4_box_guard"]
    sample["status"]["plus4_box_guard"]["reason"] = "private"
    values = session.snapshot(sample, fields)
    flat = values["multi_color_controller"]["box"]
    assert (flat["box0_flow_state"], flat["box0_error_status"]) == (0, 1)
    assert "private" not in json.dumps(values)


def test_sample_never_queries_arbitrary_fields(monkeypatch):
    def query(work, method, *, objects, timeout):
        assert method == "objects/query" and timeout <= 3
        assert objects["plus4_handover"] == ["instance", "job_uid", "slot", "box_activity"]
        assert "lane_changes" in objects["plus4_box box1"]
        assert "reason" not in objects["plus4_box_guard"]
        assert not {"box_extras", "multi_color_controller", "box_stepper slot0"} & objects.keys()
        assert "filename" not in objects["print_stats"]
        assert "plateindex" not in objects["print_stats"]
        assert objects["output_pin caselight"] == ["value"]
        assert "temperature" in objects["extruder"]
        assert objects["display_status"] == ["progress"]
        assert objects["temperature_sensor chamber_guard"] == ["temperature"]
        assert "uid" in objects["print_stats"]
        assert "configfile" not in objects
        return {"status": {}}

    monkeypatch.setattr(bridge.printctl, "request", query)
    assert bridge.sample()["status"] == {}


@pytest.fixture
def broker(loopback_broker):
    return profile(**loopback_broker)


@pytest.mark.parametrize("discovery", [False, True])
def test_authenticated_tls_broker_round_trip(broker, monkeypatch, discovery):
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

    def sample():
        return {"status": state, "eventtime": 1}

    handler = None
    if discovery:
        from unofficial.handover import mqtt_bridge, slicer

        monkeypatch.setattr(bridge, "read", lambda _: broker)
        monkeypatch.setattr(bridge, "sample", lambda _, **kwargs: sample())
        server = SimpleNamespace(
            version=slicer.Server.version,
            work=None,
            instance="private",
            cloud=None,
            closing=stop,
            studio_box_status=True,
        )
        handler = mqtt_bridge.Broker(server, None, False, queries=True)

    def run():
        reports.append(bridge.connected(broker, stop, sample, broker=handler))

    worker = threading.Thread(target=run, daemon=True)
    try:
        assert ready.wait(5)
        worker.start()
        assert inbox.get(timeout=5) == ("up/test", {"server": "online"}, 0)
        topic, msg, qos = inbox.get(timeout=6)
        assert topic == "up/test" and qos == 1 and msg["event"] == "jobState"
        assert msg["data"]["job"]["uid"] == "native"
        assert msg["data"]["workState"] == "busy" and "private" not in str(msg)

        if discovery:
            for method in (
                "printer.info",
                "server.info",
                "printer.objects.list",
                "server.mqtt.mqtt_status",
            ):
                frame = {
                    "event": "request",
                    "serialNumber": broker["serial"],
                    "ts": int(time.time() * 1000),
                    "data": {"jsonrpc": "2.0", "id": "discover", "method": method},
                }
                observer.publish("d/fixture", json.dumps(frame), qos=1).wait_for_publish(3)
                topic, ack, qos = inbox.get(timeout=4)
                assert topic == "up/test" and qos == 1 and ack["event"] == "ack"
                assert ack["action"] == method and "private" not in str(ack)
                assert ack["data"]["id"] == "discover" and ack["data"]["result"]
                if method == "printer.objects.list":
                    assert "extruder" in ack["data"]["result"]["objects"]

        def focus(action, **params):
            observer.publish(
                "d/fixture", json.dumps(dict(params, action=action)), qos=1
            ).wait_for_publish(3)

        focus("focus.start", objects={"extruder": []}, expireAt=int(time.time() * 1000) + 20000)
        topic, msg, qos = inbox.get(timeout=4)
        assert topic == "u/example" and msg["data"]["status"] == {"extruder": {"temperature": 211}}
        focus("focus.full")
        assert inbox.get(timeout=4)[1]["data"] == msg["data"]
        frame = {
            "event": "request",
            "serialNumber": broker["serial"],
            "data": {
                "action": "focus.start",
                "expireAt": int(time.time() * 1000) + 20000,
                "objects": {"objects": {"print_stats": None}},
            },
        }
        observer.publish("d/fixture", json.dumps(frame), qos=1).wait_for_publish(3)
        topic, wrapped, _ = inbox.get(timeout=4)
        assert topic == "u/example" and wrapped["data"]["status"] == {
            "print_stats": {"state": "printing"}
        }
        assert "private" not in str(wrapped)
        state["plus4_handover"].update(
            slot="slot0",
            box_activity={"colour": {"automatic": True, "phase": "idle", "auto_reload": False}},
        )
        state["plus4_box box1"] = {
            "online": True,
            "path_occupied": False,
            "lane_changes": [0] * 4,
            "present": [True, True, False, False],
            "motion_edges": 7,
        }
        focus(
            "focus.start",
            objects={
                "multi_color_controller": ["auto_reload_detect", "box"],
                "box_stepper slot0": [],
            },
            expireAt=int(time.time() * 1000) + 20000,
        )
        topic, msg, qos = inbox.get(timeout=4)
        assert topic == "u/example" and "private" not in str(msg)
        view = msg["data"]["status"]
        assert view["multi_color_controller"]["auto_reload_detect"] == 0
        assert view["multi_color_controller"]["box"]["box0_hall_pulses"] == 7
        assert len(view["multi_color_controller"]["box"]) == (449 if discovery else 441)
        if discovery:
            state["plus4_handover"]["box_activity"]["colour"]["phase"] = "loading"
            update = inbox.get(timeout=4)[1]["data"]["status"]["multi_color_controller"]
            assert update["box"]["box0_flow_state"] == 1
            state["plus4_handover"]["box_activity"]["colour"]["phase"] = "fault"
            update = inbox.get(timeout=4)[1]["data"]["status"]["multi_color_controller"]
            assert update["box"]["box0_error_status"] == 1 and update["box"]["box0_flow_state"] == 0
        assert view["box_stepper slot0"]["runout_button"] == 0
        state["plus4_handover"]["box_activity"]["colour"]["auto_reload"] = True
        assert inbox.get(timeout=4)[1]["data"]["status"] == {
            "multi_color_controller": {"auto_reload_detect": 1}
        }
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


@pytest.mark.parametrize(
    "condition",
    [
        "valid",
        "late",
        "early",
        "wrong_device",
        "wrong_event",
        "missing_id",
        "off",
        "offline",
        "retained",
        "other_topic",
        "closing",
    ],
)
def test_mqtt_job_admission_is_opt_in_fresh_and_targeted(monkeypatch, condition):
    from unofficial.handover import mqtt_bridge, reporting

    monkeypatch.setattr(bridge, "read", lambda path: profile())
    calls = []
    closing = threading.Event()
    if condition == "closing":
        closing.set()
    server = SimpleNamespace(
        cloud=True,
        control=True,
        closing=closing,
        invoke=lambda *args, job_broker: calls.append((args, job_broker)) or "ok",
    )
    controller = mqtt_bridge.Broker(server, None, condition != "off")
    controller.online = condition != "offline"
    sent = []
    client = SimpleNamespace(
        publish=lambda topic, payload, **kw: sent.append((topic, json.loads(payload)))
    )
    session = reporting.Session(client, serial="test-printer", version="1", ver="1")
    session.connect(shard="test", user="example")
    sent.clear()
    frame = {
        "serialNumber": "test-printer",
        "event": "ack" if condition == "wrong_event" else "request",
        "ts": int(time.time() * 1000),
        "data": {
            "id": "A1",
            "method": "printer.print.start",
            "params": {"fileurl": "https://job.example/private"},
        },
    }
    if condition == "late":
        frame["ts"] -= 11000
    if condition == "early":
        frame["ts"] += 5000
    if condition == "wrong_device":
        frame["serialNumber"] = "another"
    if condition == "missing_id":
        del frame["data"]["id"]
    bridge.receive(
        session,
        "d/fixture",
        SimpleNamespace(
            topic="other" if condition == "other_topic" else "d/fixture",
            retain=condition == "retained",
            payload=json.dumps(frame).encode(),
        ),
        controller,
    )
    if condition == "valid":
        assert len(calls) == len(sent) == 1
        assert calls[0][1] is controller
        assert sent[0][1]["event"] == "ack" and sent[0][1]["action"] == "printer.print.start"
        assert "private" not in str(sent)
    else:
        assert not calls and not sent


def test_agent_broadcast_delivery_boundaries(monkeypatch):
    from unofficial.handover import mqtt_bridge, reporting

    record = profile()
    monkeypatch.setattr(bridge, "read", lambda path: record)
    server = SimpleNamespace(control=True, closing=threading.Event())
    sent = []
    client = SimpleNamespace(publish=lambda t, p, **kw: sent.append((t, json.loads(p), kw)))
    reporter = reporting.Session(client, serial="test-printer", version="1", ver="1")
    reporter.connect(shard="test", user="example")
    sent.clear()
    detail = {"event": "ready", "data": False}
    rules = ["fixture:ready"]
    for invalid in (["fixture:*"], ["fixture"], ["fixture:ready/#"], ["x:connected"]):
        with pytest.raises(ValueError):
            mqtt_bridge.Broker(server, None, False, invalid)
    controller = mqtt_bridge.Broker(server, None, False)
    controller.online = True
    controller.broadcast("fixture", detail)
    controller.flush_event(reporter)
    assert not sent
    controller = mqtt_bridge.Broker(server, None, False, rules)
    controller.broadcast("fixture", detail)
    controller.online = True
    controller.broadcast("other", detail)
    controller.broadcast("fixture", {"event": "other"})
    controller.flush_event(reporter)
    assert not sent
    controller.broadcast("fixture", detail)
    controller.online = False
    controller.online = True
    controller.flush_event(reporter)
    assert not sent
    clock = [0]
    monkeypatch.setattr(mqtt_bridge, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    controller.broadcast("fixture", detail)
    clock[0] = 10
    controller.flush_event(reporter)
    assert not sent
    for i in range(20):
        controller.broadcast("fixture", dict(detail, data=i))
    for _ in range(20):
        controller.flush_event(reporter)
    assert len(sent) == 8
    assert [msg["data"]["params"][0]["data"] for _, msg, _ in sent] == list(range(8))
    server.control = False
    with pytest.raises(ValueError):
        mqtt_bridge.Broker(server, None, False, rules)
    server.control = True
    record["bound"] = False
    with pytest.raises(ValueError):
        mqtt_bridge.Broker(server, None, False, rules)


def test_focus_print_phase_and_fan_alias_do_not_send_macro_text(monkeypatch):
    def query(work, method, *, objects, timeout):
        assert objects["print_stats_manager"] == ["main_status", "current_step"]
        assert "fan_generic cooling_fan" not in objects
        return {
            "status": {
                "fan": {"speed": 0.7},
                "print_stats_manager": {"main_status": "printing", "current_step": 0},
            }
        }

    monkeypatch.setattr(bridge.printctl, "request", query)
    assert bridge.sample()["status"]["fan_generic cooling_fan"] == {"speed": 0.7}
    assert bridge.reporting.selection(
        {"fan_generic cooling_fan": [], "print_stats_manager": []}
    ) == {
        "fan_generic cooling_fan": ("speed",),
        "print_stats_manager": ("main_status", "current_step"),
    }
    with pytest.raises(ValueError):
        bridge.reporting.selection({"print_stats_manager": ["sub_status"]})


def test_material_reports_require_explicit_bound_subscription(monkeypatch):
    from unofficial.handover import mqtt_bridge

    record = profile()
    monkeypatch.setattr(bridge, "read", lambda path: record)
    server = SimpleNamespace(control=True, box_view=SimpleNamespace(presets=True))
    assert mqtt_bridge.Broker(server, None, False).materials is None
    assert mqtt_bridge.Broker(server, None, False, materials=True).materials is server.box_view
    server.control = False
    with pytest.raises(ValueError):
        mqtt_bridge.Broker(server, None, False, materials=True)
    server.control = True
    server.box_view.presets = None
    with pytest.raises(ValueError):
        mqtt_bridge.Broker(server, None, False, materials=True)
    server.box_view.presets = True
    del record["focus_topic"]
    with pytest.raises(ValueError):
        mqtt_bridge.Broker(server, None, False, materials=True)


def test_device_report_timer_skips_offline_hours_and_resets_after_binding_changes():
    from unofficial.handover.device_report import Schedule

    s = Schedule(1, False)
    assert not s.due(43200, False)
    assert s.due(43201, False)
    # No address so no attempt. The next hourly iteration stays eligible.
    assert s.due(46801, False)
    s.finished(46804)
    assert not s.due(50404, False)
    assert not s.due(54004, True)
    assert not s.due(57603, True)
    assert s.due(57604, True)
    s.finished(57613)
    assert not s.due(61204, True)
    assert s.due(61213, True)
    assert not s.due(64813, False)
    assert not s.due(108012, False)
    assert s.due(108013, False)


@pytest.mark.parametrize(
    "body,lost",
    [
        (b'{"code":40004}', True),
        (b'{"code":40004.0}', False),
        (b'{"code":40004,"value":NaN}', False),
        (b'{"code":"40004"}', False),
        (b'{"error":{"code":40004}}', False),
        (b'{"code":1,"code":40004}', False),
        (b"", False),
        (b"invalid", False),
        (b'{"code":40004}' + b" " * 65536, False),
    ],
)
def test_device_report_error_body_must_be_unambiguous(body, lost):
    from unofficial.handover.device_report import binding_lost

    assert binding_lost(body) is lost


def test_periodic_identity_prefers_wifi_then_ethernet_and_excludes_other_interfaces():
    from unofficial.handover.device_report import address

    def link(n):
        return {
            "ip_addresses": [
                {"address": "fe80::1", "family": "ipv6", "is_link_local": True},
                {"address": "192.0.2." + str(n), "family": "ipv4", "is_link_local": False},
            ],
            "mac_address": "02:00:00:00:00:0" + str(n),
        }

    links = {"eth0": link(1), "other": link(2), "wlan0": link(3)}
    assert address(links, ["wlan0", "eth0"]) == ("02:00:00:00:00:03", "192.0.2.3")
    links["wlan0"]["ip_addresses"].pop()
    assert address(links, ["wlan0", "eth0"]) == ("02:00:00:00:00:01", "192.0.2.1")
    assert address(links, ["wlan0"]) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"origin": "http://bench.example"},
        {"origin": "https://name@bench.example"},
        {"interfaces": []},
        {"interfaces": ["eth0", "eth0"]},
        {"interfaces": ["*"]},
        {"region": True},
        {"password": "x"},
        {"ca": "relative"},
    ],
)
def test_device_report_profile_rejects_invalid_routes_and_mixed_secrets(monkeypatch, bad):
    from unofficial.handover import device_report

    config = {"origin": "https://bench.example", "interfaces": ["wlan0"], "region": "test"}
    config.update(bad)
    monkeypatch.setattr(bridge, "private_json", lambda path: config)
    with pytest.raises(ValueError):
        device_report.Reporter(None, SimpleNamespace(profile=profile()), "broker.json")


def test_device_status_transport_error_defers_retry_without_revoking_profile(monkeypatch):
    from unofficial.handover import device_report

    r = object.__new__(device_report.Reporter)
    r.broker = SimpleNamespace(profile=profile(), online=True)
    r.region = "test"
    r.interfaces = ["eth0"]
    r.schedule = device_report.Schedule(time.monotonic() - 3601, True)
    stop = threading.Event()
    calls = []

    def fail(payload):
        calls.append(payload)
        raise TimeoutError

    monkeypatch.setattr(
        device_report.dashboard,
        "links",
        lambda interfaces: {
            "eth0": {
                "ip_addresses": [
                    {"address": "192.0.2.1", "family": "ipv4", "is_link_local": False}
                ],
                "mac_address": "02:00:00:00:00:01",
            }
        },
    )
    monkeypatch.setattr(r, "post", fail)
    r.tick(stop)
    r.tick(stop)
    assert len(calls) == 1 and not stop.is_set() and r.broker.online
    r.broker.profile = profile(bound=False)
    r.tick(stop)
    r.schedule.last -= 43100
    r.tick(stop)
    assert len(calls) == 1
    r.schedule.last -= 101
    r.tick(stop)
    assert len(calls) == 2 and calls[-1]["bind"] is False
    stop.set()
    r.schedule.last -= 43201
    r.tick(stop)
    assert len(calls) == 2


@pytest.mark.parametrize("enabled,jobs", [(False, True), (True, True), (True, False)])
def test_mqtt_model_permission_is_separate_from_jobs(monkeypatch, enabled, jobs):
    from unofficial.handover import mqtt_bridge, reporting

    monkeypatch.setattr(bridge, "read", lambda _: profile())
    data = {"Plus4": {"key": True}}
    server = SimpleNamespace(model_config=data, control=jobs, cloud=jobs, closing=threading.Event())
    controller = mqtt_bridge.Broker(server, None, jobs, models=enabled)
    controller.online = True
    sent = []
    client = SimpleNamespace(publish=lambda topic, payload, **kw: sent.append(json.loads(payload)))
    session = reporting.Session(client, serial="test-printer", version="1", ver="1")
    session.connect(shard="test", user="example")
    sent.clear()

    def call(method, args):
        controller.handle(
            session,
            {
                "serialNumber": "test-printer",
                "event": "request",
                "ts": int(time.time() * 1000),
                "data": {"id": 17, "method": method, "params": args},
            },
        )
        return sent.pop()["data"]

    for name in ("printer.info", "server.info", "printer.objects.list"):
        assert call(name, {})["error"]["code"] == -32601
    assert call("printer.objects.query", {"objects": {"fan": None}})["error"]["code"] == -32601
    method = "server.mqtt.model_config"
    if enabled:
        assert call(method, {})["result"] == data
        assert call(method, {"name": "other"})["error"]
    else:
        assert call(method, {})["error"]["code"] == -32601
    if not jobs:
        assert (
            call("printer.print.start", {"fileurl": "https://fixture.invalid"})["error"]["code"]
            == -32601
        )


@pytest.mark.parametrize("missing", ["topic", "bound", "user", "models"])
def test_mqtt_model_config_requires_private_binding_and_model_files(monkeypatch, missing):
    from unofficial.handover import mqtt_bridge

    record = profile()
    if missing == "topic":
        del record["focus_topic"]
    if missing == "user":
        record["user"] = ""
    if missing == "bound":
        record["bound"] = False
    monkeypatch.setattr(bridge, "read", lambda _: record)
    server = SimpleNamespace(model_config={} if missing == "models" else {"Plus4": []})
    with pytest.raises(ValueError, match="bound device topic"):
        mqtt_bridge.Broker(server, None, False, models=True)


@pytest.mark.parametrize("shape", ["data", "outer-action", "outer-timing", "direct"])
def test_stock_mqtt_focus_forms_are_read_only(shape):
    from unofficial.handover import reporting

    messages = []
    client = SimpleNamespace(
        publish=lambda topic, payload, **kw: messages.append(json.loads(payload))
    )
    s = reporting.Session(client, serial="fixture", version="v1", ver="1", clock=lambda: 100)
    s.connect(user="bound", shard="test")
    messages.clear()
    broker = SimpleNamespace(handle=lambda *_: pytest.fail("Unexpected RPC dispatch"))

    def deliver(action, **fields):
        frame = {"event": "request", "serialNumber": "fixture"}
        nested = dict(fields, action=action)
        if shape == "direct":
            frame.update(nested)
        else:
            if shape == "outer-action":
                frame["action"] = nested.pop("action")
            if shape == "outer-timing" and "expireAt" in nested:
                frame["expireAt"] = nested.pop("expireAt")
            frame["data"] = nested
        bridge.receive(
            s,
            "d/fixture",
            SimpleNamespace(topic="d/fixture", retain=False, payload=json.dumps(frame).encode()),
            broker,
        )

    deliver("focus.start", expireAt=101000, objects={"objects": {"print_stats": None}})
    sample = {"status": {"print_stats": {"state": "standby", "uid": "private"}}, "eventtime": 70}
    assert s.report(s.token, 1, sample)
    deliver("focus.renew", expireAt=109000)
    s.clock = lambda: 103
    deliver("focus.full")
    assert s.report(s.token, 4, sample)
    assert [msg["data"]["status"] for msg in messages] == [
        {"print_stats": {"state": "standby"}}
    ] * 2


@pytest.mark.parametrize(
    "extra",
    [
        {"action": "focus.full"},
        {"action": "printer.print.start"},
        {"method": "printer.print.start"},
        {"serialNumber": "wrong"},
        {"objects": {"extruder": []}},
        {"event": "ack"},
        {"data": {"action": "focus.start", "method": "printer.print.start"}},
    ],
)
def test_reject_ambiguous_focus_envelopes_before_rpc(extra):
    calls = []
    s = SimpleNamespace(
        identity={"serialNumber": "fixture"}, focus=lambda *args: calls.append(args), up="up"
    )
    broker = SimpleNamespace(handle=lambda *args: calls.append(args))
    packet = {
        "data": {"action": "focus.start", "expireAt": 101000, "objects": {"objects": {"fan": []}}},
        **extra,
    }
    bridge.receive(
        s,
        "d/fixture",
        SimpleNamespace(topic="d/fixture", retain=False, payload=json.dumps(packet).encode()),
        broker,
    )
    assert not calls


@pytest.fixture
def object_channel(monkeypatch):
    from unofficial.handover import mqtt_bridge, reporting

    monkeypatch.setattr(bridge, "read", lambda _: profile())
    server = SimpleNamespace(
        work=None, control=False, instance="fixture", cloud=None, closing=threading.Event()
    )
    server.version = "plus4-independent"
    broker = mqtt_bridge.Broker(server, None, False, queries=True)
    broker.online = True
    messages = []

    def publish(topic, payload, **kw):
        messages.append((topic, json.loads(payload), kw))

    session = reporting.Session(
        SimpleNamespace(publish=publish), serial="test-printer", version="1", ver="1"
    )
    session.connect(shard="test", user="bound")
    session.instance = "fixture"
    status = {
        "plus4_handover": {"instance": "fixture", "job_uid": "private"},
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "printing", "filename": "private.gcode", "uid": "private"},
        "fan": {"speed": 0.3},
        "virtual_sdcard": {"progress": 0.6, "file_path": "/private"},
    }
    calls = []

    def read(work, method, **kwargs):
        assert method == "objects/query"
        calls.append(kwargs["objects"])
        return {"eventtime": 42.5, "status": dict(status)}

    monkeypatch.setattr(bridge.printctl, "request", read)

    def query(objects, method="printer.objects.query", rid=5, *, params=None):
        rpc = {
            "method": method,
            "params": {"objects": objects} if params is None else params,
            "id": rid,
        }
        frame = {
            "serialNumber": "test-printer",
            "event": "request",
            "ts": int(time.time() * 1000),
            "data": rpc,
        }
        broker.handle(session, frame)
        topic, payload, kw = messages.pop()
        assert topic == "up/test" and kw == {"retain": False, "qos": 1}
        assert (
            payload["event"] == "ack"
            and payload["action"] == method
            and payload["data"]["id"] == rid
        )
        assert "private" not in str(payload)
        return payload["data"]

    return query, session, calls, status


def test_broker_query_projection_does_not_replace_focus_or_enable_controls(object_channel):
    query, session, calls, status = object_channel
    token = session.focus(
        "focus.start", {"objects": {"fan": []}, "expireAt": int(time.time() * 1000) + 10000}
    )
    objects = {"print_stats": None, "fan_generic cooling_fan": ["speed"], "display_status": []}
    assert query(objects)["result"] == {
        "status": {
            "print_stats": {"state": "printing"},
            "fan_generic cooling_fan": {"speed": 0.3},
            "display_status": {"progress": 0.6},
        },
        "eventtime": 42.5,
    }
    assert session.token is token and not session.previous
    assert query({}, "printer.print.pause")["error"]["code"] == -32601
    assert query({}, "printer.gcode.script")["error"]["code"] == -32601
    assert len(calls) == 1
    status["plus4_handover"]["instance"] = "different"
    assert "error" in query(objects)


def test_broker_subscription_registration_is_scoped_to_connection_and_id(object_channel):
    query, session, calls, _ = object_channel
    method = "printer.objects.subscribe"
    for rid in (7, 7, "7"):
        assert query({"print_stats": ["state"]}, method, rid)["result"] == {"status": "ok"}
    assert session.subscriptions == {7, "7"} and session.token is None
    assert query({}, method, 7)["result"] == {"status": "ok"}
    assert session.subscriptions == {"7"}
    for rid in range(31):
        assert "result" in query({"extruder": []}, method, rid)
    assert "error" in query({"extruder": []}, method, 35)
    session.connect(shard="test", user="other")
    assert not session.subscriptions and not calls


@pytest.mark.parametrize(
    "objects",
    [
        {"print_stats": ["uid"]},
        {"print_stats": ["filename"]},
        {"virtual_sdcard": ["file_path"]},
        {"plus4_handover": None},
        {"extruder": ["gcode"]},
        None,
        [],
    ],
)
def test_broker_rejects_invalid_selection_before_sampling(object_channel, objects):
    query, session, calls, _ = object_channel
    for method in ("printer.objects.query", "printer.objects.subscribe"):
        assert query(objects, method)["error"]["code"] == -32602
    assert not session.subscriptions and not calls


@pytest.mark.parametrize(
    "case", ["printing", "paused", "complete", "unmatched", "remote", "invalid", "foreign"]
)
def test_studio_local_plate_uses_private_sd_selection(monkeypatch, case):
    from unofficial.handover import mqtt_bridge, reporting

    monkeypatch.setattr(bridge, "read", lambda _: profile())
    state = case if case in ("printing", "paused", "complete") else "printing"
    service = {"instance": "fixture", "job_uid": "other" if case == "foreign" else None}
    data = {
        "plus4_handover": service,
        "print_stats": {"state": state, "filename": "private.gcode", "plateindex": "wrong"},
    }

    def request(work, method, *, objects, timeout):
        assert "filename" in objects["print_stats"] and "plateindex" not in objects["print_stats"]
        return {"eventtime": 1, "status": data}

    monkeypatch.setattr(bridge.printctl, "request", request)

    def selection(source):
        assert source == "private.gcode" and case not in ("complete", "foreign")
        if case == "unmatched":
            return {}
        if case == "remote":
            return {"uid": "remote-1", "plateindex": "2"}
        return {"filename": "private.3mf", "plateindex": "001" if case == "invalid" else "12"}

    server = SimpleNamespace(
        work=None, instance="fixture", cloud=None, history=SimpleNamespace(selection=selection)
    )
    sample = mqtt_bridge.Broker(server, None, False).sample()
    assert "private" not in str(sample)
    session = reporting.Session(None, serial="test", version="1", ver="1")
    public = session.snapshot(sample, reporting.selection({"print_stats": None}))
    expected = {"state": state}
    if case in ("printing", "paused"):
        expected["plateindex"] = "12"
    assert public == {"print_stats": expected}


def test_no_queries_without_bound_device(monkeypatch):
    from unofficial.handover import mqtt_bridge

    record = profile()
    del record["focus_topic"]
    monkeypatch.setattr(bridge, "read", lambda _: record)
    with pytest.raises(ValueError, match="bound device topic"):
        mqtt_bridge.Broker(SimpleNamespace(), None, False, queries=True)


@pytest.mark.parametrize(
    "case",
    [
        "printing",
        "paused",
        "finished",
        "pending",
        "other",
        "unbound",
        "malformed",
        "native",
        "stale",
    ],
)
def test_studio_remote_plate_and_light_are_public_without_file_details(monkeypatch, case):
    from unofficial.handover import mqtt_bridge, reporting

    monkeypatch.setattr(bridge, "read", lambda _: profile())
    state = "paused" if case == "paused" else "complete" if case == "finished" else "printing"
    job = {
        "uid": "remote-9",
        "plateIndex": "2",
        "jobState": "started",
        "filename": "private.gcode.3mf",
    }
    if case == "other":
        job["uid"] = "another"
    if case == "pending":
        job["jobState"] = "downloading"
    if case == "malformed":
        job["plateIndex"] = "private"
    if case == "native":
        job["uid"] = "native"
    service = {"instance": "fixture", "job_uid": "remote-9"}
    if case == "stale":
        service["job_uid"] = None
    if case == "native":
        service["job_uid"] = "native"
    data = {
        "print_stats": {
            "state": state,
            "uid": "remote-9",
            "plateindex": "private",
            "filename": "private",
            "info": {"total_layer": 25, "current_layer": 2, "private": "secret"},
        },
        "plus4_handover": service,
        "output_pin caselight": {"value": 1, "private": "secret"},
    }
    cloud = None if case == "unbound" else SimpleNamespace(status=lambda: job)
    s = SimpleNamespace(work=None, instance="fixture", cloud=cloud)
    monkeypatch.setattr(
        bridge.printctl, "request", lambda *args, **kw: {"eventtime": 2, "status": data}
    )
    broker = mqtt_bridge.Broker(s, None, False)
    snap = broker.sample()
    session = reporting.Session(None, serial="fixture", version="1", ver="1")
    selected = reporting.selection({"print_stats": None, "output_pin caselight": None})
    values = session.snapshot(snap, selected)
    expected = {"state": state, "info": {"total_layer": 25, "current_layer": 2}}
    if case in ("paused", "printing"):
        expected["plateindex"] = "2"
    assert values == {"print_stats": expected, "output_pin caselight": {"value": 1}}
    assert "private" not in str(values) and "remote-9" not in str(values)


@pytest.mark.parametrize(
    "method", ["printer.info", "server.info", "printer.objects.list", "server.mqtt.mqtt_status"]
)
def test_bound_discovery_reads_only_public_process_state(object_channel, method):
    query, session, calls, status = object_channel
    status["webhooks"]["state_message"] = "private.gcode"
    status["private_sensor"] = {"temperature": 25}
    status["heater_bed"] = {"target": 0, "temperature": 22}
    status["extruder"] = {"private": True}
    assert query({}, method, params={"verbose": True})["error"]["code"] == -32602
    assert not calls
    result = query({}, method, "lookup", params={})["result"]
    if method == "printer.objects.list":
        names = result["objects"]
        assert set(names) >= {
            "heater_bed",
            "fan",
            "webhooks",
            "print_stats",
            "display_status",
            "fan_generic cooling_fan",
        }
        assert names == sorted(set(names))
        assert not {"plus4_handover", "extruder", "private_sensor", "configfile"} & set(names)
    elif method == "printer.info":
        assert result == {
            "state": "ready",
            "state_message": "",
            "hostname": "plus4-independent",
            "software_version": "plus4-independent",
        }
    elif method == "server.info":
        assert result["klippy_state"] == "ready" and result["klippy_connected"] is True
        assert result["components"] == ["klippy_apis", "mqtt"]
        assert result["moonraker_version"] == "plus4-independent"
    else:
        assert result == {"mqtt_status": "online"}
    assert not session.subscriptions and not session.objects
    session.instance = "prior"
    assert query({}, method, params={})["error"]["code"] == 409
    session.user = ""
    assert "error" in query({}, method, params={})


def test_bound_discovery_rejects_unknown_state_and_role_escalation(object_channel):
    query, _, calls, status = object_channel
    for method in (
        "machine.system_info",
        "server.files.list",
        "printer.gcode.script",
        "printer.print.start",
    ):
        assert query({}, method, params={})["error"]["code"] == -32601
    assert not calls
    status["webhooks"]["state"] = "private"
    assert "error" in query({}, "printer.info", params={})
    status["webhooks"]["state"] = "shutdown"
    assert query({}, "server.info", params={})["result"]["klippy_state"] == "shutdown"
