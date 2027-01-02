"""Stock remote print requests. No access to an external host or printer."""

import base64
import io
import json
import os
import queue
import shutil
import ssl
import subprocess
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from unofficial.handover import bridge_rpc, printctl, slicer
from unofficial.handover.job_library import Failure

START = "/printer/print/start"
STATUS = "/server/cloud/job"
JOB = b"PRINT_START BED=50 HOTEND=205\nM83\nPRINT_END\n"


@pytest.fixture
def bench(tmp_path, monkeypatch):
    state = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "standby", "filename": ""},
        "toolhead": {"print_time": 1.2, "homed_axes": "xyz", "position": [10, 10, 1, 0]},
        "virtual_sdcard": {"is_active": False, "file_path": None},
        "plus4_handover": {"instance": "a" * 32, "slot": None, "colour": None, "lanes": []},
    }
    called = []
    controls = []

    def query(work, method, **kw):
        if method == "plus4/remote_control":
            controls.append(kw)
            return {"accepted": kw["action"]}
        if method == "plus4/ownership":
            return {"profile": "c" * 64, "idle": True, "sealed": False}
        assert method == "objects/query"
        return {"eventtime": 42.0, "status": state}

    def operate(work, action, source=None, *, staged=None, remote=None):
        if staged:
            staged("tmp123.gcode")
        called.append((action, source.read_bytes() if source else None, remote))
        return {"accepted": action}

    monkeypatch.setattr(printctl, "request", query)
    monkeypatch.setattr(printctl, "operate", operate)
    library = tmp_path / "library"
    library.mkdir(mode=0o700)

    def server(origin, ca=None, control=True, **options):
        return slicer.Server(
            tmp_path,
            "a" * 64,
            port=0,
            control=control,
            job_origin=origin,
            job_ca=ca,
            library=library,
            **options,
        )

    return SimpleNamespace(server=server, state=state, called=called, controls=controls)


def params(origin, **changes):
    return dict(
        {"filename": "part.gcode", "uid": "job-71", "fileurl": origin + "/model?signed=private"},
        **changes,
    )


@pytest.fixture
def source(tmp_path):
    if os.name != "posix" or not shutil.which("openssl"):
        pytest.skip("Needs POSIX library locking and a disposable TLS certificate")
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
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
            str(cert),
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
    data = SimpleNamespace(
        body=JOB, requests=[], opened=threading.Event(), release=threading.Event(), status=200
    )
    data.release.set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            data.requests.append((self.path, json.loads(body), dict(self.headers)))
            self.send_response(data.status)
            self.send_header("Content-Length", str(len(data.body)))
            if data.status == 302:
                self.send_header("Location", data.origin + "/second")
            self.end_headers()
            self.wfile.write(data.body)

        def do_GET(self):
            data.requests.append((self.path, self.headers.get("X-Api-Key")))
            data.opened.set()
            data.release.wait(5)
            self.send_response(data.status)
            self.send_header("Content-Length", str(getattr(data, "length", len(data.body))))
            if data.status == 302:
                self.send_header("Location", data.origin + "/second")
            self.end_headers()
            self.wfile.write(data.body)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        http.socket = ctx.wrap_socket(http.socket, server_side=True)
        data.origin = "https://127.0.0.1:" + str(http.server_port)
        data.ca = cert
        worker = threading.Thread(target=http.serve_forever, args=(0.02,))
        worker.start()
        try:
            yield data
        finally:
            data.release.set()
            http.shutdown()
            worker.join()


def finish(server):
    server.cloud.worker.join(8)
    assert not server.cloud.worker.is_alive()
    return server.invoke("GET", STATUS, {})


def test_https_remote_job_progress_once_across_restarts(source, bench):
    source.release.clear()
    job = params(source.origin)
    with bench.server(source.origin, source.ca) as server:
        session = bridge_rpc.Session(server, live=True)
        server.events.connect(session)
        assert server.invoke("POST", START, job) == "ok"
        assert source.opened.wait(3) and not bench.called
        assert server.invoke("GET", STATUS, {})["jobState"] == "downloading"
        with pytest.raises(Failure):
            server.invoke("POST", START, dict(job, uid="second"))
        source.release.set()
        result = finish(server)
        assert result["jobState"] == "started" and result["uid"] == "job-71"
        assert source.requests == [("/model?signed=private", None)]
        [(action, body, remote)] = bench.called
        assert (action, body) == ("start", JOB) and remote["uid"] == "job-71"
        events = server.events.pending(session)
        assert events[0]["params"][0]["progress"] == "downloading_0%"
        assert events[-1]["params"] == [result]
        assert "private" not in json.dumps(events)
        assert not server.library.items(True)
    with bench.server(source.origin, source.ca) as server, pytest.raises(Failure):
        server.invoke("POST", START, job)
    assert len(source.requests) == 1


@pytest.mark.parametrize(
    "bad",
    [
        "http://bench",
        "https://user@host",
        "https://host/path",
        "https://host#fragment",
        "https://host:0",
        "https://host:65536",
        "https://host/",
        "https://host?token",
    ],
)
def test_invalid_origin(bad):
    with pytest.raises(ValueError):
        slicer.cloud.origin(bad)


@pytest.mark.parametrize(
    "change",
    [
        {"filename": "../part.gcode"},
        {"uid": "native"},
        {"uid": ""},
        {"uid": "../../token"},
        {"plateindex": 2},
        {"fileurl": "http://bench/model"},
        {"fileurl": "https://bench:123/job"},
        {"fileurl": "https://bench.evil.example/job"},
        {"fileurl": "https://bench//elsewhere"},
        {"fileurl": "https://bench/model\nignored"},
        {"fileurl": "https://bench/model#private"},
        {"consumable": [False]},
        {"consumable": [0, 1]},
        {"consumable": [-1, 2]},
    ],
)
def test_refuse_untrusted_or_unrelated_selection(change):
    base = slicer.cloud.origin("https://bench")
    with pytest.raises(Failure):
        slicer.cloud.selection(base, params("https://bench", **change), [])


@pytest.mark.parametrize(
    "reason",
    [
        "cancel",
        "move",
        "shutdown",
        "restart",
        "redirect",
        "truncated",
        "oversize",
        "tls",
        "invalid_plate",
        "close",
    ],
)
def test_failed_job_never_dispatches(source, bench, reason):
    source.release.clear()
    job = params(source.origin)
    if reason == "redirect":
        source.status = 302
    elif reason == "oversize":
        source.length = 2**30
    elif reason == "truncated":
        source.length = len(JOB) + 1
    elif reason == "invalid_plate":
        job["filename"] = "broken.3mf"
    with bench.server(source.origin, None if reason == "tls" else source.ca) as server:
        assert server.invoke("POST", START, job) == "ok"
        if reason != "tls":
            assert source.opened.wait(3)
        if reason == "cancel":
            assert server.invoke("POST", "/printer/print/cancel", {}) == "ok"
        if reason == "move":
            bench.state["toolhead"]["position"][0] += 1
        if reason == "shutdown":
            bench.state["webhooks"]["state"] = "shutdown"
        if reason == "restart":
            bench.state["plus4_handover"]["instance"] = "b" * 32
        if reason == "close":
            server.closing.set()
        source.release.set()
        server.cloud.worker.join(8)
        assert not server.cloud.busy()
        assert server.cloud.status()["jobState"] == "failed"
        assert "private" not in str(server.cloud.status())
        assert not bench.called and len(source.requests) <= 1
        assert not server.library.items(True)


@pytest.mark.parametrize("changed", [False, True])
def test_remote_job_mapping_binds_lanes_before_download(source, bench, changed):
    state = bench.state["plus4_handover"]
    state.update(slot="slot1", lanes=[1, 0], colour={"automatic": True})
    source.body = JOB.replace(b"M83", b"T0\nT1")
    source.release.clear()
    with bench.server(source.origin, source.ca, job_mapping=True) as server:
        job = params(source.origin, consumable="[0,1]")
        assert bridge_rpc.Session(server).call("printer.print.start", job) == "ok"
        assert source.opened.wait(3)
        if changed:
            state["lanes"].reverse()
        source.release.set()
        server.cloud.worker.join(8)
        if changed:
            assert server.cloud.status()["jobState"] == "failed"
            assert not bench.called
        else:
            assert server.cloud.status()["jobState"] == "started"
            assert bench.called[0][:2] == ("start-auto", JOB.replace(b"M83", b"T1\nT0"))


@pytest.mark.parametrize("jpeg", [False, True])
def test_rpc_plate_and_consumables(source, bench, jpeg):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Metadata/plate_1.gcode", b"wrong")
        z.writestr("Metadata/plate_2.gcode", JOB)
        if jpeg:
            image = pytest.importorskip("PIL.Image")
            cover = io.BytesIO()
            image.new("RGB", (33, 17), "red").save(cover, "JPEG")
            z.writestr("Metadata/plate_2.jpg", cover.getvalue())
        else:
            z.writestr("Metadata/plate_2.png", png)
    source.body = archive.getvalue()
    bench.state["plus4_handover"].update(slot="slot1", lanes=[1, 0], colour={"automatic": True})
    with bench.server(source.origin, source.ca) as server:
        session = bridge_rpc.Session(server)
        method = "printer.print.start"
        job = params(
            source.origin,
            filename="part.gcode.3mf",
            plateindex="2",
            need_extract=True,
            consumable=[1, 0, -1],
        )
        with pytest.raises(Failure):
            session.call(method, dict(job, consumable=[0, 1]))
        assert not source.requests
        assert session.call(method, job) == "ok"
        assert finish(server)["plateIndex"] == "2"
        assert session.call("server.cloud.job", {})["jobState"] == "started"
        assert bench.called[0][:2] == ("start-auto", JOB)
        assert bench.state["plus4_handover"]["lanes"] == [1, 0]
        bench.state["print_stats"].update(filename="tmp123.gcode", state="printing")
        query = session.call("printer.objects.query", {"objects": {"print_stats": ["plateindex"]}})
        assert query["status"]["print_stats"] == {"plateindex": "2"}
        if jpeg:
            with image.open(io.BytesIO(server.active_plate("2"))) as rendered:
                assert rendered.format == "PNG" and rendered.size == (33, 17)
        else:
            assert server.active_plate("2") == png
        with pytest.raises(Failure):
            server.active_plate("1")
        assert not server.library.items(False)
    with bench.server(source.origin, source.ca) as server, pytest.raises(Failure):
        server.active_plate("2")


def test_cancel_before_private_start_issues_barrier(source, bench, monkeypatch):
    waiting = threading.Event()
    release = threading.Event()
    actions = []
    query = printctl.request

    def ask(work, method, **kw):
        if method == "plus4/remote_barrier":
            assert kw["instance"] == "a" * 32
            actions.append("barrier")
            return {"accepted": True}
        return query(work, method, **kw)

    def submit(work, action, path=None, *, remote=None, staged=None):
        if action == "cancel":
            actions.append(action)
            return
        staged("tmp123.gcode")
        waiting.set()
        release.wait(3)
        raise RuntimeError("Rejected stale start")

    monkeypatch.setattr(printctl, "request", ask)
    monkeypatch.setattr(printctl, "operate", submit)
    with bench.server(source.origin, source.ca) as server:
        assert server.invoke("POST", START, params(source.origin)) == "ok"
        assert waiting.wait(3)
        try:
            assert server.invoke("POST", "/printer/print/cancel", {}) == "ok"
            assert actions == ["barrier", "cancel"]
        finally:
            release.set()
        assert finish(server)["jobState"] == "failed"


def test_large_job_keeps_terminal_event_available(source, bench):
    source.body = b";" + b" " * 2_000_000 + b"\n" + JOB
    with bench.server(source.origin, source.ca) as server:
        session = bridge_rpc.Session(server, live=True)
        server.events.connect(session)
        assert server.invoke("POST", START, params(source.origin)) == "ok"
        assert finish(server)["jobState"] == "started"
        events = list(session.notifications())
        assert events[-2]["params"][0]["jobState"] == "started"
        assert events[0]["params"][0]["progress"] == "downloading_0%"
        summaries = [
            event["params"][0]["data"]
            for event in events
            if event["method"] == "notify_cloud_job_state"
        ]
        assert summaries[0] == {"jobState": "downloading", "progress": "0%"}
        assert summaries[-1] == {"jobState": "started", "progress": "100%"}
        assert "private" not in json.dumps(summaries)


def test_tls_mqtt_to_https_and_matching_ack(tmp_path, source, bench, loopback_broker):
    import paho.mqtt.client as mqtt

    record = dict(
        loopback_broker,
        host="127.0.0.1",
        client_id="device",
        username="fixture",
        password="disposable",
        serial="bench",
        version="2",
        ver="v1",
        shard="test",
        user="operator",
        bound=True,
        mapping={"standby": ["summary", "idle"], "paused": ["summary", "paused"]},
        focus_topic="d/device",
    )
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    observer = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="app")
    observer.tls_set(ca_certs=record["ca"])
    observer.username_pw_set("fixture", "disposable")
    inbox = queue.Queue()
    ready = threading.Event()
    observer.on_connect = lambda c, *args: c.subscribe("up/test", qos=1)
    observer.on_subscribe = lambda *args: ready.set()
    observer.on_message = lambda c, u, m: inbox.put(json.loads(m.payload))
    observer.connect(record["host"], record["port"])
    observer.loop_start()

    def request(method, args, number):
        frame = {
            "serialNumber": "bench",
            "ts": int(time.time() * 1000),
            "event": "request",
            "data": {"jsonrpc": "2.0", "id": number, "method": method, "params": args},
        }
        observer.publish("d/device", json.dumps(frame), qos=1).wait_for_publish(3)
        while True:
            result = inbox.get(timeout=6)
            if result.get("event") == "ack":
                assert result["serialNumber"] == "bench" and result["data"]["id"] == number
                assert "private" not in str(result)
                return result["data"]

    try:
        assert ready.wait(4)
        model = tmp_path / "Plus4.json"
        model.write_text('{"sizes":[0.4]}')
        options = {
            "mqtt_profile": path,
            "mqtt_jobs": True,
            "mqtt_queries": True,
            "reconnect_job": True,
            "model_config": [model],
            "mqtt_models": True,
        }
        with bench.server(source.origin, source.ca, **options) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                assert inbox.get(timeout=5) == {"server": "online"}
                assert server.invoke("GET", "/server/mqtt/mqtt_status", {}) == {
                    "mqtt_status": "online"
                }
                assert (
                    request("printer.gcode.script", {"script": "G28"}, 1)["error"]["code"] == -32601
                )
                assert request("server.mqtt.model_config", {}, 12)["result"] == {
                    "Plus4": {"sizes": [0.4]}
                }
                selected = {"objects": {"print_stats": None}}
                assert request("printer.objects.subscribe", selected, 15)["result"] == {
                    "status": "ok"
                }
                assert request("printer.objects.query", selected, 16)["result"] == {
                    "eventtime": 42,
                    "status": {"print_stats": {"state": "standby"}},
                }
                assert request("printer.objects.subscribe", {"objects": {}}, 15)["result"] == {
                    "status": "ok"
                }
                server.history.stage(
                    "private.gcode",
                    {"filename": "private.3mf", "uuid": "1" * 32, "plateindex": "12"},
                )
                bench.state["print_stats"].update(state="paused", filename="private.gcode")
                assert request("printer.objects.query", selected, 18)["result"]["status"] == {
                    "print_stats": {"state": "paused", "plateindex": "12"}
                }
                bench.state["print_stats"].update(state="standby", filename="")
                assert request("printer.print.start", {"filename": "local.gcode"}, 2)["error"]
                assert not source.requests
                job = params(source.origin)
                assert request("printer.print.start", job, 3)["result"] == "ok"
                assert finish(server)["jobState"] == "started"
                assert request("server.cloud.job", {}, 4)["result"]["uid"] == "job-71"
                assert request("printer.print.start", job, 5)["error"]
                assert request("printer.print.cancel", {"uid": "wrong"}, 6)["error"]
                scope = {"uid": "job-71"}
                assert request("printer.print.pause", scope, 7)["result"] == "ok"
                assert request("printer.print.pause", scope, 7)["error"]
            finally:
                server.shutdown()
                thread.join(5)
                assert not thread.is_alive()
        active_remote(bench)
        for change in ({"user": "different"}, {"focus_topic": "d/other"}, {"serial": "other"}):
            path.write_text(json.dumps(dict(record, **change)))
            with bench.server(source.origin, source.ca, **options) as other:
                assert other.cloud.status() == {}
                with pytest.raises(Failure):
                    other.broker.dispatch("printer.print.resume", scope, 8)
        path.write_text(json.dumps(record))
        with bench.server(source.origin, source.ca, **options) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while inbox.get(timeout=5) != {"server": "online"}:
                    assert time.monotonic() < deadline
                bench.state["output_pin caselight"] = {"value": 1}
                fields = {"print_stats": ["plateindex"], "output_pin caselight": ["value"]}
                assert request("printer.objects.query", {"objects": fields}, 17)["result"][
                    "status"
                ] == {"print_stats": {"plateindex": "1"}, "output_pin caselight": {"value": 1}}
                restored = request("server.cloud.job", {}, 10)["result"]
                assert restored["uid"] == "job-71" and "filename" not in restored
                assert request("printer.print.pause", scope, 7)["error"]
                assert [req["action"] for req in bench.controls] == ["pause"]
                assert request("printer.print.resume", scope, 8)["result"] == "ok"
                assert request("printer.print.cancel", scope, 9)["result"] == "ok"
                assert [req["action"] for req in bench.controls] == ["pause", "resume", "cancel"]
                assert all(
                    req["uid"] == scope["uid"] and req["instance"] == "a" * 32
                    for req in bench.controls
                )
                assert len(source.requests) == len(bench.called) == 1
            finally:
                server.shutdown()
                thread.join(5)
                assert not thread.is_alive()
    finally:
        observer.disconnect()
        observer.loop_stop()


def test_old_cancel_cannot_cross_transfer_publication(source, bench, monkeypatch):
    with bench.server(source.origin, source.ca) as server:
        jobs = server.cloud
        assert server.invoke("POST", START, params(source.origin)) == "ok"
        assert finish(server)["jobState"] == "started"
        publish = jobs.publish

        def before_publish(state, progress, **fields):
            if state == "downloading" and progress == 0:
                with pytest.raises(Failure):
                    jobs.cancel("job-71")
            publish(state, progress, **fields)

        monkeypatch.setattr(jobs, "publish", before_publish)
        assert server.invoke("POST", START, params(source.origin, uid="job-72")) == "ok"
        assert finish(server)["jobState"] == "started"
        assert len(bench.called) == 2


def test_wled_explicit_strip_over_https(bench, source):
    opts = {"wled_strips": ["bench=" + source.origin], "wled_ca": source.ca}
    state = {"on": True, "ps": 4, "bri": 125, "seg": [{"id": 0, "ix": 45, "sx": 60}]}
    source.body = json.dumps({"info": {"leds": {"count": 27}}, "state": state}).encode()
    with bench.server(None, **opts) as server:
        call = bridge_rpc.Session(server).call
        expected = {
            "strip": "bench",
            "status": "on",
            "preset": 4,
            "brightness": 125,
            "intensity": 45,
            "speed": 60,
            "chain_count": 27,
            "error": None,
        }
        assert call("machine.wled.strips", {}) == {"strips": {"bench": expected}}
        assert call("machine.wled.get_strip", {"strip": "bench"}) == {"bench": expected}
        assert call("machine.wled.status", {"bench": None, "other": None}) == {
            "bench": expected,
            "other": {"error": "strip_not_found"},
        }
        assert source.requests == [("/json", None)] * 3
        for action, value in (("on", True), ("off", False), ("toggle", "t")):
            assert call("machine.wled." + action, {"bench": None}) == {"bench": expected}
            post, read = source.requests[-2:]
            assert post[:2] == ("/json/state", {"on": value}) and read == ("/json", None)
            assert "X-Api-Key" not in post[2]
        params = {
            "strip": "bench",
            "action": "control",
            "brightness": 60,
            "intensity": 15,
            "speed": 80,
        }
        assert call("machine.wled.post_strip", params) == {"bench": expected}
        assert source.requests[-2][1] == {
            "on": True,
            "bri": 60,
            "seg": [{"id": 0, "ix": 15, "sx": 80}],
        }
        for change in (
            {"url": "https://example.invalid"},
            {"brightness": True},
            {"speed": -9},
            {"preset": 2000},
            {"strip": "missing"},
        ):
            with pytest.raises((Failure, ValueError)):
                call("machine.wled.post_strip", dict(params, **change))
        count = len(source.requests)
        server.control = False
        with pytest.raises(Failure) as exc:
            call("machine.wled.off", {"bench": None})
        assert exc.value.status == 403 and len(source.requests) == count
        source.status = 302
        with pytest.raises(Failure):
            call("machine.wled.get_strip", {"strip": "bench"})
        assert len(source.requests) == count + 1 and not bench.called


def test_remote_announcement_feeds_survive_restart_and_bad_updates(bench, source):
    options = {"announcement_origin": source.origin, "announcement_ca": source.ca}
    source.body = b"""<rss><channel><item><guid>updates/new</guid>
        <title>New build</title><link>https://example.invalid/notice</link>
        <description>Example</description><category>normal</category>
        <pubDate>Sat, 02 Jan 2027 01:00:00 GMT</pubDate></item></channel></rss>"""
    with bench.server(None, **options) as server:
        call = bridge_rpc.Session(server).call
        for name in ("../secret", "https://example.invalid", "bad?query", None):
            with pytest.raises((ValueError, Failure)):
                call("server.announcements.post_feed", {"name": name})
        assert not source.requests
        assert call("server.announcements.post_feed", {"name": "Updates"}) == {
            "feed": "updates",
            "action": "added",
        }
        assert call("server.announcements.post_feed", {"name": "updates"})["action"] == "skipped"
        assert source.requests == [("/assets/updates.xml", None)]
        [entry] = call("server.announcements.list", {})["entries"]
        assert entry["entry_id"] == "updates/new" and entry["description"] == "Example"
        assert not call("server.announcements.update", {"subscriptions": ["updates"]})["modified"]
        call("server.announcements.dismiss", {"entry_id": "updates/new"})
        assert not call("server.announcements.list", {"include_dismissed": False})["entries"]
        source.status = 302
        with pytest.raises(Failure):
            call("server.announcements.update", {})
        assert len(source.requests) == 3
        assert call("server.announcements.list", {})["entries"][0]["dismissed"]
    with bench.server(None, **options) as server:
        call = bridge_rpc.Session(server).call
        assert call("server.announcements.feeds", {}) == {"feeds": ["plus4", "updates"]}
        assert call("server.announcements.list", {})["entries"] == [entry]
        source.status = 200
        old = source.body
        for body in (
            b"<!DOCTYPE rss>" + old,
            old.replace(b"https://", b"javascript:"),
            old.replace(b"updates/", b"plus4/"),
            b"x" * 70000,
        ):
            source.body = body
            with pytest.raises(Failure):
                call("server.announcements.update", {"subscriptions": ["updates"]})
            assert call("server.announcements.list", {})["entries"] == [entry]
        source.body = old.replace(b"updates/new", b"updates/latest")
        assert call("server.announcements.update", {})["modified"]
        assert call("server.announcements.list", {})["entries"][0]["entry_id"] == "updates/latest"
        assert call("server.announcements.delete_feed", {"name": "updates"}) == {
            "feed": "updates",
            "action": "removed",
        }
        with pytest.raises(Failure):
            call("server.announcements.delete_feed", {"name": "plus4"})
        assert call("server.announcements.list", {}) == {"entries": [], "feeds": ["plus4"]}
    with bench.server(None, **options) as server:
        assert server.announcements.feeds() == ["plus4"]
    assert not bench.called


def test_local_broker_controls_over_tls(tmp_path, bench, loopback_broker):
    import http.client
    from concurrent.futures import ThreadPoolExecutor

    from unofficial.handover import mqtt_report

    topic = "bench/status"

    def profile(name):
        path = tmp_path / name
        path.write_text(
            json.dumps(
                dict(
                    loopback_broker,
                    host="127.0.0.1",
                    client_id=name,
                    username="fixture",
                    password="disposable",
                    serial="bench",
                    version="2",
                    ver="v1",
                    shard=name,
                    user="operator",
                    bound=True,
                    focus_topic="d/fixture",
                    mapping={"standby": ["summary", "idle"]},
                )
            )
        )
        path.chmod(0o600)
        return path

    primary, alternate = profile("first"), profile("second")
    with bench.server(
        None,
        mqtt_profile=primary,
        mqtt_control=True,
        mqtt_servers=[f"lab={alternate}"],
        mqtt_publish=[topic],
        mqtt_subscribe=[topic, "bench/empty"],
    ) as server:

        def post(action, **params):
            conn = http.client.HTTPConnection(*server.server_address, timeout=8)
            try:
                conn.request(
                    "POST",
                    "/server/mqtt/" + action,
                    json.dumps(params),
                    {"X-Api-Key": "a" * 64, "Content-Type": "application/json"},
                )
                response = conn.getresponse()
                data = json.loads(response.read())
                return data["result"] if response.status == 200 else response.status
            finally:
                conn.close()

        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            online, offline = {"mqtt_status": "online"}, {"mqtt_status": "offline"}
            assert post("connect") == post("mqtt_status") == online
            assert post("server_change", server="")["result"] == "error"
            assert post("server_change", server="127.0.0.1")["result"] == "error"
            assert post("publish", topic="d/fixture") == 403
            assert post("subscribe", topic="bench/#") == 403
            assert post("publish?topic=bench/status&qos=1&retain=true", payload="ok") == {
                "topic": topic
            }
            assert post("subscribe?topic=bench/status&timeout=2") == {
                "topic": topic,
                "payload": "ok",
            }
            session = bridge_rpc.Session(server)
            for payload in ({"sample": [1, False, None]}, "plain text"):
                assert session.call(
                    "server.mqtt.publish",
                    {"topic": topic, "payload": payload, "qos": 1, "retain": True},
                ) == {"topic": topic}
                assert post("subscribe", topic=topic, qos=2, timeout=2) == {
                    "topic": topic,
                    "payload": payload,
                }
            assert post("subscribe", topic="bench/empty", timeout=0.35) == 504
            assert post("server_change", server="lab") == {"server": "lab"}
            assert server.broker.profile["shard"] == "second"
            with ThreadPoolExecutor(1) as worker:
                waiting = worker.submit(post, "subscribe", topic="bench/empty", timeout=4)
                deadline = time.monotonic() + 2
                while not server.broker.exchange.pending and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert post("subscribe", topic="bench/empty") == 409
                assert post("disconnect") == post("disconnect") == offline
                assert waiting.result(timeout=1) == 503
            assert post("publish", topic=topic) == 503
            assert post("connect") == online
            assert post("server_change", server="default") == {"server": "default"}
            assert server.broker.profile["shard"] == "first"
            assert post("disconnect") == offline
            mqtt_report.revocation(primary).touch()
            assert post("server_change", server="lab") == 503
            assert post("connect") == 503
            assert post("mqtt_status") == offline
            assert not bench.called
        finally:
            server.shutdown()
            thread.join()


def test_agent_broadcast_to_bound_user_over_tls(tmp_path, bench, loopback_broker):
    import paho.mqtt.client as mqtt

    connect = pytest.importorskip("websockets.sync.client").connect
    record = dict(
        loopback_broker,
        host="127.0.0.1",
        client_id="device",
        username="fixture",
        password="disposable",
        serial="bench",
        version="2",
        ver="v1",
        shard="test",
        user="operator",
        bound=True,
        mapping={"standby": ["summary", "idle"]},
    )
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    observer = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="app")
    observer.tls_set(ca_certs=record["ca"])
    observer.username_pw_set("fixture", "disposable")
    inbox = queue.Queue()
    ready = threading.Event()
    observer.on_connect = lambda c, *args: c.subscribe("u/operator", qos=1)
    observer.on_subscribe = lambda *args: ready.set()
    observer.on_message = lambda c, u, m: inbox.put(json.loads(m.payload))
    observer.connect(record["host"], record["port"])
    observer.loop_start()
    try:
        assert ready.wait(4)
        with bench.server(None, mqtt_profile=path, mqtt_agent_events=["fixture:ready"]) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while not server.broker.online and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert server.broker.online
                address = f"ws://127.0.0.1:{server.server_port}/websocket"
                with connect(address, proxy=None) as ws:

                    def send(method, args):
                        ws.send(
                            json.dumps(
                                {"id": 1, "jsonrpc": "2.0", "method": method, "params": args}
                            )
                        )
                        while True:
                            reply = json.loads(ws.recv(timeout=3))
                            if "id" in reply:
                                assert "result" in reply
                                return

                    send(
                        "server.connection.identify",
                        {
                            "client_name": "fixture",
                            "version": "1",
                            "url": "https://example.invalid",
                            "type": "agent",
                            "api_key": "a" * 64,
                        },
                    )
                    send("connection.send_event", {"event": "ready", "data": "local only"})
                    send("printer.connection.send_event_to_all", {"event": "unlisted"})
                    event = {"event": "ready", "data": {"count": 3}}
                    send("printer.connection.send_event_to_all", event)
                    frame = inbox.get(timeout=4)
                    assert frame["serialNumber"] == "bench"
                    assert frame["event"] == "notify_from_printer"
                    assert frame["data"] == {
                        "jsonrpc": "2.0",
                        "method": "notify_agent_event",
                        "params": [event],
                    }
                    assert not bench.called and not bench.controls
            finally:
                server.shutdown()
                thread.join(5)
    finally:
        observer.disconnect()
        observer.loop_stop()


def active_remote(bench, phase="paused"):
    bench.state["plus4_handover"]["job_uid"] = "job-71"
    bench.state["print_stats"].update(
        state=phase, filename="tmp123.gcode", total_duration=60, print_duration=57, filament_used=33
    )


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "printing",
        "opt_out",
        "not_enrolled",
        "service",
        "uid",
        "source",
        "finished",
        "shutdown",
        "origin",
        "missing_ledger",
        "wrong_revision",
        "trust",
        "storage_fault",
    ],
)
def test_bind_only_running_remote_job_after_restart(source, bench, change):
    with bench.server(source.origin, source.ca, reconnect_job=change != "not_enrolled") as server:
        if change == "storage_fault":
            with server.library.connect() as db:
                db.execute("""CREATE TRIGGER no_link BEFORE INSERT ON cloud_link
                    BEGIN SELECT RAISE(ABORT,'unavailable'); END""")
        assert server.invoke("POST", START, params(source.origin)) == "ok"
        result = finish(server)
        assert result["jobState"] == "started"
        with server.library.connect() as db:
            if change == "missing_ledger":
                db.execute("DELETE FROM cloud_requests")
            if change == "wrong_revision":
                db.execute("UPDATE runs SET revision='different'")
    active_remote(bench, "printing" if change == "printing" else "paused")
    if change == "service":
        bench.state["plus4_handover"]["instance"] = "b" * 32
    if change == "uid":
        bench.state["plus4_handover"]["job_uid"] = "other"
    if change == "source":
        bench.state["print_stats"]["filename"] = "tmp999.gcode"
    if change == "finished":
        bench.state["print_stats"]["state"] = "complete"
    if change == "shutdown":
        bench.state["webhooks"]["state"] = "shutdown"
    origin = source.origin if change != "origin" else "https://example.invalid"
    with bench.server(
        origin, source.ca if change != "trust" else None, reconnect_job=change != "opt_out"
    ) as server:
        assert server.invoke("GET", STATUS, {}) == (
            result if change in ("none", "printing") else {}
        )
        assert not server.cloud.busy()
        assert server.cloud.preview is None
    assert len(source.requests) == len(bench.called) == 1 and not bench.controls


def test_bound_status_report_isolated_failure_and_revocation(
    tmp_path, source, bench, loopback_broker, monkeypatch
):
    from unofficial.handover import dashboard, mqtt_report

    broker = dict(
        loopback_broker,
        host="127.0.0.1",
        client_id="device",
        username="fixture",
        password="disposable",
        serial="printer",
        version="test",
        ver="v1",
        shard="test",
        user="operator",
        bound=True,
        mapping={"standby": ["summary", "idle"]},
        focus_topic="d/device",
    )
    path = tmp_path / "broker.json"
    path.write_text(json.dumps(broker))
    config = tmp_path / "reports.json"
    config.write_text(
        json.dumps(
            {
                "origin": source.origin,
                "interfaces": ["wlan0", "eth0"],
                "region": "test",
                "ca": str(source.ca),
            }
        )
    )
    for file in (path, config):
        file.chmod(0o600)
    network = []
    monkeypatch.setattr(dashboard, "ip_snapshot", lambda: json.dumps(network))
    monkeypatch.setattr(
        mqtt_report,
        "sample",
        lambda work, *, studio_box_status, local_plate: {
            "eventtime": time.monotonic(),
            "status": bench.state,
        },
    )
    with bench.server(
        source.origin, source.ca, mqtt_profile=path, mqtt_jobs=True, device_report_profile=config
    ) as server:
        stop = threading.Event()
        worker = threading.Thread(target=server.broker.run, args=(stop,), daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 6
            while not server.broker.online and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.broker.online
            r = server.reporter
            r.tick(stop)
            assert not source.requests
            r.schedule.last -= 3601
            r.tick(stop)
            assert not source.requests
            network.append(
                {
                    "ifname": "eth0",
                    "operstate": "UP",
                    "link_type": "ether",
                    "address": "02:00:00:00:00:01",
                    "addr_info": [{"family": "inet", "local": "192.0.2.1", "scope": "global"}],
                }
            )
            for i, (status, body) in enumerate(
                [
                    (200, b'{"code":40004}'),
                    (302, b'{"code":40004}'),
                    (404, b"{}"),
                    (403, b'{"code":"40004"}'),
                    (403, b'{"code":40004}'),
                ],
                1,
            ):
                source.status = status
                source.body = body
                r.tick(stop)
                r.tick(stop)
                assert len(source.requests) == i
                route, report, headers = source.requests[-1]
                assert route == "/community/v1/device/status/report"
                assert report == {
                    "serialNumber": "printer",
                    "bind": True,
                    "region": "test",
                    "firmwareVersion": "test",
                    "ipAddress": "192.0.2.1",
                    "macAddress": "02:00:00:00:00:01",
                }
                assert (
                    "Authorization" not in headers
                    and "X-Api-Key" not in headers
                    and "disposable" not in str(headers)
                )
                if i < 5:
                    assert not stop.is_set() and server.broker.online
                    r.schedule.last -= 3601
            worker.join(4)
            assert stop.is_set() and not worker.is_alive() and not server.broker.online
            assert not server.closing.is_set() and server.server_info()["klippy_connected"]
            assert not bench.called and not bench.controls
            assert json.loads(path.read_bytes()) == broker
            assert mqtt_report.revocation(path).read_bytes() == b"unbound\n"
            with pytest.raises(ValueError, match="unbound"):
                mqtt_report.read(path)
        finally:
            stop.set()
            worker.join(5)


def test_print_notifier_delivers_only_selected_changes(tmp_path, source, bench):
    profile = tmp_path / "notice.json"
    profile.write_text(
        json.dumps(
            {
                "url": source.origin.replace("https:", "jsons:") + "/notify",
                "events": ["started", "complete"],
                "ca": str(source.ca),
            }
        )
    )
    profile.chmod(0o600)
    with bench.server(source.origin, source.ca, notifier_profile=profile) as server:
        info = server.invoke("GET", "/server/notifiers/list", {})
        assert info["notifiers"] == [
            {
                "name": "plus4",
                "url": "jsons://redacted",
                "events": ["started", "complete"],
                "title": "Plus4",
                "body": None,
                "body_format": "text",
                "attach": None,
            }
        ]
        assert "notifier" in server.server_info()["components"]
        source.status = 302
        bench.state["print_stats"].update(
            state="printing", filename="private.gcode", total_duration=4
        )
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            for _ in range(100):
                if source.requests:
                    break
                time.sleep(0.05)
            assert len(source.requests) == 1
            assert server.invoke("GET", "/server/info", {})["klippy_connected"]
            bench.state["print_stats"].update(state="complete")
            for _ in range(100):
                if len(source.requests) >= 2:
                    break
                time.sleep(0.05)
        finally:
            server.shutdown()
            thread.join(8)
            assert not thread.is_alive()
    assert [url for url, _, _ in source.requests] == ["/notify", "/notify"]
    assert [event for _, event, _ in source.requests] == [
        {"version": "1.0", "title": "Plus4", "type": "info", "message": name}
        for name in ("started", "complete")
    ]
    for _, _, headers in source.requests:
        assert not {"authorization", "x-api-key"} & {h.lower() for h in headers}
    assert not bench.called and not bench.controls
