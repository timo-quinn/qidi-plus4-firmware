"""Stock remote print requests. No access to an external host or printer."""

import io
import json
import os
import shutil
import ssl
import subprocess
import threading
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

    def query(work, method, **kw):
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

    def server(origin, ca=None, control=True):
        return slicer.Server(
            tmp_path,
            "a" * 64,
            port=0,
            control=control,
            job_origin=origin,
            job_ca=ca,
            library=library,
        )

    return SimpleNamespace(server=server, state=state, called=called)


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


def test_rpc_plate_and_consumables(source, bench):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Metadata/plate_1.gcode", b"wrong")
        z.writestr("Metadata/plate_2.gcode", JOB)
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
        events = server.events.pending(session)
        assert events[-1]["params"][0]["jobState"] == "started"
        assert events[0]["params"][0]["progress"] == "downloading_0%"
