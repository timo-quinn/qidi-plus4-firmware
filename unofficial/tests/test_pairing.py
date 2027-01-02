"""Synthetic Link enrolment. No vendor device, account or signing material."""

import io
import json
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from unofficial.handover import accessories, mqtt_report, pairing, printctl, rehearsal, slicer
from unofficial.tests.test_panel_thumbnails import unpack


def test_event_boundaries_and_limits():
    stream = b": tick\r\n\r\nevent: user_info\r\ndata: {\r\ndata: }\r\n\r\nevent: bind_success\ndata: {}\n\n"
    assert list(pairing.events(io.BytesIO(stream))) == [
        ("user_info", "{\n}"),
        ("bind_success", "{}"),
    ]
    for invalid in (
        b"event: a\nevent: b\n\n",
        b"data: unclosed\n",
        b"data: " + b"x" * 65536 + b"\n\n",
        b"data: \xff\n\n",
    ):
        with pytest.raises(ValueError):
            list(pairing.events(io.BytesIO(invalid)))


def check_code(frames, code):
    import qrcode
    from PIL import Image

    wire = b"".join(f[len(b'cp0.write("') : -5] for f in frames if f.startswith(b'cp0.write("'))
    pixels = unpack(wire)
    assert len(pixels) == 256**2 and set(pixels) == {0, 65535}
    url = (
        "https://download_aliyun.qidi3dprinter.com/#/?api=CN&model=X-PLUS4&regin=NA&sn=bench&v=1&ver=01.02.01.03&t="
        + code
        + "&deviceName=QIDI_PRINTER"
    )
    qr = qrcode.QRCode(border=4)
    qr.add_data(url)
    matrix = qr.get_matrix()
    scale = 256 // len(matrix)
    start = (256 - len(matrix) * scale) // 2 + scale // 2
    for y, row in enumerate(matrix):
        for x, black in enumerate(row):
            assert (pixels[(start + scale * y) * 256 + start + scale * x] == 0) == black
    if shutil.which("zbarimg"):
        image = Image.frombytes("L", (256, 256), bytes(v >> 8 for v in pixels))
        png = io.BytesIO()
        image.save(png, "PNG")
        decoded = subprocess.run(
            ["zbarimg", "--quiet", "--raw", "-"],
            input=png.getvalue(),
            capture_output=True,
            timeout=4,
            check=True,
        )
        assert decoded.stdout.decode().strip() == url


@pytest.fixture
def bench(tmp_path, loopback_broker, monkeypatch):
    state = SimpleNamespace(
        code=secrets.token_hex(14),
        token=secrets.token_urlsafe(32),
        calls=[],
        signed=[],
        grant=threading.Event(),
        ack=threading.Event(),
        errors=[],
        fault=None,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                state.calls.append(self.path)
                assert self.headers["X-Signature"] == "synthetic"
                assert self.headers["X-DeviceType"] == "QD_PLUS4"
                assert state.signed[-1] == (self.path, body)
                if self.path == "/auth/v1/device/bind/callback":
                    assert self.headers["Authorization"] == "Bearer " + state.token
                    assert json.loads(body) == {
                        "serialNumber": "bench",
                        "bind": True,
                        "ipAddress": "192.0.2.1",
                        "macAddress": "02:00:00:00:00:01",
                        "firmwareVersion": "test",
                        "region": "NA",
                        "directMqtt": True,
                    }
                    self.send_response(401 if state.fault == "callback" else 200)
                    if state.fault == "truncated":
                        self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b'{"code":false}' if state.fault == "negative" else b"{}")
                    state.ack.set()
                    return
                assert "Authorization" not in self.headers
                assert json.loads(body) == {"serialNumber": "bench"}
                if self.path == "/auth/v1/device/get/bindCode":
                    self.send_response(302 if state.fault == "redirect" else 200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Location", "/untrusted")
                    self.end_headers()
                    self.wfile.write(json.dumps({"data": state.code}).encode())
                    return
                assert self.path == "/auth/v1/get/bind/status"
                assert self.headers["Accept"] == "text/event-stream"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                self.wfile.write(b": opened\n\n")
                if not state.grant.wait(8):
                    return

                def emit(event, data):
                    self.wfile.write(
                        ("event: " + event + "\r\ndata: " + json.dumps(data) + "\r\n\r\n").encode()
                    )
                    self.wfile.flush()

                if state.fault == "invalid":
                    emit("qr_invalid", {})
                    return
                success = {
                    "mqttIp": "untrusted.example" if state.fault == "broker" else "127.0.0.1",
                    "mqttAccount": "fixture",
                    "mqttPassword": "disposable",
                }
                if state.fault == "early":
                    emit("bind_success", success)
                    return
                if state.fault == "identity":
                    success["userId"] = "other"
                if state.fault == "serial":
                    success["serialNumber"] = "other-printer"
                emit("qr_used", {})
                emit(
                    "user_info",
                    {"userId": "viewer", "token": state.token, "nickname": "private", "avatar": ""},
                )
                if state.ack.wait(4):
                    emit("bind_success", success)
            except OSError:
                pass
            except (AssertionError, KeyError, ValueError, TypeError) as exc:
                state.errors.append(type(exc).__name__)

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    mqtt = root / "mqtt.json"
    setup = root / "setup.json"
    report = root / "report.json"
    signer = tmp_path / "signer"
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as endpoint,
        socket.socket(socket.AF_UNIX) as signing,
    ):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(loopback_broker["ca"], tmp_path / "broker-key.pem")
        endpoint.socket = tls.wrap_socket(endpoint.socket, server_side=True)
        signing.bind(str(signer))
        signing.listen()
        signing.settimeout(0.1)
        done = threading.Event()

        def sign():
            while not done.is_set():
                try:
                    peer, _ = signing.accept()
                except TimeoutError:
                    continue
                with peer, peer.makefile("rb") as src:
                    msg = json.loads(src.readline())
                    state.signed.append((msg["path"], msg["body"].encode()))
                    reply = {
                        "X-Signature": "synthetic",
                        "X-Timestamp": "1234",
                        "X-Nonce": "fixture",
                        "X-DeviceId": "bench",
                        "X-Timezone": "UTC",
                    }
                    if state.fault == "header":
                        reply["Host"] = "untrusted.example"
                    peer.sendall(json.dumps(reply).encode() + b"\n")

        service = threading.Thread(target=endpoint.serve_forever, args=(0.02,))
        signing_worker = threading.Thread(target=sign)
        origin = "https://127.0.0.1:" + str(endpoint.server_port)
        report.write_text(
            json.dumps(
                {
                    "origin": origin,
                    "ca": loopback_broker["ca"],
                    "region": "NA",
                    "interfaces": ["eth0"],
                }
            )
        )
        setup.write_text(
            json.dumps(
                {
                    "signer": str(signer),
                    "broker": {
                        "host": "127.0.0.1",
                        **loopback_broker,
                        "client_id": "unit",
                        "serial": "bench",
                        "version": "test",
                        "ver": "one",
                        "shard": "test",
                        "mapping": {"standby": ["summary", "idle"]},
                    },
                }
            )
        )
        for path in (report, setup):
            path.chmod(0o600)
        state.settings = {
            "mqtt_profile": mqtt,
            "device_report_profile": report,
            "panel_pairing": setup,
            "panel_network": True,
            "network_interfaces": ["eth0"],
            "control": True,
            "port": 0,
        }
        state.work = tmp_path
        state.mqtt = mqtt
        state.status = {
            "webhooks": {"state": "ready"},
            "plus4_panel": {"profile": "2.1.3", "instance": "c" * 32, "job": 0},
            "plus4_handover": {"instance": "a" * 32, "colour": None, "panel": "connected"},
            "print_stats": {"state": "standby"},
            "virtual_sdcard": {"is_active": False},
            "pause_resume": {"is_paused": False},
            "extruder": {"temperature": 21},
            "heater_bed": {"temperature": 21},
            "temperature_sensor chamber_probe": {"temperature": 20},
        }

        def read(work, method, **kw):
            assert method == "objects/query"
            return {"status": state.status, "eventtime": time.monotonic()}

        monkeypatch.setattr(printctl, "request", read)
        monkeypatch.setattr(
            accessories,
            "time",
            SimpleNamespace(
                clock_gettime=lambda c: time.monotonic(),
                CLOCK_MONOTONIC_RAW=14,
                monotonic=time.monotonic,
            ),
        )
        monkeypatch.setattr(
            slicer.dashboard,
            "links",
            lambda interfaces: {
                "eth0": {
                    "mac_address": "02:00:00:00:00:01",
                    "ip_addresses": [
                        {"family": "ipv4", "is_link_local": False, "address": "192.0.2.1"}
                    ],
                }
            },
        )
        service.start()
        signing_worker.start()
        try:
            yield state
        finally:
            state.grant.set()
            done.set()
            endpoint.shutdown()
            service.join()
            signing_worker.join()
            assert not state.errors


def wait(condition):
    deadline = time.monotonic() + 6
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.025)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "early",
        "invalid",
        "redirect",
        "header",
        "broker",
        "callback",
        "leave",
        "sleep",
        "busy",
        "network-change",
        "revoked",
        "identity",
        "serial",
        "negative",
        "truncated",
        "expired",
        "no-display",
        "collision",
    ],
)
def test_link_panel_to_broker(bench, fault, capsys, monkeypatch):
    bench.fault = fault
    with slicer.Server(bench.work, "b" * 64, **bench.settings) as server:
        session = accessories.panel_session()

        def cycle(page, widget=None, nav=None):
            server.refresh_panel()
            return rehearsal.panel_cycle(bench.work, session, page, widget, nav)["frames"]

        cycle(3)
        assert b"vis b20,1\xff\xff\xff" in cycle(3, 1, 62)
        assert not bench.calls
        assert b"page 28\xff\xff\xff" in cycle(62, 20, 28)
        if fault in ("redirect", "header"):
            wait(lambda: server.pairing.phase == "failed")
            assert not bench.mqtt.exists() and len(bench.calls) <= 1
            return
        wait(lambda: server.pairing.phase == "scan")
        if fault == "no-display":
            bench.grant.set()
            wait(lambda: server.pairing.phase == "failed")
            assert len(bench.calls) == 2 and not bench.mqtt.exists()
            return
        frames = []
        for _ in range(12):
            frames += cycle(28)
            if b"vis cp0,1\xff\xff\xff" in frames:
                break
        assert any(f.startswith(b'cp0.write("') for f in frames)
        assert b"vis cp0,1\xff\xff\xff" in frames
        if not fault:
            check_code(frames, bench.code)
        wait(lambda: server.pairing.visible)
        assert bench.code not in (bench.work / "panel-library.json").read_text()
        if fault == "leave":
            assert b"cp0.close()\xff\xff\xff" in cycle(28, 9, 62)
            wait(lambda: server.pairing.phase == "cancelled")
        elif fault == "sleep":
            assert not rehearsal.panel_cycle(bench.work, session, None, power="sleep")["frames"]
            wait(lambda: server.pairing.phase == "cancelled")
            woke = rehearsal.panel_cycle(bench.work, session, 28, None, 3, power="wake")
            assert b"cp0.close()\xff\xff\xff" in woke["frames"]
            assert woke["page"] == 3 and not bench.ack.is_set()
        elif fault == "busy":
            bench.status["print_stats"]["state"] = "printing"
        elif fault == "network-change":
            monkeypatch.setattr(slicer.dashboard, "links", lambda interfaces: {})
        elif fault == "revoked":
            mqtt_report.revocation(bench.mqtt).write_text("unbound\n")
        elif fault == "collision":
            bench.mqtt.write_bytes(b"keep")
        elif fault == "expired":
            server.pairing.deadline = time.monotonic() - 1
            server.refresh_panel()
        bench.grant.set()
        wait(lambda: server.pairing.phase in ("paired", "failed", "cancelled", "expired"))
        assert not server.pairing.image().exists()
        if fault:
            assert server.broker is None
            if fault == "collision":
                assert bench.mqtt.read_bytes() == b"keep"
            else:
                assert not bench.mqtt.exists()
            if fault in ("expired", "revoked", "busy", "network-change", "collision", "leave"):
                assert not bench.ack.is_set()
        else:
            assert server.pairing.phase == "paired"
            assert len(bench.signed) == len(bench.calls) == 3
            assert bench.mqtt.stat().st_mode & 0o777 == 0o600
            profile = mqtt_report.read(bench.mqtt)
            assert profile["user"] == "viewer" and profile["bound"]
            assert bench.token not in bench.mqtt.read_text()
            frames = cycle(28, None, 105)
            assert b"cp0.close()\xff\xff\xff" in frames
            assert b't8.txt="private"\xff\xff\xff' in frames
            cycle(105, 8, 107)
            cycle(107, 1, 105)
            assert not mqtt_report.revocation(bench.mqtt).exists()
            cycle(105, 4, 32)
            assert b't6.txt="private"\xff\xff\xff' in cycle(32, 1, 62)
            cycle(62, 20, 105)
            assert b't6.txt="private"\xff\xff\xff' in cycle(105, 9, 62)
            worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                wait(lambda: server.broker and server.broker.online)
                assert not server.broker.jobs and not server.broker.local_control
            finally:
                server.shutdown()
                worker.join()
    if not fault:
        with slicer.Server(bench.work, "b" * 64, **bench.settings) as restarted:
            assert restarted.broker.profile == profile and restarted.pairing.phase == "paired"
            server = restarted
            session = accessories.panel_session()
            cycle(3)
            cycle(3, 1, 62)
            cycle(62, 20, 105)
            worker = threading.Thread(target=server.serve_forever, args=(0.02,))
            worker.start()
            try:
                wait(lambda: server.broker.online)
                # A forged confirmation without opening the prompt has no effect.
                server.panel_request(
                    json.dumps(
                        ["f" * 32, time.monotonic(), "c" * 32, "pair-drop", server.pairing.request]
                    ).encode()
                )
                assert server.panel_response[1] == "declined" and server.broker.online
                with monkeypatch.context() as patch:
                    patch.setattr(server.reporter, "marker", bench.work / "missing" / "marker")
                    cycle(105, 8, 107)
                    cycle(107, 0, 105)
                    wait(lambda: server.pairing.snapshot()[3] == "Retry logout")
                    assert b't8.txt="Retry logout"\xff\xff\xff' in cycle(105)
                    assert (
                        not server.broker.online and not mqtt_report.revocation(bench.mqtt).exists()
                    )
                cycle(105, 8, 107)
                cycle(107, 0, 105)
                wait(lambda: server.pairing.phase == "revoked")
                assert b"vis t6,0\xff\xff\xff" in cycle(105, None, 62)
                assert not server.broker.online
                assert mqtt_report.revocation(bench.mqtt).is_file()
            finally:
                server.shutdown()
                worker.join()
        with slicer.Server(bench.work, "b" * 64, **bench.settings) as after:
            assert after.broker is None and after.pairing.phase == "revoked"
            assert after.invoke("GET", "/server/mqtt/mqtt_status", {}) == {"mqtt_status": "offline"}
        assert len(bench.calls) == 3
    output = str(capsys.readouterr())
    assert bench.token not in output and bench.code not in output


def test_pairing_permissions_and_late_activation(bench):
    for denied in (
        {"control": False},
        {"panel_network": False},
        {"mqtt_jobs": True},
        {"mqtt_queries": True},
    ):
        with pytest.raises(ValueError):
            slicer.Server(bench.work, "b" * 64, **{**bench.settings, **denied})
    model = bench.work / "public.json"
    model.write_text("{}")
    with slicer.Server(bench.work, "b" * 64, model_config=[model], **bench.settings) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        try:
            assert server.broker is None
            session = accessories.panel_session()

            def cycle(page, widget=None, target=None):
                server.refresh_panel()
                rehearsal.panel_cycle(bench.work, session, page, widget, target)

            cycle(3)
            cycle(3, 1, 62)
            cycle(62, 20, 28)
            wait(lambda: server.pairing.phase == "scan")
            for _ in range(12):
                cycle(28)
                if server.pairing.visible:
                    break
            wait(lambda: server.pairing.visible)
            bench.grant.set()
            wait(lambda: server.broker and server.broker.online)
            assert server.pairing.phase == "paired"
            # If the directory sync fails after creation, the marker may not
            # survive power loss. A retry must sync it even if it already exists.
            cycle(28, None, 105)
            cycle(105, 8, 107)
            sync = pairing.device_report.sync_parent
            with patch.object(pairing.device_report, "sync_parent", side_effect=OSError):
                cycle(107, 0, 105)
                wait(lambda: server.pairing.snapshot()[3] == "Retry logout")
            assert mqtt_report.revocation(bench.mqtt).exists()
            cycle(105, 8, 107)
            with patch.object(pairing.device_report, "sync_parent", wraps=sync) as synced:
                cycle(107, 0, 105)
                wait(lambda: server.pairing.phase == "revoked")
                synced.assert_called_once_with(mqtt_report.revocation(bench.mqtt))
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("outcome", ["ok", "router", "tls", "back", "changed", "tab", "sleep"])
def test_network_diagnostics_without_account(bench, monkeypatch, outcome):
    # Use the loopback HTTPS endpoint without sending any application data.
    profile = bench.settings["device_report_profile"]
    options = {"panel_network_test": profile, "network_interfaces": ["eth0"], "port": 0}
    with pytest.raises(ValueError, match="panel-network-test"):
        slicer.Server(bench.work, "b" * 64, panel_network=True, **options)
    with pytest.raises(ValueError, match="panel-network-test"):
        slicer.Server(bench.work, "b" * 64, control=True, **options)
    if outcome == "tls":
        settings = json.loads(profile.read_text())
        del settings["ca"]
        profile.write_text(json.dumps(settings))
    links = slicer.dashboard.links(["eth0"])
    address = links["eth0"]["ip_addresses"][0]
    address["address"] = "127.0.0.1"
    monkeypatch.setattr(slicer.dashboard, "links", lambda interfaces: links)
    seen = []
    waiting = threading.Event()
    resume = threading.Event()

    def router(interface):
        seen.append(interface)
        waiting.set()
        assert resume.wait(4)
        if outcome == "router":
            raise OSError
        return 12

    monkeypatch.setattr(pairing.device_report, "gateway_latency", router)
    with slicer.Server(bench.work, "b" * 64, control=True, panel_network=True, **options) as server:
        session = accessories.panel_session()

        def cycle(page, widget=None, target=None):
            server.host.network_due = 0
            server.refresh_panel()
            return rehearsal.panel_cycle(bench.work, session, page, widget, target)["frames"]

        cycle(3)
        assert b"vis b22,1\xff\xff\xff" in cycle(3, 1, 62)
        assert not seen
        frames = cycle(62, 22, 106)
        assert b"q0.picc=355\xff\xff\xff" in frames and b"vis t12,1\xff\xff\xff" in frames
        try:
            assert waiting.wait(2)
            assert b"vis gm0,1\xff\xff\xff" in cycle(106)
            if outcome in ("back", "tab", "sleep"):
                if outcome == "sleep":
                    assert not rehearsal.panel_cycle(bench.work, session, None, power="sleep")[
                        "frames"
                    ]
                elif outcome == "tab":
                    cycle(106, 3, 31)
                else:
                    cycle(106, 9, 62)
                wait(lambda: server.network_test.cancelled.is_set())
            if outcome == "changed":
                address["address"] = "192.0.2.4"
        finally:
            resume.set()
        wait(lambda: not server.network_test.worker.is_alive())
        assert seen == ["eth0"] and not bench.calls and not bench.signed
        if outcome in ("back", "changed", "tab", "sleep"):
            if outcome == "changed":
                cycle(106, None, 62)
            assert server.network_test.result[2] is None
            return
        frames = cycle(106)
        if outcome == "router":
            assert b"vis t16,1\xff\xff\xff" in frames
        else:
            assert b't9.txt="(12ms)"\xff\xff\xff' in frames
        if outcome == "tls":
            assert b"vis t17,1\xff\xff\xff" in frames
        else:
            assert any(f.startswith(b't15.txt="(') and b"ms)" in f for f in frames)
        assert b"vis gm1,0\xff\xff\xff" in frames
        cycle(106, 9, 62)
        assert not bench.mqtt.exists()


def test_gateway_echo_uses_only_one_matching_default_route(monkeypatch):
    checks = pairing.device_report
    monkeypatch.setattr(checks.shutil, "which", lambda name, path: "/bin/" + name)
    default = {"dst": "default", "dev": "wlan0", "gateway": "192.0.2.1"}
    with patch.object(checks.subprocess, "check_output") as run:
        for routes in (
            [],
            [default, default],
            [dict(default, dev="eth0")],
            [dict(default, dst="192.0.2.0/24")],
            [dict(default, gateway="224.0.0.1")],
            [dict(default, gateway="gateway.example")],
            [dict(default, gateway="127.0.0.1")],
        ):
            run.return_value = json.dumps(routes).encode()
            with pytest.raises(ValueError):
                checks.gateway_latency("wlan0")
            run.assert_called_once()
            run.reset_mock()
        for value, expected in ((b"time=2.84 ms", 3), (b"time<1 ms", 1)):
            run.side_effect = [json.dumps([default]).encode(), b"from gateway: " + value]
            assert checks.gateway_latency("wlan0") == expected
            assert run.call_args_list[0][0][0] == [
                "/bin/ip",
                "-json",
                "-4",
                "route",
                "show",
                "default",
                "dev",
                "wlan0",
            ]
            assert run.call_args_list[1][0][0] == [
                "/bin/ping",
                "-4",
                "-n",
                "-c",
                "1",
                "-W",
                "1",
                "-I",
                "wlan0",
                "192.0.2.1",
            ]
            run.reset_mock()
        run.side_effect = [json.dumps([default]).encode(), b"bad reply"]
        with pytest.raises(ValueError):
            checks.gateway_latency("wlan0")
