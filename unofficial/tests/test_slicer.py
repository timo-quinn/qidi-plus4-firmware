"""Exercise stock slicer requests against an isolated loopback server."""

import http.client
import io
import json
import threading
import zipfile

import pytest

from unofficial.handover import printctl, slicer

JOB = b"PRINT_START BED=50 HOTEND=205\nM83\nPRINT_END\n"
KEY = "a" * 64


def upload(data=JOB, name="Cube 1.gcode", **fields):
    body = b""
    for field, value in {"root": "gcodes", **fields}.items():
        body += f'--sample\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
    body += (
        (
            f'--sample\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + data
        + b"\r\n--sample--\r\n"
    )
    return body


@pytest.fixture
def client(tmp_path, monkeypatch):
    status = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": "printing", "filename": "private.gcode"},
        "virtual_sdcard": {"progress": 0.35, "file_path": "/private/path"},
        "plus4_handover": {"instance": "session", "colour": None},
    }
    calls = []

    def query(work, method, **params):
        assert method == "objects/query"
        return {"eventtime": 42, "status": status}

    def operate(work, action, source=None):
        calls.append((action, source.read_bytes() if source else None))
        return {"accepted": action}

    monkeypatch.setattr(printctl, "request", query)
    monkeypatch.setattr(printctl, "operate", operate)
    with slicer.Server(tmp_path, KEY, port=0, control=True) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()

        def request(path, data=None, key=KEY):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            headers = {"X-Api-Key": key}
            if isinstance(data, bytes):
                headers["Content-Type"] = "multipart/form-data; boundary=sample"
            elif data is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(data)
            try:
                conn.request("GET" if data is None else "POST", path, data, headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        try:
            yield request, calls, status, server
        finally:
            server.shutdown()
            thread.join()


def test_slicer_probes_and_filtered_progress(client):
    request, calls, _, _ = client
    assert request("/api/version")[1]["api"]
    assert request("/server/info")[1]["result"]["moonraker_version"]
    path = "/printer/objects/query?print_stats=state&display_status=progress"
    assert request(path) == (
        200,
        {
            "result": {
                "eventtime": 42,
                "status": {
                    "print_stats": {"state": "printing"},
                    "display_status": {"progress": 0.35},
                },
            }
        },
    )
    assert request("/server/info", key="wrong")[0] == 401
    assert not calls


def test_store_start_and_control(client):
    request, calls, _, _ = client
    code, result = request("/server/files/upload", upload(path="shelf"))
    assert code == 201 and not result["print_started"] and not calls
    files = request("/server/files/list?root=gcodes")[1]["result"]
    assert files[0]["path"] == "shelf/Cube 1.gcode" and files[0]["size"] == len(JOB)
    assert request("/printer/print/start?filename=shelf%2FCube%201.gcode", {}) == (
        200,
        {"result": "ok"},
    )
    assert request("/printer/gcode/script", {"script": "PAUSE"})[0] == 200
    assert request("/printer/print/resume", {})[0] == 200
    assert request("/printer/print/cancel", {})[0] == 200
    assert calls == [("start", JOB), ("pause", None), ("resume", None), ("cancel", None)]


def test_select_plate_and_automatic_profile(client):
    request, calls, status, _ = client
    status["plus4_handover"]["colour"] = {"automatic": True}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Metadata/plate_1.gcode", b"wrong")
        z.writestr("Metadata/plate_2.gcode", JOB)
    body = upload(archive.getvalue(), "print.gcode.3mf", print="true", plateindex=2)
    code, reply = request("/server/files/upload", body)
    assert code == 201 and reply["print_started"] and calls == [("start-auto", JOB)]
    missing = upload(archive.getvalue(), "print.3mf", print="true", plateindex=3)
    assert request("/server/files/upload", missing)[0] == 400
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        upload(path="../bad"),
        upload(name="../bad.gcode"),
        upload(root="config"),
        upload(print="yes"),
        upload(name="bad.3mf"),
        upload()[:-5],
        upload(plateindex=2),
        upload(name="bad.cfg"),
        upload(data=b""),
    ],
)
def test_reject_invalid_upload_without_publishing(client, body):
    request, calls, _, _ = client
    assert request("/server/files/upload", body)[0] == 400
    assert not calls and not request("/server/files/list")[1]["result"]


def test_no_raw_commands_or_stale_authority(client):
    request, calls, status, server = client
    for raw in ("RESUME CONFIRM=FILAMENT_CHANGED", "G28", "PAUSE\nRESUME", "SET_PIN PIN=x VALUE=1"):
        assert request("/printer/gcode/script", {"script": raw})[0] == 400
    server.control = False
    assert request("/server/files/upload", upload(print="true"))[0] == 403
    server.control = True
    status["plus4_handover"]["instance"] = "other"
    assert request("/printer/print/resume", {})[0] == 409
    assert not calls


def test_opt_in_profile_import_is_atomic(client):
    request, calls, _, server = client
    server.studio_profile = True
    body = (
        b"PRINT_START BED=50 HOTEND=205 CHAMBER=0 EXTRUDER=0\n"
        b"SET_PRINT_STATS_INFO TOTAL_LAYER=1\nM83\nT0\nG1 X1 Y1 F1000\n"
        b"DISABLE_BOX_HEATER\nM141 S0\nM140 S0\nDISABLE_ALL_SENSOR\n"
        b"G1 E-3 F1800\nG0 Z8 F600\nUNLOAD_FILAMENT T=0\nG0 Y290 F12000\n"
        b"G0 X90 Y290 F12000\nG1 Z150 F600\nM104 S0\n"
    )
    assert request("/server/files/upload", upload(body))[0] == 201
    assert request("/server/files/upload", upload(body[:-10], print="true"))[0] == 400
    assert not calls
    assert request("/printer/print/start", {"filename": "Cube 1.gcode"})[0] == 200
    [(mode, loaded)] = calls
    assert mode == "start" and loaded.endswith(b"PRINT_END\n") and b"EXTRUDER=" not in loaded
    assert b"UNLOAD_FILAMENT" not in loaded and b"G1 X1 Y1" in loaded


def test_interleaved_upload_cannot_block_cancellation(client):
    request, calls, status, server = client
    with server.exclusive():
        assert request("/server/files/upload", upload(print="true"))[0] == 409
        assert request("/printer/print/cancel", {})[0] == 200
    assert calls == [("cancel", None)]
    status["plus4_handover"]["colour"] = {"automatic": False}
    assert request("/server/files/upload", upload(print="true"))[0] == 201
    assert calls[-1] == ("start-colour", JOB)
