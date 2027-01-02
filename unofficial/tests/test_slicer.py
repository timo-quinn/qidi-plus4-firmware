"""Exercise stock slicer requests against an isolated loopback server."""

import base64
import http.client
import io
import json
import os
import sqlite3
import threading
import zipfile
from types import SimpleNamespace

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
        if method == "plus4/ownership":
            assert params["action"] == "inspect"
            return {"profile": status.get("profile", "0" * 64)}
        assert method == "objects/query"
        return {"eventtime": 42, "status": status}

    def operate(work, action, source=None, *, staged=None):
        if staged:
            staged(f"tmp{len(calls)}.gcode")
        calls.append((action, source.read_bytes() if source else None))
        return {"accepted": action}

    monkeypatch.setattr(printctl, "request", query)
    monkeypatch.setattr(printctl, "operate", operate)
    with slicer.Server(tmp_path, KEY, port=0, control=True) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()

        def request(path, data=None, key=KEY, method=None):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            headers = {"X-Api-Key": key}
            if isinstance(data, bytes):
                headers["Content-Type"] = "multipart/form-data; boundary=sample"
            elif data is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(data)
            try:
                conn.request(method or ("GET" if data is None else "POST"), path, data, headers)
                response = conn.getresponse()
                body = response.read()
                if response.status == 201 and path == "/api/files/local":
                    assert (
                        response.getheader("Location")
                        == json.loads(body)["files"]["local"]["refs"]["resource"]
                    )
                return response.status, json.loads(body) if response.getheader(
                    "Content-Type"
                ) == "application/json" else body
            finally:
                conn.close()

        try:
            yield request, calls, status, server
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(os.name != "posix", reason="Linux directory descriptors")
def test_managed_usb_requests_and_mount_replacement(client, tmp_path, monkeypatch):
    from unofficial.handover import usb

    request, calls, status, server = client
    root = tmp_path / "station"
    jobs = root / "trusted"
    jobs.mkdir(parents=True)
    (jobs / "model.gcode").write_bytes(JOB)
    table = f"/dev/disk/by-id/usb-example-part1 {root} vfat noauto,user,ro,nodev,nosuid,noexec 0 0"
    commands = []
    device = [None]
    mounted = [None]

    def records():
        if not mounted[0]:
            return ""
        return f"{mounted[0]} 2 8:1 / {root} ro,nosuid,nodev,noexec - vfat /dev/sda1 ro"

    def action(name, target):
        assert target == root
        commands.append(name)
        mounted[0] = 10 if name == "mount" else None

    monkeypatch.setattr(usb, "fstab", lambda: table)
    monkeypatch.setattr(usb, "mount_table", records)
    monkeypatch.setattr(usb, "mount_command", action)
    monkeypatch.setattr(usb, "device_number", lambda path: device[0])
    monkeypatch.setattr(usb, "mount_id", lambda fd: mounted[0])
    api = "/machine/usb/"
    assert request(api + "status")[0] == 403
    server.usb = usb.Media(jobs, server, root)
    media = server.usb
    media.refresh()
    assert not media.online and not media.versions and not commands
    assert request(api + "status")[1]["result"] == {
        "state": "absent",
        "online": False,
        "token": None,
    }
    assert request(api + "mount", {"device": "elsewhere"})[0] == 400 and not commands
    assert request(api + "status", key="bad")[0] == 401
    device[0] = "8:1"
    media.refresh()
    assert commands == ["mount"] and media.online
    name = "USB/model.gcode"
    assert request("/server/files/gcodes/" + name) == (200, JOB)
    revision = media.versions[name][0]
    result = request(
        "/server/jsonrpc", {"jsonrpc": "2.0", "id": 1, "method": "machine.usb.status"}
    )[1]["result"]
    assert result["online"] and result["state"] == "mounted" and result["token"]
    token = result["token"]
    with media.lock:
        assert request(api + "eject", {"token": token})[0] == 409
    assert request(api + "eject", {"token": "stale"})[0] == 409
    assert request(api + "eject", {"token": token})[1]["result"]["state"] == "ejected"
    assert commands == ["mount", "umount"] and not media.online and not media.versions
    assert request("/server/files/list")[1]["result"] == []
    media.refresh()
    assert not media.online and commands == ["mount", "umount"]
    assert request(api + "mount", {})[1]["result"]["online"]
    assert (
        media.versions[name][0] != revision and request(api + "eject", {"token": token})[0] == 409
    )
    # The same pathname and file metadata now refer to a different kernel mount.
    mounted[0] = 58
    status["print_stats"]["state"] = "standby"
    assert request("/printer/print/start", {"filename": name})[0] == 409 and not calls
    assert media.volume.poll()
    assert request("/printer/print/start", {"filename": name})[0] == 409 and not calls
    media.refresh()
    assert not media.volume.token and media.online
    assert commands == ["mount", "umount", "mount"]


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


def test_job_mapping_per_start_and_sparse_tools(client):
    request, calls, status, server = client
    status["plus4_handover"].update(lanes=[1, 0], colour={"automatic": True})
    job = JOB.replace(b"M83\n", b"M83\r\n t0  ;T1\r\nG1 X1\nT1\nT0\n")
    assert request("/server/files/upload", upload(job))[0] == 201
    api = "/printer/print/start"
    start = {"filename": "Cube 1.gcode"}
    swap = dict(start, consumable=[0, 1, -1])
    assert request(api, swap)[0] == 400
    server.job_mapping = True
    assert request(api, swap)[0] == 200
    assert calls.pop() == (
        "start-auto",
        job.replace(b"t0", b"t1").replace(b"\nT1\nT0", b"\nT0\nT1"),
    )
    assert request(api, start)[0] == 200
    assert calls.pop() == ("start-auto", job)
    assert status["plus4_handover"]["lanes"] == [1, 0]
    sparse = JOB.replace(b"M83", b"T15")
    assert request("/server/files/upload", upload(sparse))[0] == 201
    pick = dict(start, consumable=json.dumps([-1] * 15 + [0]))
    assert request("/server/jsonrpc", rpc("printer.print.start", pick))[1]["result"] == "ok"
    assert calls == [("start-auto", sparse.replace(b"T15", b"T1"))]


def test_job_mapping_refuses_ambiguous_or_incomplete_assignments(client, monkeypatch):
    request, calls, status, server = client
    server.job_mapping = True
    api = "/printer/print/start"
    start = {"filename": "Cube 1.gcode", "consumable": [0, 1]}
    assert request("/server/files/upload", upload())[0] == 201
    assert request(api, start)[0] == 409
    state = status["plus4_handover"]
    state.update(lanes=[1, 0], colour={"automatic": True})
    for body in (
        b"",
        b"T2",
        b"G1 X1\nT1",
        b"T00",
        b"T0\nN1 T1",
        b"T0\nT1 P2",
        b"T0\nT16",
        b"T1\nT0\rT1",
    ):
        assert request("/server/files/upload", upload(JOB.replace(b"M83", body)))[0] == 201
        assert request(api, start)[0] in (400, 409)
    job = JOB.replace(b"M83", b"T0\nT1")
    assert request("/server/files/upload", upload(job))[0] == 201
    for bad in (
        None,
        True,
        [],
        [True, 0],
        [1, 1],
        [0, 2],
        [1],
        [-1, 0],
        [0, 1] + [-1] * 15,
        "[0,",
        {},
    ):
        assert request(api, dict(start, consumable=bad))[0] in (400, 409)
    original = printctl.operate

    def changed(*args, **kwargs):
        state["lanes"].reverse()
        return original(*args, **kwargs)

    monkeypatch.setattr(printctl, "operate", changed)
    assert request(api, start)[0] == 409
    assert not calls


def multi_archive():
    stream = io.BytesIO()
    second = b";TIME:121\n; total filament weight [g] = 2.5\n" + JOB.replace(b"M83", b"G90")
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Metadata/plate_10.gcode", JOB)
        archive.writestr("Metadata/plate_2.gcode", second)
        archive.writestr("Metadata/plate_2.png", png)
        archive.writestr("Metadata/plate_1.gcode", JOB)
        archive.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="2"/><object identify_id="2" name="Part" skipped="false"/></plate></config>',
        )
    return stream.getvalue(), second, png


def test_multi_plate_library_selection_and_artwork(client):
    request, calls, status, server = client
    archive, second, png = multi_archive()
    name = "many.gcode.3mf"
    assert request("/server/files/upload", upload(archive, name, plateindex=10))[0] == 201
    [item] = request("/api/qidiclient/files/list")[1]["result"]
    assert item["plate_count"] == "3"
    assert [p["plate_index"] for p in item["plates"]] == ["1", "2", "10"]
    assert item["show_print_time"] == "2m" and item["show_filament_weight"] == "2g"
    assert not item["print_objects"]
    params = {"filename": name, "plateindex": 2}
    assert request("/server/files/gcodes/.thumbs/many.gcode/plate_2.png") == (200, png)
    meta = request("/server/jsonrpc", rpc("server.files.metadata", params))[1]["result"]
    assert meta["print_objects"][0]["name"] == "Part" and meta["size"] == len(second)
    assert meta["plateindex"] == "2" and meta["uuid"] == server.library.metadata(name)["uuid"]
    assert request("/server/files/gcodes/" + meta["thumbnails"][0]["relative_path"]) == (200, png)
    assert request("/server/files/gcodes/" + name) == (200, JOB)
    assert request("/server/jsonrpc", rpc("printer.print.start", params))[1]["result"] == "ok"
    assert calls == [("start", second)]
    status["print_stats"].update(filename="tmp0.gcode", state="paused")
    assert request("/server/files/.temp/plate_2.png") == (200, png)
    assert request("/server/files/.temp/plate_10.png")[0] == 404
    assert server.history.selection("tmp0.gcode")["plateindex"] == "2"
    assert request("/printer/print/start", {"filename": name})[0] == 200
    assert calls[-1] == ("start", JOB)
    assert request("/server/files/upload", upload(archive, name, plateindex=1))[0] == 201
    assert request("/server/files/.temp/plate_2.png")[0] == 404
    assert request("/server/files/gcodes/" + meta["thumbnails"][0]["relative_path"])[0] == 404


def test_multi_plate_transfer_and_integrity(client):
    request, calls, status, server = client
    archive, second, png = multi_archive()
    assert request("/server/files/upload", upload(archive, "a.3mf"))[0] == 201
    for verb, src, dst in (("copy", "a", "b"), ("move", "b", "c")):
        assert (
            request(
                "/server/files/" + verb,
                {"source": "gcodes/" + src + ".3mf", "dest": "gcodes/" + dst + ".3mf"},
            )[0]
            == 200
        )
        assert request("/server/files/gcodes/.thumbs/" + dst + "/plate_2.png") == (200, png)
    assert request("/server/files/gcodes/a.3mf", method="DELETE")[0] == 200
    assert request("/server/files/metascan", {"filename": "c.3mf"})[0] == 200
    params = {"filename": "c.3mf", "plateindex": "2"}
    assert request("/server/files/gcodes/c.3mf?plateindex=2") == (200, second)
    assert request("/server/files/gcodes/c.3mf?plateindex=3")[0] == 409
    assert (
        request("/server/files/zip", {"items": ["gcodes/c.3mf"], "dest": "config/plates.zip"})[0]
        == 200
    )
    with zipfile.ZipFile(io.BytesIO(request("/server/files/config/plates.zip")[1])) as saved:
        assert saved.read("gcodes/c.3mf.gcode") == JOB
        assert saved.read("gcodes/c.3mf.plate_2.gcode") == second
        assert saved.read("gcodes/c.3mf.plate_10.gcode") == JOB
    status["profile"] = "b" * 64
    assert request("/printer/print/start", params)[0] == 409 and not calls
    del status["profile"]
    assert request("/printer/print/start", params)[0] == 200 and calls == [("start", second)]
    with server.library.connect() as db:
        db.execute("UPDATE plate_chunks SET data=? WHERE plate='2'", (b"x" * len(second),))
    assert request("/printer/print/start", params)[0] == 409 and len(calls) == 1
    assert request("/server/files/metascan", {"filename": "c.3mf"})[0] == 409
    assert (
        request("/server/files/zip", {"items": ["gcodes/c.3mf"], "dest": "config/bad.zip"})[0]
        == 409
    )
    assert request("/server/files/gcodes/c.3mf", method="DELETE")[0] == 200
    assert request("/server/files/gcodes/.thumbs/c/plate_2.png")[0] == 404
    with server.library.connect() as db:
        assert not db.execute("SELECT 1 FROM plate_chunks").fetchone()


@pytest.mark.skipif(os.name != "posix", reason="Linux media monitor")
def test_multi_plate_usb_copy(client, tmp_path):
    from unofficial.handover import usb

    request, calls, _, server = client
    archive, second, png = multi_archive()
    root = tmp_path / "media"
    root.mkdir()
    path = root / "sample.3mf"
    path.write_bytes(archive)
    server.usb = usb.Media(root, server)
    server.usb.refresh()
    params = {"filename": "USB/sample.3mf", "plateindex": 2}
    assert request("/printer/print/start", params)[0] == 200
    server.usb.copy(params["filename"], "saved.3mf")
    path.unlink()
    assert request("/printer/print/start", params)[0] == 409
    server.usb.refresh()
    assert request("/printer/print/start", dict(params, filename="saved.3mf"))[0] == 200
    assert request("/server/files/gcodes/.thumbs/saved/plate_2.png") == (200, png)
    assert calls == [("start", second)] * 2


@pytest.mark.parametrize("problem", ["duplicate", "limit", "aggregate", "cache", "profile"])
def test_multi_plate_publication_is_atomic(client, monkeypatch, tmp_path, problem):
    request, calls, _, server = client
    archive, _, _ = multi_archive()
    assert request("/server/files/upload", upload(archive, "job.3mf"))[0] == 201
    original = server.library.metadata("job.3mf")["uuid"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n in range(1, 38 if problem == "limit" else 3):
            z.writestr(f"Metadata/plate_{n}.gcode", JOB + b";" + b"x" * 1000 + b"\n")
        if problem == "duplicate":
            with pytest.warns(UserWarning):
                z.writestr("Metadata/plate_2.gcode", JOB)
    if problem == "aggregate":
        monkeypatch.setattr(slicer, "MAX_JOB", 1500)
    if problem == "profile":
        modes = iter(["before", "after"])
        monkeypatch.setattr(server, "profile", lambda mode: next(modes))
    if problem == "cache":
        if os.name != "posix":
            pytest.skip("USB media monitor")
        from unofficial.handover import usb

        root = tmp_path / "mount"
        root.mkdir()
        (root / "job.3mf").write_bytes(buf.getvalue())
        server.usb = usb.Media(root, server)
        monkeypatch.setattr(usb, "MAX_CACHE", 1500)
        server.usb.refresh()
        assert not server.usb.versions and server.usb.library.stored_size() == 0
    else:
        assert request("/server/files/upload", upload(buf.getvalue(), "job.3mf", print="true"))[
            0
        ] in (400, 409)
    assert server.library.metadata("job.3mf")["uuid"] == original and not calls
    assert server.library.metadata("job.3mf", plate="2")["estimated_time"] == 121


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
    assert request("/server/files/upload", upload(b";TIME:321\n" + body))[0] == 201
    assert (
        request("/server/files/metascan", {"filename": "Cube 1.gcode"})[1]["result"][
            "estimated_time"
        ]
        == 321
    )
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


@pytest.mark.skipif(
    os.name != "posix", reason="Private persistent libraries require POSIX ownership"
)
def test_restart_and_corruption(client, tmp_path):
    import io

    _, calls, state, _ = client
    root = tmp_path / "library"
    root.mkdir(mode=0o700)

    def restart(**options):
        return slicer.Server(tmp_path, "c" * 64, port=0, library=root, **options)

    body = upload(path="jobs")
    name = "jobs/Cube 1.gcode"
    with restart(control=True) as server:
        server.store(io.BytesIO(body), len(body), "sample")
    assert not calls
    with restart(control=True) as server:
        assert server.item(name)["size"] == len(JOB)
        assert not calls
        state["plus4_handover"]["colour"] = {"automatic": True}
        with pytest.raises(slicer.Failure) as mismatch:
            server.start(name)
        assert mismatch.value.status == 409
        state["plus4_handover"]["colour"] = None
        state["profile"] = "e" * 64
        with pytest.raises(slicer.Failure):
            server.start(name)
        state.pop("profile")
        server.start(name)
    assert calls == [("start", JOB)]
    with restart(control=True) as server:
        with sqlite3.connect(root / "jobs.sqlite3") as db:
            db.execute("UPDATE chunks SET data = ?", (b"changed",))
        with pytest.raises(slicer.Failure) as broken:
            server.start(name)
        assert broken.value.status == 409
    assert len(calls) == 1
    root.chmod(0o755)
    with pytest.raises(ValueError, match="private"):
        restart()


def test_file_library_browse_replace_and_delete(client):
    request, calls, _, server = client
    assert request("/server/files/upload", upload(path="jobs/tools"))[0] == 201
    assert request("/server/files/upload", upload(JOB * 2, path="jobs/tools"))[0] == 201
    assert (
        request("/server/files/directory?path=gcodes")[1]["result"]["dirs"][0]["dirname"] == "jobs"
    )
    info = request("/server/files/directory?path=gcodes/jobs/tools")[1]["result"]
    assert info["files"][0]["filename"] == "Cube 1.gcode"
    assert info["files"][0]["size"] == len(JOB) * 2
    assert info["disk_usage"]["free"] > 0
    target = "/server/files/gcodes/jobs/tools/Cube%201.gcode"
    assert request(target, key="wrong", method="DELETE")[0] == 401
    server.control = False
    assert request(target, method="DELETE")[0] == 403
    assert request("/server/files/list")[1]["result"][0]["permissions"] == "r"
    server.control = True
    assert request("/server/files/upload", method="DELETE")[0] == 404
    assert request("/printer/print/cancel", method="DELETE")[0] == 404
    assert request(target, method="DELETE")[1]["result"]["action"] == "delete_file"
    assert request(target, method="DELETE")[0] == 404
    assert not request("/server/files/list")[1]["result"] and not calls


def test_file_metadata_and_binary_routes(client):
    request, calls, _, _ = client
    png = b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    header = (
        b"; generated by QIDIStudio 2.2.0\n; thumbnail begin 1x1 %d\n; " % len(png)
        + png
        + b"\n; thumbnail end\n; layer_height = 0.2\n"
    )
    assert request("/server/files/upload", upload(header + JOB, path="test"))[0] == 201
    name = "test/Cube%201.gcode"
    query = "?filename=" + name
    base = "/server/files/"
    metadata = request(base + "metadata" + query)[1]["result"]
    assert metadata["size"] == len(header + JOB) and metadata["slicer"] == "QIDIStudio"
    assert metadata["layer_height"] == 0.2
    [picture] = request(base + "thumbnails" + query)[1]["result"]
    assert picture["thumbnail_path"] == "test/" + metadata["thumbnails"][0]["relative_path"]
    assert picture["height"] == picture["width"] == 1
    resource = base + "gcodes/" + picture["thumbnail_path"]
    assert request(resource, key="missing")[0] == 401
    assert request(resource) == (200, base64.b64decode(png))
    assert request(base + "gcodes/" + name) == (200, header + JOB)
    assert request(base + "gcodes/%2e%2e/config")[0] == 404
    assert (
        request(base + "upload", upload(header.replace(b"1x1", b"1x2") + JOB, path="test"))[0]
        == 201
    )
    assert request(base + "thumbnails" + query) == (200, {"result": []})
    assert request(resource)[0] == 404
    assert not calls


def test_library_roots_and_extended_directory(client):
    request, calls, _, _ = client
    [root] = request("/server/files/roots")[1]["result"]
    assert root == {"name": "gcodes", "path": "/gcodes", "permissions": "rw"}
    assert request("/server/files/upload", upload(path="shelf"))[0] == 201
    [entry] = request("/server/files/directory?path=gcodes/shelf&extended=true")[1]["result"][
        "files"
    ]
    assert entry["filename"] == "Cube 1.gcode" and entry["uuid"] and entry["thumbnails"] == []
    assert not calls


def test_library_rejects_failed_replacement(client):
    request, calls, _, server = client
    target = "/server/files/upload"
    assert request(target, upload())[0] == 201
    with server.library.connect() as db:
        db.execute(
            "CREATE TRIGGER stop_write BEFORE INSERT ON chunks WHEN NEW.position=1 BEGIN SELECT RAISE(ABORT,'full'); END"
        )
    assert request(target, upload(JOB * 10000, print="true"))[0] == 503
    assert not calls
    assert request("/server/files/gcodes/Cube%201.gcode") == (200, JOB)
    assert request(target, upload(name="other.gcode", path="Cube 1.gcode"))[0] == 409
    assert request(target, upload(path=".thumbs"))[0] == 400


def test_plate_queue_order_reset_and_dispatch(client):
    request, calls, state, server = client
    path = "/server/job_queue/"
    archive, second, _ = multi_archive()
    name = "many.3mf"
    assert request("/server/files/upload", upload(archive, name, plateindex=10))[0] == 201
    assert request(path + "job", {"filenames": name})[0] == 200
    params = {"filenames": [name, name], "plateindex": ["1", 2]}
    result = request("/server/jsonrpc", rpc("server.job_queue.post_job", params))[1]["result"]
    items = result["queued_jobs"]
    assert [j["plateindex"] for j in items] == ["10", "1", "2"]
    for invalid in ([2, 3], [2], [True, 2], ["02", 1], None, [2.0, 1]):
        assert request(path + "job", dict(params, reset=True, plateindex=invalid))[0] in (400, 409)
    assert request(path + "job", {"filenames": name, "plateindex": 3})[0] == 409
    assert request(path + "jump", {"job_id": items[2]["job_id"]})[0] == 200
    state["print_stats"]["state"] = "standby"
    assert request(path + "start", {})[0] == 200
    assert calls == [("start", second)]
    assert [j["plateindex"] for j in server.queue.status()["queued_jobs"]] == ["10", "1"]
    assert server.history.selection("tmp0.gcode")["plateindex"] == "2"


def test_plate_queue_upgrade_retains_uncertain_claim(tmp_path):
    from unofficial.handover.job_library import Failure, Library, Queue

    library = Library(tmp_path)
    path = tmp_path / "fixture"
    path.write_bytes(JOB)
    library.publish("job.gcode", path, "test", ({}, []))
    with library.connect() as db:
        db.execute("DROP TABLE queue")
        db.execute(
            "CREATE TABLE queue(ticket TEXT PRIMARY KEY, job TEXT REFERENCES jobs(id), position INTEGER, added REAL, claimed INTEGER DEFAULT 0)"
        )
        db.execute("INSERT INTO queue SELECT 'old', id, 1, 0, 1 FROM jobs")
    for _ in range(2):
        queue = Queue(Library(tmp_path))
        [item] = queue.status()["queued_jobs"]
        assert item["start_uncertain"] and "plateindex" not in item
        with pytest.raises(Failure):
            queue.check_claims()


def test_explicit_queue_is_ordered_and_locks_revisions(client):
    request, calls, state, _ = client
    path = "/server/job_queue/"
    for name in ("A.gcode", "B.gcode"):
        assert (
            request("/server/files/upload", upload(b"; " + name.encode() + b"\n" + JOB, name=name))[
                0
            ]
            == 201
        )
    result = request(path + "job", {"filenames": ["A.gcode", "A.gcode", "B.gcode"]})[1]["result"]
    a, b, c = result["queued_jobs"]
    assert result["queue_state"] == "paused" and len({i["job_id"] for i in (a, b, c)}) == 3
    assert (
        request(path + "job", {"filenames": ["A.gcode", "missing.gcode"], "reset": True})[0] == 404
    )
    assert request("/server/files/upload", upload(name="B.gcode", print="true"))[0] == 409
    assert request("/server/files/gcodes/A.gcode", method="DELETE")[0] == 409
    assert (
        request(path + "jump?job_id=" + c["job_id"], {})[1]["result"]["queued_jobs"][0]["filename"]
        == "B.gcode"
    )
    assert request(path + "job?job_ids=" + b["job_id"], method="DELETE")[0] == 200
    assert request(path + "start", {})[0] == 409 and not calls
    state["print_stats"]["state"] = "standby"
    assert request(path + "start", {})[1]["result"]["queue_state"] == "paused"
    [left] = request(path + "status")[1]["result"]["queued_jobs"]
    assert left["job_id"] == a["job_id"]
    assert request(path + "pause", {})[0] == 200
    assert request(path + "job?all=true", method="DELETE")[1]["result"]["queued_jobs"] == []
    assert calls == [("start", b"; B.gcode\n" + JOB)]


def test_interrupted_queue_start_cannot_dispatch_twice(client, monkeypatch):
    request, _, state, server = client
    state["print_stats"]["state"] = "standby"
    assert request("/server/files/upload", upload())[0] == 201
    path = "/server/job_queue/"
    assert request(path + "job?filenames=Cube%201.gcode", {})[0] == 200
    attempts = []

    def interrupted(*args, **kwargs):
        attempts.append(True)
        assert request(path + "status")[1]["result"]["queue_state"] == "starting"
        raise OSError("lost reply")

    monkeypatch.setattr(printctl, "operate", interrupted)
    assert request(path + "start", {})[0] == 503
    assert request(path + "start", {})[0] == 409 and len(attempts) == 1
    assert request("/printer/print/start", {"filename": "Cube 1.gcode"})[0] == 409
    assert len(attempts) == 1
    assert request(path + "status")[1]["result"]["queued_jobs"][0]["start_uncertain"]
    server.control = False
    assert request(path + "job?all=true", method="DELETE")[0] == 403
    assert request(path + "start", {})[0] == 403


@pytest.mark.skipif(os.name != "posix", reason="Persistent storage requires POSIX ownership")
def test_uncertain_claim_survives_restart(client, tmp_path):
    _, calls, status, _ = client
    root = tmp_path / "retained"
    root.mkdir(mode=0o700)
    status["print_stats"]["state"] = "standby"
    with slicer.Server(tmp_path, KEY, port=0, library=root, control=True) as server:
        body = upload()
        server.store(io.BytesIO(body), len(body), "sample")
        server.queue.enqueue(["Cube 1.gcode"] * 2, False)
        ticket, _, _, _ = server.queue.next_job()
        with pytest.raises(OSError), server.queue.dispatch(ticket):
            raise OSError("lost connection")
    with slicer.Server(tmp_path, "0" * 64, port=0, library=root, control=True) as server:
        first, second = server.queue.status()["queued_jobs"]
        assert first["start_uncertain"]
        server.queue.jump(second["job_id"])
        with pytest.raises(slicer.Failure):
            server.queue_request("start", {})
        assert not calls
        server.queue.remove([ticket])
        assert server.queue_request("start", {})["queued_jobs"] == []
        assert calls == [("start", JOB)]


def fluidd_session(server, name="QIDI Tech"):
    stream = slicer.bridge_rpc.Session(server, live=True)
    stream.call(
        "server.connection.identify",
        {"client_name": name, "type": "web", "version": "1.30.4", "url": "https://example.invalid"},
    )
    return stream


def finish_history(status, number=0, state="complete"):
    status["print_stats"].update(
        filename=f"tmp{number}.gcode",
        state=state,
        total_duration=10,
        print_duration=5,
        filament_used=2,
    )


def test_fluidd_plate_reprint_history_and_events(client):
    request, calls, status, server = client
    archive, second, png = multi_archive()
    assert (
        request("/server/files/upload", upload(archive, "pair.3mf", path="parts", plateindex=10))[0]
        == 201
    )
    name = "parts/pair.3mf"
    fluidd = fluidd_session(server)
    other = fluidd_session(server, "Other")
    for stream in (fluidd, other):
        server.events.connect(stream)
    assert request("/printer/print/start", {"filename": name, "plateindex": 2})[0] == 200
    finish_history(status, state="printing")
    [first] = fluidd.call("server.history.list", {})["jobs"]
    label = first["filename"]
    assert label.startswith(name + " [Plate 2, ") and first["metadata"]["filename"] == name
    assert request(
        "/server/files/gcodes/parts/" + first["metadata"]["thumbnails"][0]["relative_path"]
    ) == (200, png)
    finish_history(status, state="cancelled")
    done = fluidd.call("server.history.get_job", {"uid": first["job_id"]})["job"]
    assert done["filename"] == label and done["status"] == "cancelled"
    for stream, expected in ((fluidd, label), (other, name)):
        events = [
            e["params"][0]
            for e in stream.notifications()
            if e["method"] == "notify_history_changed"
        ]
        assert [e["action"] for e in events] == ["added", "finished"]
        assert all(e["job"]["filename"] == expected for e in events)
    assert request("/server/history/list")[1]["result"]["jobs"][0]["filename"] == name
    assert other.call("server.history.list", {})["jobs"][0]["filename"] == name
    assert fluidd.call("printer.print.start", {"filename": label}) == "ok"
    assert calls == [("start", second)] * 2
    assert fluidd.call("printer.print.start", {"filename": name}) == "ok"
    assert calls[-1] == ("start", JOB)


@pytest.mark.parametrize(
    "change",
    [
        "replace",
        "rename",
        "delete",
        "correct",
        "tamper",
        "override",
        "busy",
        "readonly",
        "mapping_off",
        "lane_missing",
        "corrupt",
    ],
)
def test_fluidd_plate_reprint_refuses_stale_selection(client, change):
    request, calls, status, server = client
    status["plus4_handover"].update(lanes=[0, 1], colour={"automatic": True})
    server.job_mapping = True
    stream = io.BytesIO()
    data = JOB.replace(b"M83", b"T1\nT0")
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", JOB)
        archive.writestr("Metadata/plate_2.gcode", data)
    body = upload(stream.getvalue(), "pair.3mf")
    assert request("/server/files/upload", body)[0] == 201
    assert (
        request(
            "/printer/print/start", {"filename": "pair.3mf", "plateindex": 2, "consumable": [1, 0]}
        )[0]
        == 200
    )
    finish_history(status)
    fluidd = fluidd_session(server)
    [row] = fluidd.call("server.history.list", {})["jobs"]
    label = row["filename"]
    assert "Plate 2" in label and "T0=1B" in label
    assert fluidd.call("printer.print.start", {"filename": label}) == "ok"
    assert calls == [("start-auto", data.replace(b"T1\nT0", b"T0\nT1"))] * 2
    args = {"filename": label}
    if change == "replace":
        assert request("/server/files/upload", body)[0] == 201
    elif change == "rename":
        assert (
            request(
                "/server/files/move", {"source": "gcodes/pair.3mf", "dest": "gcodes/other.3mf"}
            )[0]
            == 200
        )
    elif change == "delete":
        assert request("/server/history/job?uid=" + row["job_id"], method="DELETE")[0] == 200
    elif change == "correct":
        server.history.update(
            {"job_id": row["job_id"], "update_fields": "filename", "update_value": "other.gcode"}
        )
    elif change == "tamper":
        args["filename"] = label.replace("Plate 2", "Plate 1")
    elif change == "override":
        args["plateindex"] = 1
    elif change == "busy":
        status["print_stats"]["state"] = "paused"
    elif change == "readonly":
        server.control = False
    elif change == "mapping_off":
        server.job_mapping = False
    elif change == "lane_missing":
        status["plus4_handover"]["lanes"] = [0, 2]
    else:
        with server.library.connect() as db:
            db.execute("UPDATE plate_chunks SET data=?", (b"M0\n",))
    with pytest.raises(slicer.Failure):
        fluidd.call("printer.print.start", args)
    assert len(calls) == 2


def test_history_tracks_real_print_state_and_upload_revision(client):
    request, calls, status, server = client
    base = "/server/history/"
    assert request("/server/files/upload", upload(print="true"))[0] == 201
    assert request(base + "list")[1]["result"] == {"count": 0, "jobs": []}
    stats = status["print_stats"]
    stats.update(
        filename="tmp0.gcode",
        state="printing",
        total_duration=5.5,
        print_duration=3,
        filament_used=11,
    )
    [entry] = request(base + "list")[1]["result"]["jobs"]
    assert (
        entry["filename"] == "Cube 1.gcode"
        and entry["exists"]
        and entry["metadata"]["size"] == len(JOB)
    )
    assert entry["status"] == "in_progress" and entry["end_time"] is None
    route = base + "job?uid=" + entry["job_id"]
    assert request(route, method="DELETE")[0] == 409
    stats.update(state="paused", total_duration=7)
    assert request(route)[1]["result"]["job"]["status"] == "in_progress"
    assert (
        request("/printer/objects/query?print_stats=filename")[1]["result"]["status"][
            "print_stats"
        ]["filename"]
        == "Cube 1.gcode"
    )
    assert request("/server/files/upload", upload(JOB * 2))[0] == 201
    stats.update(state="complete", total_duration=10, print_duration=6, filament_used=33)
    result = request(route)[1]["result"]["job"]
    assert result["status"] == "completed" and not result["exists"]
    assert result["metadata"] == entry["metadata"]
    assert result["end_time"] == pytest.approx(entry["start_time"] + 10, abs=0.01, rel=0)
    totals = request(base + "totals")[1]["result"]["job_totals"]
    assert totals == {
        "total_jobs": 1,
        "total_time": 10,
        "total_print_time": 6,
        "total_filament_used": 33,
        "longest_job": 10,
        "longest_print": 6,
    }
    assert request(route, method="DELETE")[1]["result"]["deleted_jobs"] == [entry["job_id"]]
    assert request(route)[0] == 404
    assert request(base + "list")[1]["result"]["count"] == 0
    assert request(base + "totals")[1]["result"]["job_totals"] == totals
    server.control = False
    assert request(base + "reset_totals", {})[0] == 403
    server.control = True
    assert request(base + "reset_totals", {})[1]["result"]["last_totals"] == totals
    assert request(base + "totals")[1]["result"]["job_totals"]["total_jobs"] == 0
    assert len(calls) == 1


def test_history_observes_local_interruption_and_terminal_states(client):
    request, _, status, _ = client
    path = "/server/history/"
    stats = status["print_stats"]
    stats.update(
        filename="local.gcode",
        state="printing",
        total_duration=87,
        print_duration=60,
        filament_used=10,
    )
    [first] = request(path + "list")[1]["result"]["jobs"]
    assert not first["exists"]
    stats.update(filename="", state="standby")
    [lost] = request(path + "list")[1]["result"]["jobs"]
    assert lost["status"] == "interrupted" and lost["end_time"] is None
    stats.update(filename="fault.gcode", state="error", total_duration=12, print_duration=10)
    assert (
        request(path + "list?order=asc&limit=1&start=1")[1]["result"]["jobs"][0]["status"]
        == "error"
    )
    since = first["start_time"]
    assert request(f"{path}list?since={since}")[1]["result"]["count"] == 1
    assert request(f"{path}list?before={since}")[1]["result"]["count"] == 0
    for q in ("limit=-1", "start=-1", "order=drop", "since=NaN", "before=inf"):
        assert request(path + "list?" + q)[0] == 400
    stats.update(filename="shutdown.gcode", state="printing")
    status["webhooks"]["state"] = "shutdown"
    records = request(path + "list")[1]["result"]["jobs"]
    assert records[0]["status"] == "klippy_shutdown"
    assert len(request(path + "job?all=true", method="DELETE")[1]["result"]["deleted_jobs"]) == 3
    assert request(path + "list")[1]["result"]["jobs"] == []


@pytest.mark.skipif(os.name != "posix", reason="Persistent storage requires POSIX ownership")
def test_history_reconnect_and_service_change(client, tmp_path):
    _, _, status, _ = client
    root = tmp_path / "retained"
    root.mkdir(mode=0o700)
    stats = status["print_stats"]
    stats.update(
        filename="tmp1.gcode",
        state="printing",
        total_duration=55,
        print_duration=50,
        filament_used=20,
    )

    def reopen():
        return slicer.Server(tmp_path, KEY, port=0, library=root)

    with reopen() as server:
        [record] = server.history.jobs({})["jobs"]
        with pytest.raises(BlockingIOError), reopen():
            pass
    stats.update(state="paused", total_duration=60)
    with reopen() as server:
        [resumed] = server.history.jobs({})["jobs"]
        assert resumed["job_id"] == record["job_id"] and resumed["total_duration"] == 60
        status["plus4_handover"]["instance"] = "new"
        with pytest.raises(slicer.Failure):
            server.snapshot()
    with reopen() as server:
        jobs = server.history.jobs({})["jobs"]
        assert len(jobs) == 2
        [lost] = [j for j in jobs if j["job_id"] == record["job_id"]]
        assert lost["status"] == "interrupted" and lost["end_time"] is None
        assert server.history.totals()["job_totals"]["total_jobs"] == 1


def rpc(method, params=None, number=1):
    return {"jsonrpc": "2.0", "method": method, "id": number, "params": params or {}}


def test_mqtt_controls_are_local_and_opt_in(client):
    request, calls, _, _ = client
    assert request("/server/mqtt/mqtt_status", {}) == (200, {"result": {"mqtt_status": "offline"}})
    for method in ("connect", "disconnect", "server_change", "publish", "subscribe"):
        assert request("/server/mqtt/" + method, {})[0] == 403
        assert request("/server/jsonrpc", rpc("server.mqtt." + method))[1]["error"]["code"] == 403
    assert not calls


def test_device_power_uses_only_the_existing_case_light(client, monkeypatch):
    request, calls, status, server = client
    path = "/machine/device_power/"
    assert request(path + "devices")[1]["result"] == {"devices": []}
    assert request(path + "device", {"device": "caselight", "action": "on"})[0] == 404
    server.power_caselight = True
    status["output_pin caselight"] = {"value": 0}
    status["toolhead"] = {"print_time": 1.0}
    original = printctl.request
    sent = []

    def endpoint(work, method, **params):
        if method != "plus4/manual":
            return original(work, method, **params)
        sent.append(params["command"])
        status["output_pin caselight"]["value"] = int(params["command"][-1])
        return {"accepted": True}

    monkeypatch.setattr(printctl, "request", endpoint)
    stream = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(stream)
    call = stream.call
    assert call("machine.device_power.devices", {})["devices"] == [
        {
            "device": "caselight",
            "type": "klipper_device",
            "status": "off",
            "locked_while_printing": False,
        }
    ]
    assert call("machine.device_power.get_device", {"device": "caselight"}) == {"caselight": "off"}
    assert call("machine.device_power.status", {"caselight": None, "other": None}) == {
        "caselight": "off",
        "other": "device_not_found",
    }
    assert request(path + "on?caselight", {})[0] == 403
    server.manual_controls = True
    assert call("machine.device_power.on", {"caselight": None}) == {"caselight": "on"}
    assert call(
        "machine.device_power.post_device", {"device": "caselight", "action": "toggle"}
    ) == {"caselight": "off"}
    assert call("machine.device_power.off", {"caselight": None}) == {"caselight": "off"}
    assert sent == ["SET_PIN PIN=caselight VALUE=1", "SET_PIN PIN=caselight VALUE=0"]
    assert [
        e["params"][0]["status"]
        for e in stream.notifications()
        if e["method"] == "notify_power_changed"
    ] == ["on", "off"]
    assert request(path + "device", {"device": "heater_bed", "action": "on"})[0] == 404
    assert request(path + "on", {"heater_bed": None})[1]["result"] == {
        "heater_bed": "device_not_found"
    }
    assert not calls and len(sent) == 2
    server.events.disconnect(stream)


def test_client_service_and_host_controls_are_closed_by_default(client, monkeypatch):
    monkeypatch.setattr(slicer, "power_available", lambda reboot: False)
    request, calls, status, server = client
    system = []

    def run(*args):
        system.append(args)
        return "ActiveState=active\nSubState=running\n"

    monkeypatch.setattr(slicer, "systemctl", run)
    keypath = "/machine/services/"
    for action in ("start", "restart", "stop"):
        assert request(keypath + action, {"service": "webcam"})[0] == 403
    for action in ("reboot", "shutdown"):
        assert request("/machine/" + action, {})[0] == 403
    server.user_services = {"webcam"}
    server.host_power = True
    assert request("/machine/reboot", {})[0] == 409
    assert request(keypath + "stop", {"service": "webcam"})[0] == 409
    assert not system
    status["print_stats"].update(state="standby", filename="")
    for invalid in ("webcam.service", "--all", "klipper", "moonraker", "webcam;id", "../webcam"):
        assert request(keypath + "stop", {"service": invalid})[0] == 403
    assert not system
    original = printctl.request

    def endpoint(work, method, **params):
        if method == "plus4/ownership":
            return {"profile": "0" * 64, "idle": True, "sealed": False}
        if method == "plus4/hold_power":
            calls.append(params)
            return {"held": params["ticket"]}
        return original(work, method, **params)

    monkeypatch.setattr(printctl, "request", endpoint)
    for action in ("start", "restart", "stop"):
        assert (
            request("/server/jsonrpc", rpc("machine.services." + action, {"service": "webcam"}))[1][
                "result"
            ]
            == "ok"
        )
        assert system[-1] == ("--user", action, "webcam.service")
    systems = request("/machine/system_info")[1]["result"]["system_info"]
    assert systems["available_services"] == ["webcam"]
    assert systems["service_state"]["webcam"] == {"active_state": "active", "sub_state": "running"}
    assert request("/machine/shutdown", {})[0] == 403 and not calls
    monkeypatch.setattr(slicer, "power_available", lambda reboot: not reboot)
    assert request("/machine/shutdown", {})[1]["result"] == "ok"
    assert system[-1] == ("--no-block", "poweroff") and len(calls) == 1
    assert request("/machine/reboot", {})[0] == 409


@pytest.mark.parametrize("denied", [True, False])
def test_power_rejection_and_uncertain_dispatch(client, monkeypatch, denied):
    import subprocess

    monkeypatch.setattr(slicer, "power_available", lambda reboot: reboot)

    request, calls, status, server = client
    server.host_power = True
    status["print_stats"].update(state="standby", filename="")
    original = printctl.request

    def endpoint(work, method, **params):
        if method == "plus4/ownership":
            return {"profile": "0" * 64, "idle": True, "sealed": False}
        if method == "plus4/hold_power":
            calls.append(params["ticket"])
            return {"held": params["ticket"]}
        if method == "plus4/reject_power":
            assert calls.pop() == params["ticket"]
            return {"released": True}
        return original(work, method, **params)

    monkeypatch.setattr(printctl, "request", endpoint)

    def run(*args):
        assert args == ("--no-block", "reboot")
        if denied:
            raise PermissionError
        raise subprocess.TimeoutExpired("fixture", 6)

    monkeypatch.setattr(slicer, "systemctl", run)
    assert request("/machine/reboot", {})[0] == 503
    assert server.power_pending is (not denied) and bool(calls) == (not denied)
    if not denied:
        assert request("/printer/print/resume", {})[0] == 409


def test_restart_refuses_unrelated_service(monkeypatch):
    monkeypatch.setattr(
        printctl,
        "request",
        lambda *a, **kw: {
            "profile": "p",
            "instance": "new",
            "previous": "other",
            "reason": "restart",
        },
    )
    with pytest.raises(ValueError, match="Unrelated"):
        slicer.wait_restart(None, "old", "p", "restart")


def test_client_restart_permissions_and_fresh_service(client, monkeypatch):
    request, calls, status, server = client
    for path in ("/printer/restart", "/printer/firmware_restart", "/server/restart"):
        assert request(path, {})[0] == 403
    server.client_restarts = True
    assert request("/server/restart", {"force": True})[0] == 400
    assert request("/printer/restart", {})[0] == 409
    status["print_stats"].update(state="standby", filename="")
    original = printctl.request

    def endpoint(work, method, **kwargs):
        if method == "plus4/ownership":
            return {"idle": True, "sealed": False, "profile": "0" * 64}
        if method == "plus4/restart":
            calls.append(kwargs)
            return {"accepted": kwargs["reason"]}
        return original(work, method, **kwargs)

    monkeypatch.setattr(printctl, "request", endpoint)
    assert request("/server/jsonrpc", rpc("printer.firmware_restart"))[1]["result"] == "ok"
    assert calls == [
        {
            "instance": "session",
            "reason": "firmware_restart",
            "sample": 42,
            "profile": "0" * 64,
            "timeout": 5,
        }
    ]
    assert request("/printer/restart", {})[0] == 409


def test_update_manager_checks_installed_versions_and_recovery(client, tmp_path, monkeypatch):
    request, calls, status, server = client
    from unofficial.handover import updates

    def call(action, args=None):
        result = request("/server/jsonrpc", rpc("machine.update." + action, args))[1]
        return result["result"] if "result" in result else result["error"]["code"]

    assert call("status")["version_info"] == {}
    assert call("full") == 403
    path = tmp_path / "state.json"
    records = {
        name: {"version": "1", "remote_version": "2", "rollback_version": "0"}
        for name in ("klipper", "moonraker", "system", "fluidd")
    }

    def save():
        path.write_text(json.dumps(records))
        path.chmod(0o600)

    save()
    server.updates = updates.Manager(path, server.events)
    observed = []

    def tool(*args, **options):
        if args[1] == "show":
            return "LoadState=loaded\nType=oneshot\nActiveState=inactive\nRemainAfterExit=no\n"
        observed.append(args)
        assert call("status")["busy"]
        assert call("full") == 409
        for name in tuple(records):
            if (
                args[-1] == "plus4-update-full.service"
                or args[-1] == f"plus4-update-{name}.service"
            ):
                records[name].update(rollback_version=records[name]["version"], version="2")
            if args[-1] == f"plus4-recover-{name}.service":
                records[name].update(
                    version=records[name]["rollback_version"], rollback_version="2"
                )
        save()

    monkeypatch.setattr(slicer, "systemctl", tool)
    assert call("status", {"refresh": True})["version_info"]["fluidd"]["remote_version"] == "2"
    assert call("klipper") == 409
    status["print_stats"].update(state="standby", filename="")
    original = printctl.request

    def endpoint(work, method, **params):
        if method == "plus4/ownership":
            return {"profile": "0" * 64, "idle": True, "sealed": False}
        if method == "plus4/hold_power":
            calls.append(params["ticket"])
            return {"held": params["ticket"]}
        if method == "plus4/reject_power":
            assert calls.pop() == params["ticket"]
            return {"released": True}
        return original(work, method, **params)

    monkeypatch.setattr(printctl, "request", endpoint)
    for bad in (
        {"name": "../system"},
        {"name": "klipper"},
        {"name": "fluidd", "url": "https://example.invalid"},
    ):
        assert call("client", bad) in (404, -32602)
    assert call("recover", {"name": "klipper", "hard": True}) == -32602
    assert call("recover", {"name": "full"}) == 404
    assert call("client", {"name": "full"}) == 404
    assert not observed and not calls
    listener = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(listener)
    for action in ("client", "klipper", "moonraker", "system"):
        args = {"name": "fluidd"} if action == "client" else {}
        assert call(action, args) == "ok"
        name = args.get("name", action)
        assert observed[-1] == ("--user", "start", f"plus4-update-{name}.service")
        notices = list(listener.notifications())
        changes = [n["params"][0] for n in notices if n["method"] == "notify_update_response"]
        assert changes[-1]["complete"] and changes[0]["proc_id"] == changes[-1]["proc_id"]
        assert not calls
    assert call("recover", {"name": "klipper"}) == "ok"
    assert records["klipper"]["version"] == "1"
    assert call("full") == "ok" and observed[-1][-1] == "plus4-update-full.service"
    count = len(observed)
    assert call("full") == "ok" and len(observed) == count
    monkeypatch.setattr(slicer, "systemctl", lambda *args, **opts: "LoadState=not-found")
    assert call("recover", {"name": "klipper"}) == 503 and not calls
    monkeypatch.setattr(
        slicer,
        "systemctl",
        lambda *args, **opts: tool(*args, **opts) if args[1] == "show" else None,
    )
    assert call("recover", {"name": "klipper"}) == 502
    assert not calls
    server.events.disconnect(listener)


def test_account_routes_require_explicit_enablement(client):
    request, calls, _, _ = client
    assert request("/access/info")[0] == 403
    assert request("/access/login", {})[0] == 403
    assert request("/access/users/list")[0] == 403
    assert request("/server/jsonrpc", rpc("access.post_user"))[1]["error"]["code"] == 403
    assert not calls


def test_moonraker_rpc_uses_same_permissions_and_jobs(client):
    request, calls, _, server = client
    path = "/server/jsonrpc"
    assert request(path, rpc("server.info"), key="wrong")[0] == 401
    assert request(path, rpc("server.info"))[1]["result"]["klippy_connected"]
    assert request("/server/files/upload", upload())[0] == 201
    batch = [
        rpc("server.files.list", {"root": "gcodes"}, 3),
        rpc(
            "printer.objects.query",
            {"objects": {"print_stats": ["state"], "virtual_sdcard": None, "plus4_handover": None}},
            4,
        ),
    ]
    listing, query = request(path, batch)[1]
    assert listing["id"] == 3 and listing["result"][0]["path"] == "Cube 1.gcode"
    assert query == {
        "jsonrpc": "2.0",
        "id": 4,
        "result": {
            "eventtime": 42,
            "status": {"print_stats": {"state": "printing"}, "virtual_sdcard": {"progress": 0.35}},
        },
    }
    assert (
        request(path, rpc("printer.objects.query", {"objects": {"print_stats": "state"}}))[1][
            "error"
        ]["code"]
        == -32602
    )
    assert (
        request(path, rpc("printer.objects.subscribe", {"objects": {}}))[1]["error"]["code"]
        == -32601
    )
    assert request(path, rpc("printer.gcode.script", {"script": "G28"}))[1].get("error")
    assert (
        request(path, rpc("printer.print.start", {"filename": "Cube 1.gcode"}))[1]["result"] == "ok"
    )
    assert request(path, rpc("printer.gcode.script", {"script": "PAUSE"}))[1]["result"] == "ok"
    assert request(path, rpc("server.job_queue.post_job", {"filenames": ["Cube 1.gcode"]}))[1][
        "result"
    ]["queued_jobs"]
    server.control = False
    assert request(path, rpc("server.job_queue.status"))[1]["result"]["queue_state"] == "paused"
    assert request(path, rpc("printer.print.resume"))[1]["error"]["code"] == 403
    assert (
        request(path, rpc("server.files.delete_file", {"path": "gcodes/Cube 1.gcode"}))[1]["error"][
            "code"
        ]
        == 403
    )
    assert request(path, rpc("server.history.list"))[1]["result"]["count"] == 0
    assert calls == [("start", JOB), ("pause", None)]


def test_websocket_identity_filters_and_live_pause(client):
    connect = pytest.importorskip("websockets.sync.client").connect
    _, calls, state, server = client
    address = "127.0.0.1:" + str(server.server_port)
    with connect(
        "ws://" + address + "/websocket",
        origin="http://" + address,
        proxy=None,
        open_timeout=3,
        close_timeout=2,
    ) as ws:

        def call(method, params=None):
            ws.send(json.dumps(rpc(method, params)))
            return json.loads(ws.recv(timeout=3))

        assert call("printer.print.cancel")["error"]["code"] == 401
        info = {
            "client_name": "fixture",
            "type": "web",
            "version": "1",
            "url": "http://localhost",
            "api_key": KEY,
        }
        identity = call("server.connection.identify", info)["result"]["connection_id"]
        assert call("server.websocket.id")["result"]["websocket_id"] == identity
        state["print_stats"]["state"] = "printing"
        params = {"objects": {"print_stats": ["state"], "virtual_sdcard": None}}
        sub = call("printer.objects.subscribe", params)["result"]
        assert sub["status"] == {
            "print_stats": {"state": "printing"},
            "virtual_sdcard": {"progress": 0.35},
        }
        state["print_stats"]["state"] = "paused"
        event = json.loads(ws.recv(timeout=3))
        assert event == {
            "jsonrpc": "2.0",
            "method": "notify_status_update",
            "params": [{"print_stats": {"state": "paused"}}, 42],
        }
        assert call("printer.objects.subscribe", {"objects": {}})["result"]["status"] == {}
        assert call("printer.print.resume")["result"] == "ok"
        assert calls == [("resume", None)]
        assert ws.ping().wait(3)


def test_websocket_header_auth_fragmentation_and_origin(client):
    connect = pytest.importorskip("websockets.sync.client").connect
    from websockets.exceptions import InvalidStatus

    _, calls, state, server = client
    url = "ws://127.0.0.1:" + str(server.server_port) + "/websocket"
    opts = {
        "additional_headers": {"X-Api-Key": KEY},
        "proxy": None,
        "open_timeout": 3,
        "close_timeout": 2,
    }
    with pytest.raises(InvalidStatus):
        connect(url, origin="https://other.example", **opts)
    with connect(url, **opts) as ws:
        payload = json.dumps(rpc("printer.objects.query", {"objects": {"print_stats": ["state"]}}))
        ws.send([payload[:12], payload[12:]])
        assert (
            json.loads(ws.recv(timeout=3))["result"]["status"]["print_stats"]["state"] == "printing"
        )
        ws.send("{")
        assert json.loads(ws.recv(timeout=3))["error"]["code"] == -32700
        state["plus4_handover"]["instance"] = "different"
        ws.send(json.dumps(rpc("printer.print.cancel")))
        assert json.loads(ws.recv(timeout=3))["error"]["code"] == 409
        assert not calls


def test_live_file_and_queue_changes_from_http(client):
    connect = pytest.importorskip("websockets.sync.client").connect
    request, _, _, server = client
    with connect(
        "ws://127.0.0.1:" + str(server.server_port) + "/websocket",
        additional_headers={"X-Api-Key": KEY},
        proxy=None,
        open_timeout=3,
        close_timeout=2,
    ) as ws:
        ws.send(json.dumps(rpc("server.info")))
        status = json.loads(ws.recv(timeout=3))["result"]
        assert status["websocket_count"] == 1 and "job_queue" in status["components"]
        assert request("/server/files/upload", upload())[0] == 201
        event = json.loads(ws.recv(timeout=3))
        assert event["method"] == "notify_filelist_changed"
        assert event["params"][0]["action"] == "create_file"
        assert event["params"][0]["item"]["path"] == "Cube 1.gcode"
        assert request("/server/job_queue/job", {"filenames": ["Cube 1.gcode"]})[0] == 200
        event = json.loads(ws.recv(timeout=3))
        assert event["method"] == "notify_job_queue_changed"
        assert event["params"][0]["updated_queue"][0]["filename"] == "Cube 1.gcode"
        ws.send(json.dumps(rpc("server.job_queue.delete_job", {"all": True})))
        assert json.loads(ws.recv(timeout=3))["result"]["queued_jobs"] == []
        assert json.loads(ws.recv(timeout=3))["params"][0]["action"] == "jobs_removed"
        assert request("/server/files/gcodes/Cube%201.gcode", method="DELETE")[0] == 200
        assert json.loads(ws.recv(timeout=3))["params"][0]["action"] == "delete_file"


def test_browser_posts_require_matching_loopback_origin_and_key(client):
    _, calls, _, server = client
    host = "127.0.0.1:" + str(server.server_port)

    def post(origin, key=KEY):
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            conn.request(
                "POST",
                "/server/jsonrpc",
                json.dumps(rpc("printer.print.pause")),
                {"Content-Type": "application/json", "Origin": origin, "X-Api-Key": key},
            )
            return conn.getresponse().status
        finally:
            conn.close()

    assert post("http://" + host) == 200
    assert post("http://" + host, "wrong") == 401
    assert post("http://localhost:12345") == 403
    assert post("null") == 403
    assert calls == [("pause", None)]


def test_camera_discovery_snapshot_and_stream(client):
    from unofficial.handover import camera

    request, calls, _, server = client
    server.control = False
    assert request("/server/webcams/list") == (200, {"result": {"webcams": []}})
    assert request("/webcam/?action=snapshot")[0] == 404
    jpeg = b"\xff\xd8\xff\xe0" + bytes(50) + b"\xff\xd9"

    def feed(stop):
        while not stop.is_set():
            yield jpeg
            stop.wait(0.01)

    device = camera.Camera(feed)
    server.camera = device
    server.resources.callback(device.close)
    [cam] = request("/server/jsonrpc", rpc("server.webcams.list"))[1]["result"]["webcams"]
    assert request("/server/webcams/item?uid=" + cam["uid"])[1]["result"]["webcam"] == cam
    assert request("/server/webcams/test?name=" + cam["name"], {})[1]["result"][
        "snapshot_reachable"
    ]
    assert request(cam["snapshot_url"], key="wrong")[0] == 401
    assert request(cam["snapshot_url"]) == (200, jpeg)
    assert request(cam["snapshot_url"] + "&cacheBust=1798818509162") == (200, jpeg)
    for value in ("", "abc", "1&cacheBust=2", "123456789012345678901", "1&url=x"):
        assert request(cam["snapshot_url"] + "&cacheBust=" + value)[0] == 400
    assert request("/webcam/?action=snapshot&url=other")[0] == 400
    ticket = request("/access/oneshot_token")[1]["result"]
    path = cam["stream_url"] + "&cacheBust=1798818509163&token=" + ticket
    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        assert response.status == 200 and "multipart/x-mixed-replace" in response.getheader(
            "Content-Type"
        )
        for _ in range(2):
            assert response.readline().startswith(b"--")
            assert response.readline() == b"Content-Type: image/jpeg\r\n"
            assert int(response.readline().split(b":")[1]) == len(jpeg)
            assert response.readline() == b"\r\n"
            assert response.read(len(jpeg) + 2) == jpeg + b"\r\n"
    finally:
        conn.close()
    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        conn.request("GET", path)
        assert conn.getresponse().status == 401
    finally:
        conn.close()
    assert not calls


def test_invalid_camera_never_returns_html_or_stream_control(client):
    from unofficial.handover import camera

    request, calls, _, server = client
    device = camera.Camera(lambda stop: iter([b"<html>not a snapshot</html>"]))
    server.camera = device
    server.resources.callback(device.close)
    assert request("/webcam/?action=snapshot")[0] == 503
    assert request("/webcam/?action=command")[0] == 400
    assert (
        request("/server/webcams/item", {"name": "url", "snapshot_url": "http://external.invalid"})[
            0
        ]
        == 404
    )
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="Recording directory ownership")
def test_timelapse_settings_and_recorded_files(client, tmp_path):

    from unofficial.handover import timelapse

    request, calls, state, server = client
    folder = tmp_path / "captures"
    folder.mkdir(mode=0o700)
    server.recorder = server.resources.enter_context(
        timelapse.Recorder(folder, SimpleNamespace(frame=lambda after: (after + 1, b"JPEG")))
    )
    machine = "/machine/timelapse/"
    assert request(machine + "settings")[1]["result"]["mode"] == "layermacro"
    for value in (False, True):
        assert request(machine + "settings?enabled=" + str(value), method="POST")[0] == 200
        assert request(machine + "settings")[1]["result"]["enabled"] is value
    assert (
        request(machine + "settings", {"mode": "hyperlapse", "autorender": False})[1]["result"][
            "mode"
        ]
        == "hyperlapse"
    )
    options = {
        "rotation": 270,
        "flip_x": True,
        "duplicatelastframe": 0,
        "variable_fps": True,
        "targetlength": 8,
    }
    changed = request("/server/jsonrpc", rpc("machine.timelapse.post_settings", options))[1][
        "result"
    ]
    assert all(changed[key] == value for key, value in options.items())
    assert request(machine + "settings", {"variable_fps_max": 2, "rotation": 90})[0] == 400
    assert request(machine + "settings")[1]["result"] == changed
    assert request(machine + "settings", {"output_framerate": 100})[0] == 400
    assert request(machine + "render", {})[0] == 409
    server.recorder.observe(state, lambda: state)
    frame = request(machine + "lastframeinfo")[1]["result"]["lastframefile"]
    assert request("/server/files/timelapse_frames/" + frame) == (200, b"JPEG")
    state["print_stats"]["state"] = "complete"
    server.recorder.observe(state, lambda: state)
    assert request("/server/jsonrpc", rpc("machine.timelapse.saveframes"))[1]["result"] == "ok"
    server.recorder.worker.join(5)
    [entry] = request("/server/files/list?root=timelapse")[1]["result"]
    assert entry["path"].endswith(".zip")
    directory = "/server/files/directory?path="
    assert request(directory + "timelapse")[1]["result"]["files"][0]["filename"] == entry["path"]
    frames = "timelapse_frames"
    listing = request(directory + frames)[1]["result"]
    assert listing["dirs"][0]["dirname"] == frame.split("/")[0]
    assert listing["root_info"]["permissions"] == "r"
    details = request(directory + frames + "/" + frame.split("/")[0])[1]["result"]
    assert details["files"][0]["filename"] == "000001.jpg"
    assert request(directory + frames + "/..")[0] == 404
    assert request("/server/files/list?root=" + frames)[1]["result"][0]["path"] == frame
    path = "/server/files/timelapse/" + entry["path"]
    assert request(path)[1].startswith(b"PK")
    assert request("/server/files/timelapse/../settings.json")[0] == 404
    server.control = False
    assert request(path, method="DELETE")[0] == 403
    assert request(machine + "settings", {"enabled": False})[0] == 403
    server.control = True
    assert request(path, method="DELETE")[1]["result"]["action"] == "delete_file"
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="Recording directory ownership")
def test_recorder_isolated_from_control_and_recovers_after_camera_failure(
    client, tmp_path, monkeypatch
):
    import time

    _, calls, status, _ = client
    attempt = threading.Event()
    resume = threading.Event()

    def frame(after):
        if not attempt.is_set():
            attempt.set()
            raise slicer.Failure(503, "missing camera")
        assert resume.wait(5)
        return after + 1, b"camera frame"

    folder = tmp_path / "record"
    folder.mkdir(mode=0o700)
    status["print_stats"]["info"] = {"current_layer": 1}
    with slicer.Server(
        tmp_path, KEY, control=True, camera_source="mjpeg", recording=folder, port=0
    ) as server:
        monkeypatch.setattr(server.camera, "frame", frame)
        session = slicer.bridge_rpc.Session(server, live=True)
        server.events.connect(session)
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        try:
            assert attempt.wait(5)
            assert server.invoke("POST", "/printer/print/cancel", {}) == "ok"
            assert calls == [("cancel", None)]
            assert server.recorder.info()["framecount"] == 0
            status["print_stats"]["filename"] = "tmpother.gcode"
            resume.set()
            deadline = time.monotonic() + 5
            while not server.recorder.info()["framecount"] and time.monotonic() < deadline:
                time.sleep(0.05)
            assert (
                server.recorder.info()["framecount"] == 1
                and server.recorder.info()["error"] is None
            )
            file = server.recorder.info()["lastframefile"]
            events = [
                event["params"][0]
                for event in server.events.pending(session)
                if event["method"] == "notify_timelapse_event"
            ]
            assert events[0] == {"action": "newframe", "status": "error"}
            assert events[-1] == {
                "action": "newframe",
                "status": "success",
                "frame": "1",
                "framefile": file,
            }
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            try:
                conn.request(
                    "GET",
                    "/server/files/timelapse_frames/" + file,
                    headers={"X-Api-Key": KEY, "Range": "bytes=2-4"},
                )
                response = conn.getresponse()
                assert response.status == 206 and response.read() == b"mer"
            finally:
                conn.close()
        finally:
            resume.set()
            server.shutdown()
            worker.join()


def test_stock_browser_paths_and_directory_lifecycle(client):
    request, calls, _, server = client
    route = "/server/files/directory"
    root = route + "?path=gcodes/"
    assert request(root)[1]["result"]["dirs"] == []
    assert request(root + "/.cache")[1]["result"]["files"] == []
    assert request(root + "..")[0] == 404
    directory = {"path": "gcodes/models"}
    assert request(route, directory)[1]["result"]["action"] == "create_dir"
    assert request(route, directory)[0] == 409
    assert request(root)[1]["result"]["dirs"][0]["dirname"] == "models"
    assert request(root + "/models")[1]["result"]["files"] == []
    request("/server/files/upload", upload(path="models"))
    assert request(root + "models", method="DELETE")[0] == 409
    assert request(root + "models&force=true", method="DELETE")[0] == 400
    assert request("/server/files/gcodes/models/Cube%201.gcode", method="DELETE")[0] == 200
    assert request(root + "models")[0] == 200
    server.control = False
    assert request(root + "models", method="DELETE")[0] == 403
    server.control = True
    response = request(
        "/server/jsonrpc", rpc("server.files.delete_directory", dict(directory, force=False))
    )
    assert response[1]["result"]["action"] == "delete_dir"
    assert request(root + "models")[0] == 404
    assert not calls


def test_rename_and_copy_with_pinned_profile_and_locked_queue(client):
    request, calls, state, server = client
    files = "/server/files/"
    assert request(files + "upload", upload(name="test.gcode"))[0] == 201
    before = server.library.metadata("test.gcode")
    params = {"source": "gcodes/test.gcode", "dest": "gcodes/new.gcode"}
    server.control = False
    assert request(files + "move", params)[0] == 403
    server.control = True
    for dest in (
        "config/a.gcode",
        "gcodes/../outside.gcode",
        "gcodes/new.3mf",
        "gcodes/.thumbs/a.gcode",
        "gcodes/b.txt",
        "gcodes//a.gcode",
    ):
        assert request(files + "copy", dict(params, dest=dest))[0] == 400
    server.queue.enqueue(["test.gcode"], False)
    assert request(files + "move", params)[0] == 409
    copy = request("/server/jsonrpc", rpc("server.files.copy", params))[1]["result"]
    assert copy["action"] == "create_file" and copy["item"]["path"] == "new.gcode"
    assert before["uuid"] != server.library.metadata("new.gcode")["uuid"]
    assert request(files + "gcodes/new.gcode") == (200, JOB)
    assert request(files + "copy", params)[0] == 409
    server.queue.remove(None)
    assert request(files + "move", params)[0] == 409
    server.invoke("POST", files + "directory", {"path": "gcodes/parts"})
    result = request(files + "move", dict(params, dest="gcodes/parts"))[1]["result"]
    assert result["action"] == "move_file" and result["source_item"]["path"] == "test.gcode"
    assert result["item"]["path"] == "parts/test.gcode"
    assert request(files + "gcodes/test.gcode")[0] == 404
    assert server.library.metadata("parts/test.gcode")["uuid"] == before["uuid"]
    state["profile"] = "f" * 64
    for name in ("parts/test.gcode", "new.gcode"):
        assert request("/printer/print/start", {"filename": name})[0] == 409
    assert not calls


def test_directory_changes_preserve_previews_and_rollback_in_one_transaction(client):
    request, calls, state, server = client
    files = "/server/files/"
    png = b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    job = b"; thumbnail begin 1x1 %d\n; " % len(png) + png + b"\n; thumbnail end\n" + JOB
    for name in ("a.gcode", "b.gcode"):
        assert request(files + "upload", upload(job, name, path="shelf/jobs"))[0] == 201
    assert request(files + "directory", {"path": "gcodes/shelf/empty"})[0] == 200
    paths = {"source": "gcodes/shelf", "dest": "gcodes/archive"}
    state["print_stats"]["filename"] = "shelf/jobs/b.gcode"
    assert request(files + "move", paths)[0] == 409
    state["print_stats"]["state"] = "standby"
    assert request(files + "copy", dict(paths, dest="gcodes/shelf/jobs"))[0] == 409
    with server.library.connect() as db:
        db.execute("""CREATE TRIGGER storage_error BEFORE UPDATE OF name ON jobs
                WHEN NEW.name='archive/jobs/b.gcode' BEGIN SELECT RAISE(ABORT,'disk'); END;""")
    assert request(files + "move", paths)[0] == 503
    assert request(files + "directory?path=gcodes/archive")[0] == 404

    def preview(folder):
        name = folder + "/jobs/a.gcode"
        path = server.library.metadata(name, thumbnails=True)[0]["thumbnail_path"]
        assert path.startswith(folder + "/jobs/.thumbs/")
        assert request(files + "gcodes/" + path) == (200, base64.b64decode(png))
        return path

    original = preview("shelf")
    with server.library.connect() as db:
        db.execute("DROP TRIGGER storage_error")
    assert request(files + "move", paths)[1]["result"]["action"] == "move_dir"
    assert request(files + "gcodes/" + original)[0] == 404
    assert preview("archive").split("/")[-1] == original.split("/")[-1]
    assert request(files + "directory?path=gcodes/archive/empty")[0] == 200
    assert (
        request(files + "copy", {"source": "gcodes/archive", "dest": "gcodes/shelf"})[1]["result"][
            "action"
        ]
        == "create_dir"
    )
    assert preview("shelf") != original
    assert request(files + "directory?path=gcodes/shelf/empty")[0] == 200
    assert request(files + "gcodes/shelf/jobs/b.gcode") == (200, job)
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
def test_mounted_usb_library_and_frozen_start(client, tmp_path, monkeypatch):
    from unofficial.handover import usb

    request, calls, status, server = client
    media = tmp_path / "mounted"
    folder = media / "models"
    folder.mkdir(parents=True)
    path = folder / "part.gcode"
    path.write_bytes(JOB)
    (folder / "other.cfg").write_bytes(b"private")
    (media / "link.gcode").symlink_to(path)
    (media / "bad").symlink_to(folder)
    (media / "hard.gcode").hardlink_to(folder / "other.cfg")
    os.mkfifo(media / "blocked.gcode")
    server.usb = usb.Media(media, server)
    server.usb.refresh()
    base = "/server/files/"
    directory = base + "directory?path=gcodes"
    assert request(directory)[1]["result"]["dirs"][0]["dirname"] == "USB"
    assert request(directory + "//USB")[1]["result"]["dirs"][0]["dirname"] == "models"
    [item] = request(base + "list")[1]["result"]
    name = "USB/models/part.gcode"
    assert item["path"] == name and item["permissions"] == "r"
    assert request(base + "gcodes/" + name) == (200, JOB)
    revision = request(base + "metadata?filename=" + name)[1]["result"]["uuid"]
    assert request(base + "gcodes/" + name, method="DELETE")[0] == 403
    assert (
        request(base + "delete_batch_file", {"path": ["gcodes/" + name]}, method="DELETE")[0] == 403
    )
    assert request(base + "upload", upload(path="USB"))[0] == 403
    assert request(base + "directory", {"path": "gcodes/USB/new"})[0] == 403
    assert (
        request(base + "move", {"source": "gcodes/" + name, "dest": "gcodes/test.gcode"})[0] == 403
    )
    assert not calls
    status["print_stats"]["state"] = "standby"
    assert request("/printer/print/start", {"filename": name})[0] == 200
    assert calls == [("start", JOB)]
    path.write_bytes(JOB + b";changed\n")
    assert request("/printer/print/start", {"filename": name})[0] == 409
    server.usb.refresh()
    with pytest.raises(slicer.Failure, match="changed"):
        server.start(name, revision)
    assert (
        request(base + "copy", {"source": "gcodes/" + name, "dest": "gcodes/local.gcode"})[0] == 200
    )
    media.rename(tmp_path / "detached")
    assert request("/printer/print/start", {"filename": name})[0] == 409
    server.usb.refresh()
    assert request(directory + "/USB")[0] == 404
    assert request(base + "gcodes/local.gcode") == (200, JOB + b";changed\n")
    assert len(calls) == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptors")
def test_usb_cannot_hide_existing_library_or_fetch_symlink(client, tmp_path):
    request, _, _, server = client
    folder = tmp_path / "real"
    folder.mkdir()
    link = tmp_path / "usb"
    link.symlink_to(folder)
    with pytest.raises(ValueError):
        slicer.Server(tmp_path, KEY, port=0, usb_directory=link)
    request("/server/files/upload", upload(path="USB"))
    from unofficial.handover import usb

    with pytest.raises(ValueError, match="USB"):
        usb.Media(folder, server)


@pytest.mark.skipif(os.name != "posix", reason="Linux media monitor")
def test_usb_monitor_indexes_only_plate_one_and_releases_detached_cache(client, tmp_path):
    import time

    _, calls, _, _ = client
    mount = tmp_path / "test-media"
    mount.mkdir()
    with zipfile.ZipFile(mount / "plates.3mf", "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", JOB)
        archive.writestr("Metadata/plate_2.gcode", JOB * 2)
    (mount / "invalid.3mf").write_bytes(b"malformed")
    with slicer.Server(tmp_path, KEY, port=0, usb_directory=mount) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,))
        worker.start()
        try:

            def wait(predicate):
                deadline = time.monotonic() + 6
                while not predicate():
                    assert time.monotonic() < deadline
                    time.sleep(0.05)

            name = "USB/plates.3mf"
            wait(lambda: server.usb.skipped and name in server.usb.versions)
            files = server.invoke("GET", "/server/files/list", {})
            assert len(files) == 1 and files[0]["size"] == len(JOB)
            assert server.invoke("GET", "/server/info", {})["warnings"][-1].startswith(
                "USB scan incomplete"
            )
            assert not server.library.items(True)
            mount.rename(tmp_path / "ejected")
            wait(lambda: not server.usb.online and not server.usb.versions)
            assert server.invoke("GET", "/server/files/list", {}) == [] and not calls
        finally:
            server.shutdown()
            worker.join(5)
        assert not worker.is_alive()


@pytest.mark.skipif(os.name != "posix", reason="Linux media monitor")
def test_usb_cache_limit_and_shutdown_stop_before_another_read(client, tmp_path, monkeypatch):
    from unofficial.handover import usb

    _, _, _, server = client
    root = tmp_path / "mounted"
    root.mkdir()
    for name in ("a.gcode", "b.gcode", "c.gcode"):
        (root / name).write_bytes(JOB)
    server.usb = usb.Media(root, server)
    stop = threading.Event()
    original = server.usb.index
    attempts = []

    def index(name, key):
        attempts.append(name)
        stop.set()
        return original(name, key)

    monkeypatch.setattr(server.usb, "index", index)
    server.usb.refresh(stop)
    assert len(attempts) == 1
    monkeypatch.setattr(server.usb, "index", original)
    monkeypatch.setattr(usb, "MAX_CACHE", len(JOB))
    server.usb.refresh()
    assert len(server.usb.versions) == 1 and server.usb.skipped == 2
    assert not server.library.items(True)


def test_temperature_store_history_and_optional_monitors(client):
    request, calls, status, server = client
    path = "/server/temperature_store"
    chamber = "temperature_sensor chamber_guard"
    fan = "temperature_fan adaptive_board_fan"
    status["heaters"] = {
        "available_sensors": ["extruder", fan, "private"],
        "available_monitors": [chamber],
    }
    status["extruder"] = {"temperature": 200, "target": 205, "power": 0.7}
    status[fan] = {"temperature": 49, "target": 40, "speed": 0.5}
    status[chamber] = {"temperature": None}
    status["private"] = {"temperature": 33}

    def record(t):
        server.temperatures.observe({"status": status, "eventtime": t})

    record(50)
    status["extruder"]["temperature"] = 201
    record(50.2)
    status["extruder"]["temperature"] = 202
    status[chamber]["temperature"] = 35.4
    record(51)
    expected = {
        "extruder": {"temperatures": [200, 202], "targets": [205, 205], "powers": [0.7, 0.7]},
        fan: {"temperatures": [49, 49], "targets": [40, 40], "speeds": [0.5, 0.5]},
    }
    assert request(path) == (200, {"result": expected})
    expected[chamber] = {"temperatures": [None, 35.4]}
    assert (
        request("/server/jsonrpc", rpc("server.temperature_store", {"include_monitors": True}))[1][
            "result"
        ]
        == expected
    )
    assert request(path + "?include_monitors=true")[1]["result"] == expected
    assert request(path + "?include_monitors=maybe")[0] == 400
    assert request(path + "?extra=1")[0] == 400
    assert request(path, key="wrong")[0] == 401
    assert request("/printer/objects/query?temperature_sensor%20chamber_guard=temperature")[1][
        "result"
    ]["status"] == {chamber: {"temperature": 35.4}}
    assert not calls


def test_temperature_store_is_bounded_and_resets_on_sampling_gap(client):
    request, calls, status, server = client
    path = "/server/temperature_store"
    status["heaters"] = {"available_sensors": ["heater_bed"]}

    def record(t, value):
        status["heater_bed"] = {"temperature": value}
        server.temperatures.observe({"status": status, "eventtime": t})

    for t in range(1202):
        record(50 + t, t)
    record(900, 999)
    assert request(path)[1]["result"]["heater_bed"]["temperatures"] == list(range(2, 1202))
    record(1300, 28)
    assert request(path)[1]["result"] == {"heater_bed": {"temperatures": [28]}}
    record(1301, float("nan"))
    assert request(path)[1]["result"] == {}
    status["plus4_handover"]["instance"] = "other"
    assert request(path)[0] == 409
    assert not calls


@pytest.mark.parametrize(
    ("channel", "phase", "expected"),
    [
        ("colour", "end_parking", "abort-change"),
        ("colour", "runout_wait", "abort-change"),
        ("colour", "printing", None),
        ("colour", "fault", None),
        ("feed", "to_path", "abort-feed"),
        ("feed", "to_inlet", "abort-feed"),
        ("feed", "idle", None),
        ("feed", "awaiting_confirmation", None),
    ],
)
def test_box_flow_stop_only_routes_active_exchange(client, monkeypatch, channel, phase, expected):
    request, calls, status, server = client
    status["plus4_handover"].update({channel: {"phase": phase}, "slot": "slot1"})
    original = printctl.request

    def route(work, method, **params):
        if method == "objects/query":
            return original(work, method, **params)
        assert method == "plus4/" + channel
        assert params["instance"] == "session" and params["sample"] == 42
        if channel == "feed":
            assert params["slot"] == "slot1"
        calls.append(params["action"])
        return {"phase": phase}

    monkeypatch.setattr(printctl, "request", route)
    path = "/printer/multi_color_controller/flow_stop"
    assert request(path, {}, key="invalid")[0] == 401
    assert request(path, {"slot": "slot2"})[0] == 400
    server.control = False
    assert request(path, {})[0] == 403
    server.control = True
    assert not calls
    with server.exclusive():
        if expected:
            assert request(path, {}) == (200, {"result": "ok"})
            assert (
                request("/server/jsonrpc", rpc("printer.multi_color_controller.flow_stop"))[1][
                    "result"
                ]
                == "ok"
            )
            assert calls == [expected, expected]
        else:
            assert request(path, {})[0] == 409
            assert not calls


def test_start_prepared_plate_with_stock_local_parameters(client):
    request, calls, _, _ = client
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as contents:
        contents.writestr("Metadata/plate_1.gcode", b"wrong")
        contents.writestr("Metadata/plate_2.gcode", JOB)
    filename = "fixture.3mf"
    assert (
        request("/server/files/upload", upload(archive.getvalue(), filename, plateindex=2))[0]
        == 201
    )
    metadata = request("/server/files/metadata?filename=" + filename)[1]["result"]
    assert metadata["plateindex"] == "2"
    params = {
        "filename": filename,
        "plateindex": "2",
        "uid": "native",
        "fileurl": "",
        "need_extract": True,
    }
    for change in (
        {"plateindex": "1"},
        {"plateindex": True},
        {"uid": "cloud-123"},
        {"need_extract": 1},
        {"fileurl": "https://invalid.example/file"},
        {"consumable": [0, 1]},
    ):
        assert request("/printer/print/start", dict(params, **change))[0] in (400, 409)
    assert not calls
    assert request("/printer/print/start", params) == (200, {"result": "ok"})
    assert (
        request(
            "/server/jsonrpc",
            rpc("printer.print.start", dict(params, need_extract=False, plateindex=2)),
        )[1]["result"]
        == "ok"
    )
    assert calls == [("start", JOB)] * 2
    assert request("/server/files/upload", upload(name="plain.gcode"))[0] == 201
    assert request("/printer/print/start", dict(params, filename="plain.gcode"))[0] == 409
    assert (
        request("/printer/print/start", dict(params, filename="plain.gcode", plateindex=1))[0]
        == 200
    )
    assert len(calls) == 3


@pytest.mark.parametrize("transport", ["delete", "jsonrpc"])
def test_stock_batch_file_delete(client, transport):
    request, calls, _, server = client
    path = "/server/files/delete_batch_file"
    for name in ("A.gcode", "B.gcode", "C.gcode"):
        assert request("/server/files/upload", upload(name=name))[0] == 201
    session = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(session)
    request_data = {"path": ["gcodes/B.gcode", "gcodes/A.gcode"]}
    if transport == "jsonrpc":
        result = request("/server/jsonrpc", rpc("server.files.delete_batch_file", request_data))
    else:
        result = request(path, request_data, method="DELETE")
    assert result[0] == 200 and result[1]["result"]["status"] == "batch_completed"
    details = result[1]["result"]["details"]
    assert [d["item"]["path"] for d in details] == ["B.gcode", "A.gcode"]
    assert [e["params"][0] for e in server.events.pending(session)] == details
    assert (
        request(path + "?path=gcodes/C.gcode", method="DELETE")[1]["result"]["action"]
        == "delete_file"
    )
    assert not request("/server/files/list")[1]["result"] and not calls


@pytest.mark.parametrize(
    "invalid,code",
    [
        ("gcodes/missing.gcode", 404),
        ("gcodes/B.gcode", 409),
        ("config/example.cfg", 400),
        ("gcodes/A.gcode", 400),
        ("gcodes/../A.gcode", 400),
        (None, 400),
    ],
)
def test_batch_refusal_is_atomic(client, invalid, code):
    request, calls, _, server = client
    path = "/server/files/delete_batch_file"
    for name in ("A.gcode", "B.gcode"):
        assert request("/server/files/upload", upload(name=name))[0] == 201
    assert request("/server/job_queue/job", {"filenames": ["B.gcode"]})[0] == 200
    session = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(session)
    body = {"path": ["gcodes/A.gcode", invalid]}
    assert request(path, body, method="DELETE")[0] == code
    server.control = False
    assert request(path, {"path": "gcodes/A.gcode"}, method="DELETE")[0] == 403
    assert len(request("/server/files/list")[1]["result"]) == 2 and not calls
    assert not server.events.pending(session)


def test_batch_cannot_remove_selected_job(client):
    request, _, state, _ = client
    assert request("/server/files/upload", upload(name="A.gcode"))[0] == 201
    state["print_stats"] = {"state": "paused", "filename": "A.gcode"}
    route = "/server/files/delete_batch_file"
    assert request(route, {"path": ["gcodes/A.gcode"]}, method="DELETE")[0] == 409
    assert len(request("/server/files/list")[1]["result"]) == 1


def test_fluidd_preference_roundtrip(client):
    request, calls, _, server = client
    url = "/server/database/item"
    path = "/server/jsonrpc"
    section = {"namespace": "fluidd"}
    args = dict(section, key=["uiSettings", "theme.name"])
    theme = {"dark": True, "custom": ["a", 0, None]}
    assert "database" in request("/server/info")[1]["result"]["components"]
    assert request("/server/database/list")[1]["result"] == {"namespaces": [], "backups": []}
    saved = dict(args, value=theme)
    assert request(path, rpc("server.database.post_item", saved))[1]["result"] == saved
    assert request(path, rpc("server.database.get_item", args))[1]["result"] == saved
    assert request(path, rpc("server.database.list"))[1]["result"]["namespaces"] == ["fluidd"]
    assert request(url, dict(section, key="uiSettings.lang", value="en"))[0] == 200
    query = url + "?namespace=fluidd"
    expected = {"theme.name": theme, "lang": "en"}
    assert request(query)[1]["result"] == dict(section, key=None, value={"uiSettings": expected})
    assert request(query + "&key=uiSettings")[1]["result"]["value"] == expected
    server.control = False
    assert request(query + "&key=uiSettings.lang", method="DELETE")[0] == 403
    assert request(url, saved)[0] == 403
    assert request(query + "&key=uiSettings.lang")[1]["result"]["value"] == "en"
    server.control = True
    assert request(path, rpc("server.database.delete_item", args))[1]["result"] == saved
    assert request(query + "&key=uiSettings.lang", method="DELETE")[1]["result"]["value"] == "en"
    assert request(query + "&key=uiSettings.lang")[0] == 404
    assert request("/server/database/list")[1]["result"]["namespaces"] == []
    assert not calls


def test_preferences_isolated_and_bounded(client):
    request, calls, _, _ = client
    url = "/server/database/item"
    item = {"namespace": "fluidd", "key": "settings", "value": "theme"}
    for namespace in ("moonraker", "mqtt", "config", "user", "history", "jobs"):
        assert request(url, dict(item, namespace=namespace))[0] == 403
        assert request(url + "?namespace=" + namespace)[0] == 403
    for key in ("", "x..y", [], [1], None, ["a"] * 33, "__proto__.bad"):
        assert request(url, dict(item, key=key))[0] == 400
    assert request(url, dict(item, value={"nested": {"constructor": True}}))[0] == 400
    assert request(url, dict(item, value=float("nan")))[0] == 400
    assert request(url, item)[0] == 200
    assert request(url, dict(item, key="settings.child"))[0] == 409
    assert request(url + "?namespace=fluidd&key=settings")[1]["result"] == item
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="Persistent storage requires POSIX ownership")
def test_dashboard_preferences_survive_restart_and_failed_write(client, tmp_path):
    request, calls, _, _ = client
    root = tmp_path / "dashboard"
    root.mkdir(mode=0o700)
    url = "/server/database/item"
    key = {"namespace": "fluidd", "key": "uiSettings.layout"}
    with slicer.Server(tmp_path, KEY, port=0, library=root, control=True) as server:
        server.invoke("POST", url, dict(key, value=["printer", "camera"]))
        server.invoke(
            "POST",
            "/server/database/config/update",
            {"section": "general", "key": "language", "value": "fr_FR"},
        )
        with pytest.raises(slicer.Failure) as exc:
            server.invoke("POST", url, dict(key, value="x" * 65536))
        assert exc.value.status == 413
    with slicer.Server(tmp_path, "0" * 64, port=0, library=root) as server:
        assert server.invoke("GET", url, key)["value"] == ["printer", "camera"]
        assert (
            server.invoke("POST", "/server/database/config/select_all", {})["general.language"]
            == "fr_FR"
        )
    assert request(url + "?namespace=fluidd")[1]["result"]["value"] == {}
    assert not calls


def test_fluidd_proxy_token_and_api_key_must_both_be_valid(client):
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    request, _, _, server = client
    host = "127.0.0.1:" + str(server.server_port)

    def open_socket(ticket, key=KEY):
        return connect(
            "ws://" + host + "/websocket?token=" + ticket,
            additional_headers={"X-Api-Key": key},
            origin="http://" + host,
            proxy=None,
            open_timeout=3,
        )

    ticket = request("/access/oneshot_token")[1]["result"]
    with open_socket(ticket) as ws:
        ws.send(json.dumps(rpc("server.info")))
        assert json.loads(ws.recv(timeout=3))["result"]["klippy_connected"]
    with pytest.raises(InvalidStatus) as used:
        open_socket(ticket)
    assert used.value.response.status_code == 401
    ticket = request("/access/oneshot_token")[1]["result"]
    with pytest.raises(InvalidStatus) as invalid:
        open_socket(ticket, "bad")
    assert invalid.value.response.status_code == 401


def test_stock_dashboard_bootstrap(client):
    request, calls, state, server = client
    state["configfile"] = {
        "settings": {
            "printer": {"max_velocity": 600.0, "kinematics": "corexy", "secret": "private"},
            "extruder": {"min_temp": 0.0, "max_temp": 330.0, "sensor_pin": "private"},
            "mcu": {"serial": "private"},
            "virtual_sdcard": {"path": "private"},
            "gcode_macro cancel_print": {"gcode": "private"},
            "gcode_macro START": {"gcode": "private"},
        },
        "config": {"printer": {"max_velocity": "600", "private": "private"}},
    }

    def call(method, params=None):
        status, body = request("/server/jsonrpc", rpc(method, params))
        assert status == 200 and "result" in body, (method, body)
        assert "private" not in str(body)
        return body["result"]

    files = call("server.files.list", {"root": "config"})
    assert len(files) == 1 and files[0]["permissions"] == "r"
    info = call("machine.system_info")["system_info"]
    assert info["cpu_info"]["cpu_count"] > 0 and info["provider"] == "none"
    assert call("machine.proc_stats")["websocket_connections"] == 0
    for root in ("gcodes", "config"):
        listing = call("server.files.get_directory", {"path": root, "root": root, "extended": True})
        assert listing["root_info"]["name"] == root
    profile = call("printer.objects.query", {"objects": {"configfile": None}})["status"][
        "configfile"
    ]
    assert profile["settings"]["extruder"]["max_temp"] == 330.0
    assert profile["config"]["gcode_macro CANCEL_PRINT"] == {}
    assert profile["settings"]["virtual_sdcard"] == {}
    assert "pause_resume" not in profile["config"]
    assert profile["config"]["printer"]["max_velocity"] == "600"
    path = "/server/files/config/" + files[0]["path"]
    assert request(path, key="bad")[0] == 401
    code, content = request(path)
    assert (
        code == 200
        and b"private" not in content
        and b"[printer]" in content
        and len(content) == files[0]["size"]
    )
    assert request(path, method="DELETE")[0] == 404
    assert request("/server/files/config/../printer.cfg")[0] == 404
    assert request("/server/files/directory?root=config&path=gcodes")[0] == 400
    assert call("server.gcode_store") == {"gcode_store": []}
    assert "PAUSE" in call("printer.gcode.help")
    server.control = False
    assert "PAUSE" not in call("printer.gcode.help")
    assert not calls


def dashboard_form(data=JOB, fields=(("path", ""), ("root", "gcodes"))):
    return (
        b'--sample\r\nContent-Disposition: form-data; name="file"; filename="Demo.gcode"\r\n'
        b"Content-Type: text/plain\r\n\r\n"
        + data
        + b"".join(
            f'\r\n--sample\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}'.encode()
            for key, value in fields
        )
        + b"\r\n--sample--\r\n"
    )


def test_stock_dashboard_file_first_roundtrip_and_start(client):
    request, calls, _, _ = client
    path = "/server/files/upload"
    assert request(path, dashboard_form())[0] == 201
    assert request("/server/files/gcodes/Demo.gcode") == (200, JOB)
    data = dashboard_form(fields=(("path", "folder"), ("root", "gcodes"), ("print", "true")))
    status, result = request(path, data)
    assert status == 201 and result["print_started"]
    assert calls == [("start", JOB)]
    assert request("/server/files/gcodes/folder/Demo.gcode?date=1234567890123") == (200, JOB)


@pytest.mark.parametrize(
    "tail",
    [
        (("root", "config"),),
        (("path", "../jobs"),),
        (("print", "true"), ("print", "false")),
        (("root", "gcodes"), ("file", "overlap")),
        (("unknown", "x"),),
        (("print", "true"), ("root", "USB")),
    ],
)
def test_invalid_dashboard_tail_never_published_or_started(client, tail):
    request, calls, _, _ = client
    assert request("/server/files/upload", dashboard_form(fields=tail))[0] == 400
    assert not request("/server/files/list")[1]["result"] and not calls


@pytest.mark.parametrize("width", [1, 3, 7, 12, 19, 65536])
def test_multipart_split_and_near_boundary_preserves_bytes(width, monkeypatch):
    monkeypatch.setattr(slicer, "CHUNK", width)
    data = b";" + b"." * 60 + b"\r\n--sample-no\r\n;--sample\n" + JOB
    message = dashboard_form(data)
    out = io.BytesIO()
    result = slicer.fields(io.BytesIO(message), len(message), "sample", out)
    assert result == {"file": "Demo.gcode", "path": "", "root": "gcodes"}
    assert out.getvalue() == data


def test_console_bounded_and_live(client):
    request, calls, state, server = client
    server.control = False
    state.update(
        extruder={"temperature": 23.5, "target": 0},
        heater_bed={"temperature": 24, "target": 0},
        gcode_move={"gcode_position": [1.2, 0, 4, 0]},
    )
    session = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(session)
    state["heater_generic chamber"] = {}
    for command in ("M105", "M114", "STATUS", "HELP"):
        assert (
            request("/server/jsonrpc", rpc("printer.gcode.script", {"script": command}))[1][
                "result"
            ]
            == "ok"
        )
    events = server.events.pending(session)
    assert [e["method"] for e in events] == ["notify_gcode_response"] * 4
    assert events[0]["params"] == ["T:23.5 /0.0 B:24.0 /0.0"]
    assert "X:1.200" in events[1]["params"][0]
    assert "PAUSE" not in events[-1]["params"][0]
    assert request("/printer/gcode/script", {"script": "M105\nG28"})[0] == 403
    rows = request("/server/gcode_store?count=2")[1]["result"]["gcode_store"]
    assert [r["type"] for r in rows] == ["command", "response"]
    assert rows[0]["message"] == "HELP" and rows[1]["message"] == events[-1]["params"][0]
    assert request("/server/gcode_store?count=-1")[0] == 400
    assert not calls


def test_host_sampling_and_live_opt_in(client, monkeypatch):
    _, _, _, server = client
    session = slicer.bridge_rpc.Session(server, live=True)
    assert session.stats_update() is None
    fixture = {
        "/proc/stat": "cpu 10 0 10 80\ncpu0 10 0 10 80\n",
        "/proc/uptime": "453.80 12.00\n",
        "/proc/meminfo": "MemTotal: 2000 kB\nMemAvailable: 1200 kB\n",
        "/sys/class/thermal/thermal_zone0/temp": "45750\n",
        "/proc/self/status": "VmRSS: 444 kB\n",
    }
    monkeypatch.setattr(slicer.dashboard, "read", lambda path: fixture.get(path, ""))
    host = server.host = slicer.dashboard.Host()
    host.observe()
    first = session.call("machine.proc_stats", {})
    assert first["system_uptime"] == 453.8
    assert first["moonraker_stats"][0]["memory"] == 444
    assert session.stats_update() is None
    fixture["/proc/stat"] = "cpu 20 0 25 155\n"
    host.last -= 1
    host.observe()
    event = session.stats_update()
    assert event["method"] == "notify_proc_stat_update"
    sample = event["params"][0]
    assert sample["system_cpu_usage"] == {"cpu": 25.0}
    assert sample["system_memory"]["used"] == 800 and sample["cpu_temp"] == 45.75
    assert sample["mqtt_state"] == {"mqtt_status": "offline"}
    assert sample["timelapse"] == {"enabled": False}
    assert sample["config_items"]["printing.polar_cooler"] == "1"
    assert "nozzle.diameter" not in sample["config_items"]
    assert session.stats_update() is None


@pytest.mark.parametrize("home", [False, True])
def test_stock_dashboard_shutdown_never_queues_behind_file_or_job(client, monkeypatch, home):
    from websockets.sync.client import connect

    request, calls, status, server = client
    server.manual_controls = home
    status["toolhead"] = {"print_time": 1}
    entered, release = threading.Event(), threading.Event()
    method = "printer.emergency_stop"
    url = "/printer/emergency_stop"
    stopped = []
    original = printctl.request

    def query(work, endpoint, **params):
        if endpoint == "plus4/manual":
            busy()
            return {"accepted": True}
        if endpoint == "plus4/emergency_stop":
            stopped.append(params)
            return {"shutdown": True}
        return original(work, endpoint, **params)

    def busy(*a, **kw):
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(printctl, "request", query)
    monkeypatch.setattr(server, "start", busy)
    assert request(url, {}, key="bad")[0] == 401
    server.control = False
    assert request(url, {})[0] == 403
    server.control = True
    assert request(url, {"script": "G28"})[0] == 400
    assert not stopped
    with connect(
        "ws://127.0.0.1:" + str(server.server_port) + "/websocket",
        additional_headers={"X-Api-Key": KEY},
        proxy=None,
    ) as ws:
        operation = (
            rpc("printer.gcode.script", {"script": "G28"}, 1)
            if home
            else rpc("printer.print.start", {"filename": "demo.gcode"}, 1)
        )
        ws.send(json.dumps(operation))
        try:
            assert entered.wait(2)
            ws.send(json.dumps(rpc(method, {}, 2)))
            assert json.loads(ws.recv(timeout=2)) == {"id": 2, "jsonrpc": "2.0", "result": "ok"}
            assert stopped == [{"instance": "session", "timeout": 3}]
        finally:
            release.set()
        assert json.loads(ws.recv(timeout=2))["id"] == 1
    assert not calls


def test_optional_dashboard_auth_origin_and_assets(client, tmp_path):
    source = tmp_path / "ui.zip"
    with zipfile.ZipFile(source, "w") as z:
        z.writestr("index.html", b"<html>Fixture</html>")
        z.writestr("config.json", b"{}")
        z.writestr("assets/a.js", b"/* fixture */")
        z.writestr("printer.cfg", b"private")
        z.writestr("sw.js", b"unavailable")
    with slicer.Server(tmp_path, KEY, port=0, control=True, dashboard_zip=source) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            local = "http://127.0.0.1:" + str(server.server_port)
            auth = (
                "Basic "
                + base64.b64encode(("plus4:" + server.dashboard.password).encode()).decode()
            )

            def visit(path, verb="GET", **headers):
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    conn.request(verb, path, headers=headers)
                    response = conn.getresponse()
                    return response.status, response.getheader("WWW-Authenticate"), response.read()
                finally:
                    conn.close()

            assert visit("/")[0:2] == (401, 'Basic realm="Plus4"')
            assert visit("/", Authorization="Basic bad")[0] == 401
            assert visit("/", Authorization=auth)[2] == b"<html>Fixture</html>"
            assert visit("/assets/a.js", Authorization=auth)[2] == b"/* fixture */"
            assert visit("/sw.js", Authorization=auth)[0] == 404
            assert visit("/printer.cfg", Authorization=auth)[0] == 404
            assert visit("/server/info", Authorization=auth, Host="example.org")[0] == 403
            assert visit("/server/info", Authorization=auth, Origin="https://example.org")[0] == 403
            assert visit("/server/info", Authorization=auth)[0] == 200
            assert visit("/printer/print/pause", "POST", Authorization=auth)[0] == 403
            assert visit("/printer/print/pause", "POST", Authorization=auth, Origin=local)[0] == 200
            assert client[1] == [("pause", None)]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("missing", ["dashboard_zip", "control", "library"])
def test_dashboard_restarts_require_local_dashboard_and_library(client, tmp_path, missing):
    options = {"control": True, "dashboard_zip": tmp_path / "ui.zip", "library": tmp_path / "jobs"}
    del options[missing]
    with pytest.raises(ValueError, match="Dashboard restarts"):
        slicer.Server(tmp_path, KEY, port=0, dashboard_restarts=True, **options)


@pytest.mark.parametrize(
    ("method", "params", "reason"),
    [
        ("machine.services.restart", {"service": "klipper"}, "restart"),
        ("server.restart", {}, None),
        ("printer.restart", {}, "restart"),
        ("printer.firmware_restart", {}, "firmware_restart"),
    ],
)
@pytest.mark.skipif(os.name != "posix", reason="Owner-only persistent library")
def test_dashboard_restarts_live_permissions(client, tmp_path, monkeypatch, method, params, reason):
    from websockets.sync.client import connect

    _, calls, state, _ = client
    source = tmp_path / "ui.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("index.html", b"dashboard")
        archive.writestr("config.json", b"{}")
    root = tmp_path / "jobs"
    root.mkdir(mode=0o700)
    original = printctl.request
    idle = False

    def endpoint(work, name, **args):
        if name == "plus4/ownership":
            return {"idle": idle, "sealed": False, "profile": "0" * 64}
        if name == "plus4/restart":
            calls.append(args["reason"])
            return {"accepted": args["reason"]}
        return original(work, name, **args)

    monkeypatch.setattr(printctl, "request", endpoint)
    with slicer.Server(
        tmp_path,
        KEY,
        port=0,
        control=True,
        library=root,
        dashboard_zip=source,
        dashboard_restarts=True,
        host_power=True,
        user_services=["webcam"],
    ) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        address = f"127.0.0.1:{server.server_port}"
        auth = "Basic " + base64.b64encode(("plus4:" + server.dashboard.password).encode()).decode()
        try:
            # Even a self-identified QIDI session cannot grant itself a restart.
            with pytest.raises(slicer.Failure) as error:
                fluidd_session(server).call(method, params)
            assert error.value.status == 403
            with connect(
                "ws://" + address + "/websocket",
                origin="http://" + address,
                additional_headers={"Authorization": auth},
                proxy=None,
                open_timeout=3,
                close_timeout=2,
            ) as ws:

                def call(action, args=None):
                    ws.send(json.dumps(rpc(action, args)))
                    return json.loads(ws.recv(timeout=3))

                # No live user units are accessed in this test.
                monkeypatch.setattr(
                    slicer, "systemctl", lambda *a: "ActiveState=active\nSubState=running"
                )
                server.dashboard_restarts = False
                server.client_restarts = True
                assert call(method, params)["error"]["code"] == 403
                assert call("machine.system_info")["result"]["system_info"][
                    "available_services"
                ] == ["webcam"]
                server.client_restarts = False
                server.dashboard_restarts = True
                info = call("machine.system_info")["result"]["system_info"]
                assert set(info["available_services"]) == {"klipper", "moonraker", "webcam"}
                assert info["service_state"]["klipper"] == {
                    "active_state": "active",
                    "sub_state": "running",
                }
                for blocked, payload in (
                    ("machine.services.restart", {"service": "webcam"}),
                    ("machine.services.stop", {"service": "klipper"}),
                    ("machine.services.start", {"service": "moonraker"}),
                    ("machine.shutdown", {}),
                    ("machine.reboot", {}),
                    ("machine.update.full", {}),
                ):
                    assert call(blocked, payload)["error"]["code"] == 403
                assert call(method, params)["error"]["code"] == 409
                state["print_stats"].update(state="standby", filename="")
                assert call(method, params)["error"]["code"] == 409
                idle = True
                assert not calls
                assert call(method, params)["result"] == "ok"
                assert server.restarting == ("session", "0" * 64, reason)
                assert calls == ([reason] if reason else [])
                assert call(method, params)["error"]["code"] == 409
        finally:
            server.shutdown()
            thread.join()


def test_fluidd_receives_a_second_tick_to_flush_an_isolated_change(client, monkeypatch):
    _, _, state, server = client
    stream = slicer.bridge_rpc.Session(server, live=True)
    stream.call(
        "server.connection.identify",
        {
            "client_name": "QIDI Tech",
            "version": "1.30.4",
            "type": "web",
            "url": "https://example.invalid",
        },
    )
    clock = [21.0]

    def query(*a, **kw):
        return {"eventtime": clock[0], "status": state}

    monkeypatch.setattr(printctl, "request", query)
    stream.call("printer.objects.subscribe", {"objects": {"print_stats": ["state"]}})
    state["print_stats"]["state"] = "paused"
    assert stream.update()["params"][0] == {"print_stats": {"state": "paused"}}
    clock[0] += 0.5
    assert stream.update() is None
    clock[0] += 0.5
    assert stream.update()["params"] == [{}, 22.0]
    stream.call("printer.objects.subscribe", {"objects": {}})
    clock[0] += 2
    assert stream.update() is None


@pytest.mark.parametrize("action", ["breakmacro", "breakheater"])
def test_dashboard_break_requests_are_instance_bound_control_only(client, monkeypatch, action):
    request, calls, _, server = client
    path = "/printer/" + action
    seen = []
    native = printctl.request

    def dispatch(work, endpoint, **params):
        if endpoint == "plus4/interrupt":
            seen.append(params)
            return {"accepted": True}
        return native(work, endpoint, **params)

    monkeypatch.setattr(printctl, "request", dispatch)
    assert request(path, {}, key="invalid")[0] == 401
    server.control = False
    assert request(path, {})[0] == 403
    server.control = True
    assert request(path, {"script": "M109"})[0] == 400
    assert not seen
    assert request(path, {}) == (200, {"result": "ok"})
    assert request("/server/jsonrpc", rpc("printer." + action, {}, 2))[1]["result"] == "ok"
    assert seen == [{"instance": "session", "action": action, "sample": 42, "timeout": 3}] * 2
    assert not calls


def test_dashboard_preserves_distinct_utf8_filenames(client):
    from urllib.parse import quote

    request, calls, _, _ = client
    for name, data in (("cafÃ©.gcode", JOB), ("cafÃ© çº¢.gcode", JOB + b";end\n")):
        body = dashboard_form(data).replace(b"Demo.gcode", name.encode())
        status, reply = request("/server/files/upload", body)
        assert status == 201 and reply["item"]["path"] == name
        assert request("/server/files/gcodes/" + quote(name)) == (200, data)
    assert not calls


@pytest.mark.parametrize(
    "name",
    [
        b"\xff.gcode",
        b'demo.gcode"; filename="another.gcode',
        b'demo.gcode"\r\nContent-Disposition: form-data; name="file',
    ],
)
def test_dashboard_rejects_ambiguous_filename(client, name):
    request, calls, _, _ = client
    body = dashboard_form().replace(b"Demo.gcode", name)
    assert request("/server/files/upload", body)[0] == 400
    assert not request("/server/files/list")[1]["result"] and not calls


def test_clear_file_only_after_finished_and_preserves_history(client, monkeypatch):
    request, calls, status, server = client
    native = printctl.request
    seen = []

    def query(work, method, **params):
        if method == "plus4/clear_finished":
            seen.append(params)
            status["print_stats"] = {"state": "standby", "filename": ""}
            return {"cleared": True}
        return native(work, method, **params)

    monkeypatch.setattr(printctl, "request", query)
    url = "/printer/gcode/script"
    command = {"script": "SDCARD_RESET_FILE"}
    assert request(url, command)[0] == 409
    status["print_stats"].update(
        state="cancelled", total_duration=9, print_duration=8, filament_used=12
    )
    server.control = False
    assert request(url, command)[0] == 403
    server.control = True
    assert request(url, {"script": "SDCARD_RESET_FILE\nM24"})[0] == 400
    assert not seen
    assert request("/server/jsonrpc", rpc("printer.gcode.script", command, 3))[1]["result"] == "ok"
    assert seen == [
        {"sample": 42, "instance": "session", "filename": "private.gcode", "timeout": 3}
    ]
    assert request("/server/history/list")[1]["result"]["jobs"][0]["status"] == "cancelled"
    assert request(url, command)[0] == 409
    assert not calls


def test_live_history_notifies_added_finished_and_interrupted_once(client):
    from websockets.sync.client import connect

    request, _, status, server = client

    def observe(source, state):
        status["print_stats"] = {
            "filename": source,
            "state": state,
            "total_duration": 7,
            "print_duration": 6,
            "filament_used": 4,
        }
        return request("/server/history/list")[1]["result"]["jobs"]

    with connect(
        "ws://127.0.0.1:" + str(server.server_port) + "/websocket",
        additional_headers={"X-Api-Key": KEY},
        proxy=None,
    ) as ws:

        def expect(action, job):
            message = json.loads(ws.recv(timeout=3))
            assert message["method"] == "notify_history_changed"
            assert message["params"] == [{"action": action, "job": job}]

        ws.send(json.dumps(rpc("server.history.list", {}, 42)))
        assert json.loads(ws.recv(timeout=3))["result"]["count"] == 0
        [job] = observe("first.gcode", "printing")
        expect("added", job)
        observe("first.gcode", "paused")
        [done] = observe("first.gcode", "cancelled")
        expect("finished", done)
        observe("first.gcode", "cancelled")
        added = observe("second.gcode", "printing")[0]
        expect("added", added)
        new, interrupted, _ = observe("last.gcode", "printing")
        assert interrupted["status"] == "interrupted"
        expect("finished", interrupted)
        expect("added", new)
        expect("finished", observe("", "standby")[0])


def test_dashboard_manual_requires_explicit_opt_in_and_binds_sample(client, monkeypatch):
    request, calls, status, server = client
    status["toolhead"] = {"print_time": 7.25}
    status["print_stats"].update(state="standby", filename="")
    path = "/printer/gcode/script"
    script = "G91\nG1 X1 F7800\nG90"
    assert request(path, {"script": script})[0] == 400
    with pytest.raises(ValueError, match="control"):
        slicer.Server(server.work, KEY, port=0, manual_controls=True)
    server.manual_controls = True
    original = printctl.request
    seen = []

    def query(work, method, **params):
        if method == "plus4/manual":
            seen.append(params)
            return {"accepted": True}
        return original(work, method, **params)

    monkeypatch.setattr(printctl, "request", query)
    server.control = False
    assert request(path, {"script": script})[0] == 403
    server.control = True
    assert request(path, {"script": script + "\nM104 S200"})[0] == 400
    assert request(path, {"script": script}, key="bad")[0] == 401
    assert not seen
    assert (
        request("/server/jsonrpc", rpc("printer.gcode.script", {"script": script}, 2))[1]["result"]
        == "ok"
    )
    assert seen == [
        {
            "command": script,
            "instance": "session",
            "state": "standby",
            "filename": "",
            "sample": 42,
            "print_time": 7.25,
            "timeout": 5,
        }
    ]
    assert not calls


AGENT = {
    "client_name": "fixture",
    "version": "1",
    "type": "agent",
    "url": "https://example.invalid",
}
BROADCAST = "printer.connection.send_event_to_all"


def test_extension_request_is_private_and_correlated(client):
    from concurrent.futures import ThreadPoolExecutor

    connect = pytest.importorskip("websockets.sync.client").connect
    request, calls, _, server = client
    address = f"ws://127.0.0.1:{server.server_port}/websocket"
    path = "/server/extensions/request"
    args = {"agent": "fixture", "method": "status", "arguments": [{"sample": 1}]}
    assert request(path, args)[0] == 403
    server.agent_requests = {("fixture", "status")}
    assert request(path, args)[0] == 404
    assert request(path, dict(args, method="other"))[0] == 403
    assert request(path, dict(args, arguments=True))[0] == 400

    def receive(ws):
        return json.loads(ws.recv(timeout=3))

    with (
        ThreadPoolExecutor(1) as pool,
        connect(address, proxy=None, additional_headers={"X-Api-Key": KEY}) as app,
    ):
        with connect(address, proxy=None, additional_headers={"X-Api-Key": KEY}) as agent:
            agent.send(json.dumps(rpc("server.connection.identify", AGENT)))
            assert "result" in receive(agent)
            assert receive(app) == receive(agent)
            app.send(json.dumps(rpc("server.extensions.request", args, 13)))
            message = receive(agent)
            number = message.pop("id")
            assert message == {"jsonrpc": "2.0", "method": "status", "params": args["arguments"]}
            assert number != 13
            app.send(json.dumps({"jsonrpc": "2.0", "id": number, "result": "forged"}))
            app.send(json.dumps(rpc("server.extensions.list", number=14)))
            assert receive(app)["id"] == 14
            agent.send(json.dumps({"jsonrpc": "2.0", "id": number, "result": {"ready": True}}))
            assert receive(app) == {"jsonrpc": "2.0", "id": 13, "result": {"ready": True}}
            future = pool.submit(request, path, dict(args, arguments={"a": False}))
            second = receive(agent)
            assert second["params"] == {"a": False} and second["id"] != number
            agent.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": second["id"],
                        "error": {"code": -1, "message": "private"},
                    }
                )
            )
            response = future.result()
            assert response[0] == 502 and "private" not in str(response)
            future = pool.submit(request, path, args)
            assert receive(agent)["method"] == "status"
        assert future.result()[0] == 503
    assert not calls


def test_extension_request_timeout_removes_undelivered_call(client, monkeypatch):
    request, _, _, server = client
    server.agent_requests = {("fixture", "status")}
    agent = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(agent)
    agent.call("server.connection.identify", AGENT)
    server.events.pending(agent)
    monkeypatch.setattr(slicer.bridge_rpc, "AGENT_TIMEOUT", 0.01)
    assert request("/server/extensions/request", {"agent": "fixture", "method": "status"})[0] == 504
    assert not server.events.pending(agent)
    server.events.disconnect(agent)


def test_extension_broadcasts_and_lifecycle_over_websockets(client):
    connect = pytest.importorskip("websockets.sync.client").connect
    request, calls, _, server = client
    address = f"ws://127.0.0.1:{server.server_port}/websocket"

    def receive(ws):
        return json.loads(ws.recv(timeout=3))

    def call(ws, method, args=None):
        ws.send(json.dumps(rpc(method, args)))
        return receive(ws)

    def notice(ws, **detail):
        assert receive(ws) == {"jsonrpc": "2.0", "method": "notify_agent_event", "params": [detail]}

    public = dict(AGENT)
    public["name"] = public.pop("client_name")
    with connect(address, proxy=None, additional_headers={"X-Api-Key": KEY}) as observer:
        assert call(observer, "server.extensions.list")["result"] == {"agents": []}
        with connect(address, proxy=None) as agent:
            info = dict(AGENT, type="Agent", api_key=KEY, access_token="never copy")
            assert call(agent, "server.connection.identify", info)["result"]["connection_id"]
            notice(observer, agent="fixture", event="connected", data=public)
            notice(agent, agent="fixture", event="connected", data=public)
            assert request("/server/extensions/list") == (200, {"result": {"agents": [public]}})
            event = {"event": "ready", "data": {"state": False}}
            assert call(agent, "connection.send_event", event)["result"] == "ok"
            notice(observer, agent="fixture", **event)
            notice(agent, agent="fixture", **event)
            assert call(agent, BROADCAST, event)["result"] == "ok"
            notice(observer, **event)
            notice(agent, **event)
            assert call(agent, BROADCAST, {"event": "reset", "data": None})["result"] == "ok"
            notice(observer, event="reset")
        notice(observer, agent="fixture", event="disconnected")
        assert call(observer, "server.extensions.list")["result"] == {"agents": []}
    assert not calls


def test_extension_events_require_a_unique_authenticated_live_agent(client):
    request, calls, _, server = client
    events = server.events
    agent, duplicate, guest = [
        slicer.bridge_rpc.Session(server, live=True, authorized=False) for _ in range(3)
    ]
    for session in (agent, duplicate, guest):
        events.connect(session)

    def call(ws, method, args):
        return ws.respond(rpc(method, args))

    identify = "server.connection.identify"
    event = {"event": "test"}
    assert call(agent, identify, AGENT)["error"]["code"] == 401
    assert call(agent, BROADCAST, event)["error"]["code"] == 401
    info = dict(AGENT, api_key=KEY)
    assert "result" in call(agent, identify, info)
    assert call(agent, identify, dict(info, client_name="other"))["error"]
    assert call(duplicate, identify, info)["error"]
    assert call(duplicate, BROADCAST, event)["error"]
    assert call(guest, identify, dict(info, type="web"))["result"]
    assert not events.pending(guest)
    for method in (BROADCAST, "connection.send_event"):
        assert call(guest, method, event)["error"]["code"] == 403
        assert request("/server/jsonrpc", rpc(method, event))[1]["error"]["code"] == -32601
        for bad in (
            {"event": "connected"},
            {"event": "disconnected"},
            {"event": False},
            {"event": "ready", "agent": "spoof"},
            dict(event, data=1e999),
            dict(event, data="x" * 17000),
        ):
            assert call(agent, method, bad)["error"]["code"] == -32602
    assert not events.pending(guest)
    events.disconnect(agent)
    assert "result" in call(duplicate, identify, info)
    assert call(agent, BROADCAST, event)["error"]
    events.disconnect(duplicate)
    server.control = False
    readonly = slicer.bridge_rpc.Session(server, live=True)
    events.connect(readonly)
    assert call(readonly, identify, info)["error"]["code"] == 403
    assert not calls


def test_qidiclient_library_across_plates_and_deletion(client):
    request, calls, _, _ = client
    path = "/api/qidiclient/files/"
    assert request(path + "list", key="bad")[0] == 401
    assert request(path + "list")[1] == {"result": []}
    assert request(path + "stats?root=config")[0] == 400
    header = (
        b"; total filament weight [g] = 14.75\n"
        b"; estimated printing time (normal mode) = 1h 4m 13s\n"
        b"; used_extruders = 0,1\n; filament_colour = #FFFFFF;#000000\n"
        b"; filament_type = PLA;PETG\n; nozzle_diameter = 0.4\n"
        b"; curr_bed_type = Textured PEI Plate\n"
    )
    assert request("/server/files/upload", upload(header + JOB, path="parts"))[0] == 201
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as contents:
        contents.writestr("Metadata/plate_1.gcode", header + JOB)
        contents.writestr(
            "Metadata/plate_2.gcode", b";TIME:12\n; total filament weight [g] = inf\n" + JOB
        )
    assert (
        request("/server/files/upload", upload(archive.getvalue(), "test.gcode.3mf", plateindex=2))[
            0
        ]
        == 201
    )

    def query(suffix):
        return request("/server/jsonrpc", rpc("api.qidiclient.files." + suffix))[1]["result"]

    plain, plate = query("list")
    assert request(path + "list")[1]["result"] == [plain, plate]
    assert plain == {
        "filename": "Cube 1.gcode",
        "filepath": "/gcodes/parts/Cube 1.gcode",
        "extension": ".gcode",
        "plate_count": "1",
        "show_print_time": "1h 4m",
        "show_filament_weight": "14g",
        "thumbnails": [],
        "print_objects": [],
        "plates": [
            {
                "plate_index": "1",
                "print_time": "1h4m",
                "print_time_seconds": 3853,
                "filament_weight": "14g",
                "used_extruders": "0,1",
                "filament_colour": "#FFFFFF;#000000",
                "filament_type": "PLA;PETG",
                "bed_type": "Textured PEI Plate",
                "nozzle_diameter": "0.4",
            }
        ],
    }
    assert plate["plates"][0] == plain["plates"][0]
    assert plate["plates"][1]["plate_index"] == "2"
    assert plate["plates"][1]["filament_weight"] == ""
    assert query("stats") == {
        "root_path": "/gcodes",
        "total_files": 2,
        "total_plates": 3,
        "total_print_time_seconds": 7718,
        "total_filament_weight_grams": 28,
        "file_types": {".gcode": 1, ".3mf": 1},
    }
    assert request("/server/files/gcodes/test.gcode.3mf", method="DELETE")[0] == 200
    assert request(path + "stats")[1]["result"]["file_types"] == {".gcode": 1}
    assert not calls


def test_moonraker_service_deltas_are_distinct_from_klipper_updates(client):

    _, _, _, server = client
    stream = slicer.bridge_rpc.Session(server, live=True)
    server.broker = SimpleNamespace(online=False)
    server.recorder = SimpleNamespace(settings={"enabled": True})
    try:
        assert stream.service_update() is None
        stream.call("server.mqtt.mqtt_status", {})
        stream.call("machine.timelapse.get_settings", {})
        assert stream.service_update() is None
        server.broker.online = True
        server.recorder.settings = {"enabled": False}
        event = stream.service_update()
        assert event["method"] == "notify_moonraker_status_update"
        changes, stamp = event["params"]
        assert changes == {"mqtt": {"status": "online"}, "timelapse": {"enabled": False}}
        assert stamp > 0
        assert stream.service_update() is None
        server.broker.online = False
        assert stream.service_update()["params"][0] == {"mqtt": {"status": "offline"}}
        assert stream.update() is None
    finally:
        server.broker = server.recorder = None


CATALOG = """# private comment
[fila1]
filament =
type =
min_temp =
max_temp =
box_min_temp =
box_max_temp =

[fila2]
filament = Sample PLA
type = PLA
min_temp = 185
max_temp = 230
box_min_temp = 0
box_max_temp = 0

[colordict]
2 = #112233
[vendor_list]
0 = Example
"""


def test_local_filament_catalog_client_and_config_views(client, tmp_path):
    request, calls, status, server = client
    path = "/api/qidiclient/config/offical_filament_list"
    assert request(path)[0] == 404
    source = tmp_path / "local.cfg"
    source.write_text(CATALOG)
    with slicer.Server(tmp_path, KEY, port=0, filament_catalog=source) as configured:
        server.catalog = configured.catalog
    source.write_text("private")
    expected = {
        "filament": {"2": "Sample PLA"},
        "type": {"2": "PLA"},
        "min_temp": {"2": 185},
        "max_temp": {"2": 230},
        "box_min_temp": {"2": 0},
        "box_max_temp": {"2": 0},
        "colordict": {"2": "#112233"},
        "vendor_list": {"0": "Example"},
    }
    assert request(path) == (200, {"result": expected})
    assert (
        request("/server/jsonrpc", rpc("api.qidiclient.config.offical_filament_list"))[1]["result"]
        == expected
    )
    cfg = "/server/files/config/officiall_filas_list.cfg"
    assert request(cfg, key="bad")[0] == 401
    code, data = request(cfg)
    assert code == 200 and b"private" not in data and b"[fila2]" in data
    assert request(cfg, method="DELETE")[0] == 404
    files = request("/server/files/list?root=config")[1]["result"]
    assert len(files) == 1 and files[0]["size"] == len(data)
    assert files[0]["path"] == "officiall_filas_list.cfg"
    status["configfile"] = {"settings": {"printer": {"max_velocity": 200}}}
    listing = request("/server/files/directory?path=config")[1]["result"]
    assert {item["filename"] for item in listing["files"]} == {
        "plus4-view.cfg",
        "officiall_filas_list.cfg",
    }
    assert not calls


@pytest.mark.parametrize(
    "bad",
    [
        "[DEFAULT]\nsecret = private\n" + CATALOG,
        CATALOG + "\n[other]\nkey=123",
        CATALOG.replace("230", "not set"),
        CATALOG.replace("230", "120"),
        CATALOG.replace("#112233", "#nope"),
        CATALOG.replace("PLA\nmin_temp", "PLA\nsecret = x\nmin_temp"),
        CATALOG + "x" * 65537,
    ],
)
def test_malformed_material_catalog_refused(tmp_path, bad):
    source = tmp_path / "local.cfg"
    source.write_text(bad)
    with pytest.raises(ValueError):
        slicer.dashboard.Catalog(source)


def test_plate_preview_is_bound_to_selected_3mf_job(client):
    request, calls, _, _ = client
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as contents:
        for n in range(1, 4):
            contents.writestr(f"Metadata/plate_{n}.gcode", JOB)
        contents.writestr("Metadata/plate_1.png", b"bad")
        contents.writestr("Metadata/plate_2.png", png)
        contents.writestr("Metadata/plate_3.png", png + b"x" * 393216)
        contents.writestr("../plate_1.png", png)
    for plate in (1, 2, 3):
        assert (
            request(
                "/server/files/upload", upload(archive.getvalue(), "plate.3mf", plateindex=plate)
            )[0]
            == 201
        )
        previews = request("/server/files/thumbnails?filename=plate.3mf")[1]["result"]
        if plate == 2:
            [item] = previews
            assert item["width"] == item["height"] == 1
            assert request("/server/files/gcodes/" + item["thumbnail_path"]) == (200, png)
        else:
            assert not previews
        assert request("/server/files/gcodes/plate.3mf") == (200, JOB)
    assert not calls


@pytest.mark.parametrize("kind", ["thumbnail_JPG", "thumbnail"])
def test_jpeg_preview_survives_copy_with_correct_extension(client, kind):
    image = pytest.importorskip("PIL.Image")
    request, calls, _, _ = client
    target = io.BytesIO()
    image.new("RGB", (48, 24), "green").save(target, "JPEG")
    jpg = target.getvalue()
    encoded = base64.b64encode(jpg)

    def payload(width):
        return (
            f"; {kind} begin {width}x24 {len(encoded)}\n; ".encode()
            + encoded
            + f"\n; {kind} end\n".encode()
            + JOB
        )

    for width in (49, 48):
        assert request("/server/files/upload", upload(payload(width), "source.gcode"))[0] == 201
        previews = request("/server/files/thumbnails?filename=source.gcode")[1]["result"]
        assert len(previews) == int(width == 48)
    assert request(
        "/server/files/copy", {"source": "gcodes/source.gcode", "dest": "gcodes/copy.gcode"}
    )[0] in (200, 201)
    [item] = request("/server/files/thumbnails?filename=copy.gcode")[1]["result"]
    assert item["thumbnail_path"].endswith(".jpg")
    assert request("/server/files/gcodes/" + item["thumbnail_path"]) == (200, jpg)
    code, data = request("/server/files/gcodes/.thumbs/copy.gcode/plate_1.png")
    assert code == 200
    with image.open(io.BytesIO(data)) as decoded:
        assert decoded.format == "PNG" and decoded.size == (48, 24)
        assert decoded.getpixel((0, 0))[1] > 120
    from unofficial.handover import panel_images

    assert panel_images.convert(jpg)
    assert not calls


@pytest.mark.parametrize("code", [401, 403])
def test_rejected_post_discards_late_body_before_socket_close(client, monkeypatch, code):
    import socket

    _, calls, _, server = client
    path = "/printer/multi_color_controller/flow_stop" if code == 401 else "/server/jsonrpc"
    key = "bad" if code == 401 else KEY
    finished = threading.Event()
    unread = []
    finish = slicer.Handler.finish

    def inspect(handler):
        try:
            handler.connection.settimeout(0.3)
            unread.append(handler.rfile.read1(2))
        except OSError:
            unread.append(None)
        finally:
            finish(handler)
            finished.set()

    monkeypatch.setattr(slicer.Handler, "finish", inspect)
    with socket.create_connection(server.server_address, timeout=2) as sock:
        sock.sendall(
            (
                f"POST {path} HTTP/1.1\r\nHost: localhost\r\nX-Api-Key: {key}\r\nOrigin: null\r\n"
                "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n"
            ).encode()
        )
        # The response must not wait for a body. A second TCP packet can
        # still arrive while the peer is getting the rejection.
        data = sock.recv(1024)
        assert data.startswith(f"HTTP/1.1 {code}".encode())
        sock.sendall(b"{}")
        sock.shutdown(socket.SHUT_WR)
        while True:
            block = sock.recv(1024)
            if not block:
                break
            data += block
        assert json.loads(data.split(b"\r\n\r\n", 1)[1])["error"]["code"] == code
    assert finished.wait(1)
    assert unread == [b""]
    assert not calls


def test_octoprint_compatibility_probes_and_api_key(client):
    request, calls, status, _ = client
    version = request("/api/version")[1]
    assert version["server"] == request("/api/server")[1]["server"] == "1.5.0"
    assert "plus4-independent" in version["text"]
    assert request("/api/server")[1]["safemode"] is None
    assert request("/api/currentuser", key="wrong")[0] == 401
    assert request("/api/login", {"passive": True}, key="wrong")[0] == 401
    code, user = request("/api/login", {"passive": True})
    assert code == 200 and user == request("/api/currentuser")[1]
    assert user["name"] == "_api" and user["apikey"] is None and user["active"]
    assert not user["admin"] and KEY not in json.dumps(user)
    assert request("/api/login", {"user": "foo", "pass": "x"})[0] == 400
    assert not request("/api/settings")[1]["webcam"]["webcamEnabled"]
    status["heater_bed"] = {"temperature": 50.127, "target": 55}
    status["extruder"] = {"temperature": 199.96, "target": 200}
    status["heater_generic chamber"] = {"temperature": 25, "target": 0}
    profile = request("/api/printerprofiles")[1]["profiles"]["_default"]
    assert profile["heatedBed"] and profile["heatedChamber"] and profile["current"]
    printer = request("/api/printer")[1]
    assert printer["temperature"] == {
        "tool0": {"actual": 199.96, "target": 200, "offset": 0},
        "bed": {"actual": 50.13, "target": 55, "offset": 0},
    }
    assert printer["state"]["flags"]["printing"] and not printer["state"]["flags"]["ready"]
    status["webhooks"]["state"] = "shutdown"
    assert request("/api/server")[1]["safemode"] == "settings"
    assert request("/api/printer")[1]["state"]["flags"]["closedOrError"]
    assert not calls


@pytest.mark.parametrize(
    "state,label",
    [
        ("standby", "Operational"),
        ("printing", "Printing"),
        ("paused", "Paused"),
        ("error", "Error"),
        ("complete", "Operational"),
    ],
)
def test_octoprint_job_and_status(client, state, label):
    request, _, status, _ = client
    status["print_stats"].update(state=state, print_duration=40)
    job = request("/api/job")[1]
    assert job["state"] == label == request("/api/printer")[1]["state"]["text"]
    assert job["progress"]["completion"] == (35 if state in ("printing", "paused") else None)
    assert "/private" not in json.dumps(job)


def test_octoprint_panel_plate_selection(client):
    request, calls, _, _ = client
    archive, second, _ = multi_archive()
    code, result = request("/api/files/local", upload(archive, "pair.3mf", plateindex=10))
    assert code == 201
    url = result["files"]["local"]["refs"]["resource"]
    select = {"command": "select", "plateindex": 2}
    assert request(url, select)[0] == 200 and not calls
    for printing in (False, True):
        assert request(url, dict(select, print=printing, plateindex=3))[0] == 409
        assert request(url, dict(select, print=printing, plateindex=True))[0] == 400
    assert request(url, dict(select, print=True))[0] == 200
    assert calls == [("start", second)]


def test_octoprint_upload_select_and_controls(client):
    request, calls, status, server = client
    status["print_stats"] = {"state": "standby", "filename": ""}
    code, result = request("/api/files/local", upload(path="shelf", select="true", print="false"))
    assert code == 201 and result["done"] and not calls
    assert not result["print_started"] and result["item"]["path"] == "shelf/Cube 1.gcode"
    entry = result["files"]["local"]
    assert entry["name"] == "Cube 1.gcode" and entry["path"] == "shelf/Cube 1.gcode"
    assert request(entry["refs"]["download"]) == (200, JOB)
    url = entry["refs"]["resource"]
    assert url == "/api/files/moonraker/gcodes/shelf/Cube%201.gcode"
    assert request(url, {"command": "select"})[0] in (200, 204)
    assert not calls
    assert request(
        url, {"command": "select", "print": True, "uid": "native", "need_extract": False}
    )[0] in (200, 204)
    assert calls == [("start", JOB)]
    assert request("/api/printer/command", {"commands": ["PAUSE"]}) == (200, {})
    assert calls[-1] == ("pause", None)
    assert request("/api/files/local", upload(name="other.gcode", print="true"))[0] == 201
    assert calls[-1] == ("start", JOB)
    server.control = False
    assert request(url, {"command": "select", "print": True})[0] == 403
    assert request("/api/files/local", upload())[0] == 403
    assert request("/api/printer/command", {"commands": ["PAUSE"]})[0] == 403
    assert len(calls) == 3


def test_octoprint_rejects_ambiguous_requests_before_dispatch(client):
    request, calls, _, _ = client
    assert request("/api/files/local", upload(select="maybe"))[0] == 400
    assert request("/server/files/upload", upload(select="true"))[0] == 400
    assert request("/api/files/local", upload())[0] == 201
    url = "/api/files/moonraker/gcodes/Cube%201.gcode"
    for payload in (
        {"command": "cancel"},
        {"command": "select", "uid": "other", "print": True},
        {"command": "select", "print": 1},
        {"command": "select", "fileurl": "remote", "print": True},
    ):
        assert request(url, payload)[0] == 400
    for path in ("config/x", "gcodes/..%2Fx", "gcodes/missing.gcode"):
        assert request("/api/files/moonraker/" + path, {"command": "select", "print": True})[0] in (
            400,
            404,
        )
    for commands in (["PAUSE", "M112"], ["G28"], ["M112"], "PAUSE", [], ["PAUSE\nG28"]):
        assert request("/api/printer/command", {"commands": commands})[0] == 400
    assert not calls


def test_client_endpoint_listing_only_advertises_public_bridge_capabilities(client):
    request, calls, _, server = client
    path = "/printer/list_endpoints"
    assert request(path, key="wrong")[0] == 401
    assert request(path + "?debug=true")[0] == 400
    view = request(path)[1]["result"]
    assert request("/server/jsonrpc", rpc("printer.list_endpoints"))[1]["result"] == view
    assert {"objects/subscribe", "gcode/script", "info", "emergency_stop"} <= set(view["endpoints"])
    assert not any("plus4/" in name or "restart" in name for name in view["endpoints"])
    server.control = False
    assert "emergency_stop" not in request(path)[1]["result"]["endpoints"]
    assert not calls


PRESETS = {
    "Example Sample PLA": {
        "filament_vendor": "Example",
        "filament_id": "PLA01",
        "type": "PLA",
        "nozzle_temperature": [180, 220],
        "box_temperature_range_low": ["0"],
        "box_temperature_range_high": ["45"],
        "filament_dev_ams_drying_time": ["6"] * 4,
    }
}
LABEL = 'UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR=123abc VENDOR=Example FILAMENT="Sample PLA"'
BOX_QUERY = "/printer/objects/query?box_extras&multi_color_controller&box_stepper%20slot1"


@pytest.fixture
def material_client(client, tmp_path):
    _, _, status, server = client
    source = tmp_path / "presets.json"
    source.write_text(json.dumps(PRESETS))
    with slicer.Server(tmp_path, KEY, port=0, filament_presets=source) as configured:
        server.box_view = configured.box_view
    status.update(
        {
            "print_stats": {"state": "standby", "filename": ""},
            "virtual_sdcard": {"is_active": False, "file_path": None},
            "idle_timeout": {"state": "Ready"},
            "pause_resume": {"is_paused": False},
            "plus4_box box1": {
                "online": True,
                "present": [False, True, True, False],
                "lane_changes": [0, 1, 3, 0],
                "path_occupied": False,
                "motion_edges": 9,
            },
            "plus4_box_guard": {"state": "disarmed", "slot": None, "latched": False},
            "filament_switch_sensor filament": {"enabled": True, "filament_detected": False},
        }
    )
    status["plus4_handover"].update(slot="slot1", preparation={"phase": "idle"})
    return client


@pytest.fixture
def fluidd_box(material_client, tmp_path):
    request, _, state, server = material_client
    source = tmp_path / "client.cfg"
    source.write_text(
        CATALOG.replace("0 = Example", "1 = Example")
        .replace("2 = #112233", "2 = #112233\n3 = #ABCDEF")
        .replace(
            "[fila2]",
            """[fila3]
filament = Matte PLA
type = PLA
min_temp = 185
max_temp = 230
box_min_temp = 0
box_max_temp = 0

[fila2]""",
        )
    )
    server.catalog = server.box_view.catalog = slicer.dashboard.Catalog(source)
    server.job_mapping = True
    state["plus4_handover"].update(
        lanes=[1, 2],
        colour={"automatic": True},
        reader_labels={
            "1": {"counter": 1, "material": 2, "color": 2},
            "2": {"counter": 3, "material": 2, "color": 3},
        },
    )
    state["plus4_box box1"]["path_changes"] = 0
    job = (
        b"; filament_type = PLA;PLA\n; filament_colour = #ABCDEF;#112233\n; used_extruders = 9\n"
        + JOB.replace(b"M83", b"T1\nT0")
    )
    assert request("/server/files/upload", upload(job, "colour.gcode", path="parts"))[0] == 201
    client = fluidd_session(server)
    [file] = client.call(
        "server.files.get_directory", {"root": "gcodes", "path": "gcodes/parts", "extended": True}
    )["files"]
    assert file["used_extruders"] == [0, 1] and file["preset_colours"] == ["#ABCDEF", "#112233"]
    assert server.library.metadata("parts/colour.gcode")["used_extruders"] == "9"
    assert "save_variables" in client.call("printer.objects.list", {})["objects"]
    status = client.call(
        "printer.objects.subscribe",
        {"objects": {"save_variables": ["variables"], "box_stepper slot1": None}},
    )["status"]
    public = status["save_variables"]["variables"]
    assert public["box_count"] == public["enable_box"] == 1
    assert public["filament_slot1"] == 2 and public["color_slot2"] == 3
    assert status["box_stepper slot1"] == {"runout_button": 0}
    return client, job


FLUIDD_PICK = (
    "SAVE_VARIABLE VARIABLE=value_t0 VALUE=\"'slot2'\"\n"
    "SAVE_VARIABLE VARIABLE=value_t1 VALUE=\"'slot1'\""
)


def test_fluidd_slot_picker_only_for_identified_stock_dashboard(fluidd_box, material_client):
    stream, _ = fluidd_box
    _, calls, _, server = material_client
    name = {"filename": "parts/colour.gcode"}
    other = fluidd_session(server, "Fluidd")
    assert "save_variables" not in other.call("printer.objects.list", {})["objects"]
    assert other.call("server.files.metadata", name)["used_extruders"] == "9"
    assert stream.call("server.files.metadata", name)["used_extruders"] == [0, 1]
    with pytest.raises(slicer.Failure):
        other.call("printer.gcode.script", {"script": FLUIDD_PICK})
    assert not calls


def test_fluidd_slot_picker_rechecks_before_dispatch(fluidd_box, material_client, monkeypatch):
    stream, _ = fluidd_box
    _, calls, state, _ = material_client
    operate = printctl.operate

    def changed(*args, **kwargs):
        state["plus4_box box1"]["path_changes"] += 2
        operate(*args, **kwargs)

    monkeypatch.setattr(printctl, "operate", changed)
    stream.call("printer.gcode.script", {"script": FLUIDD_PICK})
    with pytest.raises(slicer.Failure, match="Check Box"):
        stream.call("printer.print.start", {"filename": "parts/colour.gcode"})
    assert not calls


def test_fluidd_slot_picker_one_start_per_connection(fluidd_box, material_client):
    stream, job = fluidd_box
    request, calls, _, server = material_client
    start = {"filename": "parts/colour.gcode"}
    assert "save_variables" not in request("/printer/objects/list")[1]["result"]["objects"]
    assert stream.call("printer.gcode.script", {"script": FLUIDD_PICK}) == "ok"
    with pytest.raises(slicer.Failure):
        fluidd_session(server).call("printer.print.start", start)
    assert not calls
    assert stream.call("printer.print.start", start) == "ok"
    with pytest.raises(slicer.Failure):
        stream.call("printer.print.start", start)
    assert calls == [("start-auto", job.replace(b"T1\nT0", b"T0\nT1"))]
    assert server.history.selection("tmp0.gcode")["consumable"] == [2, 1]


@pytest.mark.parametrize(
    "change",
    [
        "stale",
        "expired",
        "extra",
        "duplicate",
        "invalid",
        "unavailable",
        "missing",
        "changed",
        "replaced",
        "new_sensor",
        "wrong_file",
        "disabled",
    ],
)
def test_fluidd_slot_picker_fail_closed(fluidd_box, material_client, change, monkeypatch):
    stream, job = fluidd_box
    request, calls, state, server = material_client
    box = state["plus4_box box1"]
    script = FLUIDD_PICK
    name = "parts/colour.gcode"
    if change == "extra":
        script += "\nG28"
    elif change == "invalid":
        script = script.replace("slot1", "slot16")
    elif change == "duplicate":
        script = script.replace("t1", "t0")
    elif change == "unavailable":
        script = script.replace("slot1", "slot3")
    elif change == "missing":
        script = script.splitlines()[0]
    elif change == "stale":
        box["motion_edges"] += 1
    if change in ("extra", "duplicate", "invalid", "unavailable", "stale"):
        with pytest.raises(slicer.Failure):
            stream.call("printer.gcode.script", {"script": script})
    else:
        assert stream.call("printer.gcode.script", {"script": script}) == "ok"
    if change == "expired":
        monkeypatch.setattr(slicer.box_view, "time", SimpleNamespace(monotonic=lambda: 10**12))
    elif change == "changed":
        box["motion_edges"] += 1
    elif change == "new_sensor":
        box["lane_changes"][1] += 1
    elif change == "replaced":
        assert request("/server/files/upload", upload(job, "colour.gcode", path="parts"))[0] == 201
    elif change == "wrong_file":
        name = "other.gcode"
        assert request("/server/files/upload", upload(job, name))[0] == 201
    elif change == "disabled":
        server.job_mapping = False
    with pytest.raises(slicer.Failure):
        stream.call("printer.print.start", {"filename": name})
    assert not calls


@pytest.mark.parametrize("attempt", ["history", "maintenance", "invalid_script", "relabeled"])
def test_fluidd_slot_picker_invalidates_old_choice(fluidd_box, material_client, attempt):
    stream, _ = fluidd_box
    _, calls, _, server = material_client
    start = {"filename": "parts/colour.gcode"}
    assert stream.call("printer.gcode.script", {"script": FLUIDD_PICK}) == "ok"
    if attempt == "history":
        with pytest.raises(slicer.Failure):
            stream.call("printer.print.start", {"filename": "parts/stale [Plate 1, run 000001]"})
    elif attempt == "maintenance":
        server.restarting = True
        with pytest.raises(slicer.Failure):
            stream.call("printer.print.start", start)
        server.restarting = False
    elif attempt == "invalid_script":
        with pytest.raises(slicer.Failure):
            stream.call("printer.gcode.script", {"script": FLUIDD_PICK, "other": "x"})
    else:
        server.box_view.observe(
            server.snapshot(), tag=(server.catalog.public, 1, {"material": 3, "color": 2})
        )
    with pytest.raises(slicer.Failure):
        stream.call("printer.print.start", start)
    assert not calls


def test_studio_box_status_for_clients_without_identification(material_client, tmp_path):
    _, calls, status, _ = material_client
    with slicer.Server(tmp_path, KEY, port=0, studio_box_status=True) as server:
        status["plus4_handover"]["colour"] = {"phase": "loading", "operation_slot": "slot1"}
        query = {"multi_color_controller": "box"}
        http = server.invoke("GET", "/printer/objects/query", query)
        rpc = slicer.bridge_rpc.Session(server, live=True)
        assert (
            rpc.call("printer.objects.subscribe", {"objects": {"multi_color_controller": ["box"]}})
            == http
        )
        flat = http["status"]["multi_color_controller"]["box"]
        assert len(flat) == 449 and flat["box0_flow_state"] == 1
        assert not server.control and not calls


def test_studio_box_flow_is_per_connection_and_clears_on_recovery(material_client):
    request, calls, status, server = material_client
    service = status["plus4_handover"]
    controller = "multi_color_controller"
    params = {"objects": {controller: ["box"]}}
    stream = slicer.bridge_rpc.Session(server, live=True)
    other = slicer.bridge_rpc.Session(server, live=True)
    identity = {"type": "desktop", "client_name": "QIDIStudio", "version": "1", "url": "local"}
    stream.call("server.connection.identify", identity)
    other.call("server.connection.identify", dict(identity, type="web"))
    stock = other.call("printer.objects.subscribe", params)["status"][controller]["box"]
    assert len(stock) == 441
    first = stream.call("printer.objects.subscribe", params)["status"][controller]["box"]
    assert first == dict(
        stock, **{f"box{i}_{k}": 0 for i in range(4) for k in ("flow_state", "error_status")}
    )
    assert stream.update() is None

    def check(flow, error=0):
        change = stream.update()
        assert change and change["method"] == "notify_status_update"
        current = change["params"][0][controller]["box"]
        assert current["box0_flow_state"] == flow and current["box0_error_status"] == error
        assert stream.call("printer.objects.query", params)["status"][controller]["box"] == current
        assert "private" not in json.dumps(current) and stream.update() is None
        assert len(request(BOX_QUERY)[1]["result"]["status"][controller]["box"]) == 441

    service["colour"] = {"phase": "box_feed", "operation_slot": "slot1"}
    check(1)
    service["colour"]["phase"] = "box_withdraw"
    check(2)
    for phase in (
        "loading",
        "unloading",
        "initial_feed",
        "end_withdrawing",
        "box_insert",
        "box_insert_back",
        "box_feed",
        "box_eject",
    ):
        service["colour"]["phase"] = phase
        check(1 if phase in ("loading", "initial_feed", "box_insert", "box_feed") else 2)
    service["colour"]["phase"] = "box_heat"
    check(0)
    service["feed"] = {"phase": "to_inlet"}
    check(1)
    status["plus4_box_guard"].update(state="runout", latched=True)
    check(0, 1)
    status["plus4_box_guard"].update(state="disarmed", latched=False)
    check(1)
    service["feed"] = {"phase": "fault", "reason": "private"}
    check(0, 1)
    service["feed"] = None
    service["colour"] = {"phase": "idle"}
    check(0)
    service["colour"] = {"phase": "fault", "fault_id": "private"}
    check(0, 1)
    service["colour"] = {"phase": "idle"}
    check(0)
    service["colour"] = {"phase": "loading", "operation_slot": "slot1"}
    check(1)
    status["plus4_box box1"]["online"] = False
    check(0, 1)
    service["colour"] = None
    status["plus4_box box1"]["online"] = True
    check(0)
    assert other.update() is None and not calls


@pytest.mark.parametrize(
    "phase,reason,flow",
    [
        ("box_withdraw", "filament", 2),
        ("box_clear", "filament", 0),
        ("box_return", "filament", 0),
        ("box_done", "filament", 0),
        ("end_withdrawing", "filament", 2),
        ("end_clear", "filament", 0),
        ("end_return", "filament", 0),
        ("unloading", "path", 2),
        ("loading", "changed", 1),
        ("stabilizing", "filament", 0),
        ("check_load", "changed", 0),
        ("draining", "changed", 0),
        ("cleared", "changed", 0),
    ],
)
def test_studio_supervised_path_release_is_not_a_failed_transfer(
    material_client, phase, reason, flow
):
    _, _, status, server = material_client
    status["plus4_handover"]["colour"] = {"phase": phase, "operation_slot": "slot1"}
    guard = status["plus4_box_guard"]
    guard.update(state="runout", latched=True, lost_slot="slot1", reason=reason)

    def view():
        return server.box_view.observe(server.snapshot(), studio=True)["multi_color_controller"][
            "box"
        ]

    flat = view()
    assert (flat["box0_flow_state"], flat["box0_error_status"]) == (flow, 0)
    guard["lost_slot"] = "slot3"
    assert view()["box0_error_status"] == 1
    guard["lost_slot"] = "slot1"
    guard["reason"] = "pause_failed"
    assert view()["box0_error_status"] == 1
    guard["reason"] = reason
    status["plus4_handover"]["colour"]["phase"] = "fault"
    assert view()["box0_error_status"] == 1


def test_studio_reader_reports_only_the_unchanged_spool(material_client):
    _, calls, status, server = material_client
    service = status["plus4_handover"]
    stream = slicer.bridge_rpc.Session(server, live=True)
    stream.call(
        "server.connection.identify",
        {"type": "desktop", "client_name": "QIDIStudio", "version": "1", "url": "local"},
    )
    params = {"objects": {"multi_color_controller": ["box"], "box_extras": ["boxes"]}}
    stream.call("printer.objects.subscribe", params)
    activity = service["box_activity"] = {"reading": {"lane": 1, "counter": 1}}

    def check(reading):
        delta = stream.update()["params"][0]
        flat = delta["multi_color_controller"]["box"]
        assert flat["box0_flow_state"] == 3 * reading
        for group in ("slots", "filament_info"):
            for i, slot in enumerate(delta["box_extras"]["boxes"][0][group]):
                expected = int(reading and i == 1)
                assert slot["read_rfid_state"] == expected
                assert flat[f"box0_{group}_{i}_read_rfid_state"] == expected
        assert flat["loaded_slot"] is None

    check(1)
    status["plus4_box box1"]["lane_changes"][1] += 2
    check(0)
    for invalid in (True, 1.0, -1, 4, "1"):
        activity["reading"] = {"lane": invalid, "counter": 3}
        assert stream.update() is None
    activity["reading"] = {"lane": 1, "counter": 3}
    check(1)
    activity["reading"] = None
    check(0)
    assert not calls


def test_stock_box_projection_follows_sensors_without_mixing_operation_and_load(material_client):
    request, calls, status, server = material_client
    from unofficial.box import status_report

    status["plus4_box_guard"].update(state="armed", slot="slot1")
    status["plus4_box box1"]["path_occupied"] = True
    status["filament_switch_sensor filament"]["filament_detected"] = True
    status["aht10 box1"] = {"temperature": 26.1, "humidity": 37.8}
    names = request("/printer/objects/list")[1]["result"]["objects"]
    assert {"multi_color_controller", "box_extras", "box_stepper slot1"} <= set(names)
    view = request(BOX_QUERY)[1]["result"]["status"]
    controller = view["multi_color_controller"]
    assert len(controller) == 13 and controller["box_count"] == 1
    assert controller["operation"]["active_slot"] == "slot16"
    assert controller["box"]["box0_box_inserted_1"] == 1
    assert view["box_stepper slot1"]["runout_button"] == 0
    extras = view["box_extras"]
    assert extras["loaded_slot"] == "slot1" and extras["b_endstop_state"] == 0
    assert [x["is_online"] for x in extras["boxes"]] == [1, 0, 0, 0]
    report = status_report(view)
    assert report["adapter"] == {
        "loaded_slot": "slot1",
        "active_slot": "slot16",
        "busy": False,
        "extruder_present": True,
    }
    assert report["boxes"][0]["temperature"] == 26.1
    assert report["slots"][1]["present"] is True and report["slots"][1]["loaded"]
    status["plus4_box_guard"].update(state="runout", latched=True)
    status["plus4_box box1"]["present"][1] = False
    extras = request(BOX_QUERY)[1]["result"]["status"]["box_extras"]
    assert extras["loaded_slot"] is None and extras["last_load_slot"] == "slot1"
    assert not calls and "box_extras" not in server.snapshot()["status"]


def test_stock_material_command_and_subscription_invalidate_on_hidden_replacement(material_client):
    request, calls, status, server = material_client
    cfg = "/server/files/config/filament-0.4.json"
    assert json.loads(request(cfg)[1]) == PRESETS
    assert request(cfg, key="wrong")[0] == 401
    assert request(cfg, method="DELETE")[0] == 404
    sub = slicer.bridge_rpc.Session(server, live=True)
    payload = rpc(
        "printer.objects.subscribe",
        {"objects": {"multi_color_controller": ["box"], "box_extras": ["boxes"]}},
    )
    initial = sub.message(json.dumps(payload).encode())["result"]["status"]
    assert initial["box_extras"]["boxes"][0]["filament_info"][1]["filament_id"] == ""
    assert (
        request("/server/jsonrpc", rpc("printer.gcode.script", {"script": LABEL}))[1]["result"]
        == "ok"
    )
    change = sub.update()["params"][0]
    slot = change["box_extras"]["boxes"][0]["filament_info"][1]
    assert slot["filament_id"] == "PLA01" and slot["vendor_str"] == "Example"
    assert slot["min_temp"] == 180 and slot["box_max_temp"] == 45
    flat = change["multi_color_controller"]["box"]
    assert flat["box0_filament_info_1_color_rgb_str"] == ["#123ABC"]
    assert flat["box0_slots_1_color_rgb"] == 0x123ABC
    assert not sub.update()
    status["plus4_box box1"]["lane_changes"][1] += 2
    cleared = sub.update()["params"][0]
    assert cleared["multi_color_controller"]["box"]["box0_filament_info_1_filament_id"] == ""
    # QIDIStudio retains the previous colour unless element zero is a string.
    assert cleared["multi_color_controller"]["box"]["box0_filament_info_1_color_rgb_str"] == [""]
    assert cleared["box_extras"]["boxes"][0]["filament_info"][1]["color_rgb_str"] == []
    assert not calls


@pytest.mark.parametrize(
    "fault",
    [
        "offline",
        "counter",
        "read-only",
        "present",
        "path",
        "busy",
        "paused",
        "guard",
        "slot",
        "unknown",
        "vendor",
        "duplicate",
        "multiline",
        "color",
    ],
)
def test_stock_material_command_refusals(material_client, fault):
    request, calls, status, server = material_client
    box = status["plus4_box box1"]
    command = LABEL
    if fault == "offline":
        box["online"] = False
    if fault == "counter":
        box["lane_changes"][1] = True
    if fault == "read-only":
        server.control = False
    if fault == "present":
        box["present"][1] = False
    if fault == "path":
        box["path_occupied"] = True
    if fault == "busy":
        status["plus4_handover"]["preparation"]["phase"] = "running"
    if fault == "paused":
        status["pause_resume"]["is_paused"] = True
    if fault == "guard":
        status["plus4_box_guard"]["latched"] = True
    if fault == "slot":
        command = command.replace("SLOT=1", "SLOT=16")
    if fault == "unknown":
        command = command.replace("PLA", "ABS")
    if fault == "vendor":
        command = command.replace("Example", "Unlisted")
    if fault == "duplicate":
        command += " SLOT=1"
    if fault == "multiline":
        command += "\nM112"
    if fault == "color":
        command = command.replace("123abc", "abc")
    assert request("/printer/gcode/script", {"script": command})[0] in (400, 403, 409)
    assert "PLA01" not in json.dumps(request(BOX_QUERY)[1])
    assert not calls


@pytest.mark.parametrize(
    "field,bad",
    [
        ("type", "PLA\nM112"),
        ("filament_id", ""),
        ("nozzle_temperature", [190, 150]),
        ("box_temperature_range_high", [80]),
        ("filament_vendor", "Bad"),
        ("private", "hidden"),
    ],
)
def test_invalid_stock_material_preset_rejected(tmp_path, field, bad):
    source = tmp_path / "presets.json"
    source.write_text(
        json.dumps({"Example Sample PLA": dict(PRESETS["Example Sample PLA"], **{field: bad})})
    )
    with pytest.raises(ValueError):
        slicer.box_view.Presets(source)


def test_box_operation_slot_never_establishes_a_load(material_client):
    request, _, status, _ = material_client
    status["plus4_handover"]["colour"] = {"phase": "loading", "operation_slot": "slot2"}
    result = request(BOX_QUERY)[1]["result"]["status"]
    assert result["box_extras"]["loaded_slot"] is None
    assert result["multi_color_controller"]["operation"]["active_slot"] == "slot2"
    assert result["multi_color_controller"]["operation"]["box_button_state"] == 1


def test_box_label_cleared_by_offline_sample_even_if_input_reappears(material_client):
    request, _, status, _ = material_client
    assert request("/printer/gcode/script", {"script": LABEL})[0] == 200
    assert "PLA01" in json.dumps(request(BOX_QUERY)[1])
    status["plus4_box box1"]["online"] = False
    result = request(BOX_QUERY)[1]["result"]["status"]
    assert result["multi_color_controller"]["box_count"] == 0
    assert result["box_stepper slot1"]["runout_button"] is None
    status["plus4_box box1"]["online"] = True
    assert "PLA01" not in json.dumps(request(BOX_QUERY)[1])


def test_external_spool_does_not_announce_box(client):
    request, _, status, _ = client
    status["plus4_box box1"] = {}
    assert request(BOX_QUERY)[1]["result"]["status"] == {}
    assert "box_extras" not in request("/printer/objects/list")[1]["result"]["objects"]


@pytest.mark.parametrize("temperature,humidity", [(0.0, 0.0), (False, 23), (25, 101), (None, 50)])
def test_box_omits_unconfirmed_climate_sample(material_client, temperature, humidity):
    request, _, status, _ = material_client
    status["aht10 box1"] = {"temperature": temperature, "humidity": humidity}
    view = request(BOX_QUERY)[1]["result"]["status"]
    assert view["box_extras"]["boxes"][0]["aht20_temp"] is None
    assert view["multi_color_controller"]["box"]["box0_aht20_humidity"] is None


def test_qidistudio_objects_remain_bound_to_plate_and_never_change_job(client):
    request, calls, _, _ = client
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as contents:
        for n in (1, 2):
            contents.writestr(f"Metadata/plate_{n}.gcode", JOB)
        contents.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="1"/>'
            '<object identify_id="11" name="Wrong" skipped="false"/></plate>'
            '<plate><metadata key="index" value="2"/>'
            '<object identify_id="32" name="A&amp;B_id_0_copy_0" skipped="true"/>'
            '<object identify_id="95" name="Lid_id_1_copy_0" skipped="false"/>'
            "</plate></config>",
        )
    assert (
        request("/server/files/upload", upload(archive.getvalue(), "set.3mf", plateindex=2))[0]
        == 201
    )
    [item] = request("/api/qidiclient/files/list")[1]["result"]
    assert item["print_objects"] == [
        {"identify_id": 32, "name": "A&B_id_0_copy_0", "skipped": True},
        {"identify_id": 95, "name": "Lid_id_1_copy_0", "skipped": False},
    ]
    assert request("/server/files/gcodes/set.3mf") == (200, JOB)
    assert not calls


@pytest.mark.parametrize(
    "case",
    ["duplicate", "plate", "second_index", "large", "id", "skip", "truncated", "entity", "count"],
)
def test_invalid_slice_info_yields_no_client_objects(case):
    item = '<object identify_id="7" name="Example" skipped="false"/>'
    index = '<metadata key="index" value="1"/>'
    plate = f"<plate>{index}{item}</plate>"
    text = f"<config>{plate}</config>"
    if case == "duplicate":
        text = text.replace(item, item + item)
    if case == "plate":
        text = text.replace(plate, plate + plate)
    if case == "second_index":
        text = text.replace(index, index + index.replace("1", "3"))
    if case == "large":
        text += " " * 262144
    if case == "id":
        text = text.replace('"7"', '"2147483648"')
    if case == "skip":
        text = text.replace("false", "True")
    if case == "truncated":
        text = text[:-2]
    if case == "entity":
        text = '<!DOCTYPE config [<!ENTITY x "part">]>' + text.replace("Example", "&x;")
    if case == "count":
        text = text.replace(
            item,
            "".join(
                item.replace('"7"', f'"{i}"').replace("Example", f"p{i}") for i in range(1, 258)
            ),
        )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        out.writestr("Metadata/slice_info.config", text)
    with zipfile.ZipFile(buffer) as archive:
        assert slicer.plate_objects(archive, "1") == []


def test_large_slicer_job_reads_footer_without_joining_truncated_lines(tmp_path):
    path = tmp_path / "large.gcode"
    edge = 2 * 1024**2
    head = b"; generated by QIDISlicer 1.2.3\n"
    partial = b"; layer_height = 0.2"
    tail = (
        b"; nozzle_diameter = 9.9\n; total filament used [g] = 2.30, 0, 3.70\r\n"
        b"; used_extruders = 0;2\n; estimated printing time (normal mode) = 1h 13s\n"
        b"; filament_type = PLA;PLA;PETG\n; first_layer_height = 0.24\n"
    )
    path.write_bytes(
        head
        + b"\n" * (edge - len(head) - len(partial))
        + partial
        + b"5\nG1 X0\n; embedded: "
        + tail
        + b"\n" * (edge - len(tail))
    )
    data, _ = slicer.inspect_job(path)
    assert data == {
        "slicer": "QIDISlicer",
        "slicer_version": "1.2.3",
        "estimated_time": 3613,
        "used_extruders": "0;2",
        "filament_type": "PLA;PLA;PETG",
        "first_layer_height": 0.24,
        "filament_weight_total": 6.0,
    }


def test_qidistudio_multicolour_grams_count_once_in_library_and_totals(client):
    request, _, _, _ = client
    job = (
        b"; total filament weight [g] : 1.30,0.60,0.10\n"
        + JOB
        + b"; total filament used [g] = 1.30, 0.60, 0.10\n"
    )
    assert request("/server/files/upload", upload(job))[0] == 201
    [item] = request("/api/qidiclient/files/list")[1]["result"]
    assert item["show_filament_weight"] == "2g"
    assert request("/api/qidiclient/files/stats")[1]["result"]["total_filament_weight_grams"] == 2


@pytest.mark.parametrize("weight", ["1,-1", "1, 2,", "1, inf", "1 " * 32, "1," * 16 + "1"])
def test_malformed_material_lists_have_no_partial_total(tmp_path, weight):
    path = tmp_path / "pair.gcode"
    path.write_text("; total filament used [g] = " + weight + "\n")
    assert "filament_weight_total" not in slicer.inspect_job(path)[0]


def test_box_adapter_separates_stock_compatibility_defaults_from_measurements(material_client):
    request, _, status, _ = material_client
    for online in (True, False):
        status["plus4_box box1"]["online"] = online
        view = request(BOX_QUERY)[1]["result"]["status"]
        extras = view["box_extras"]
        flat = view["multi_color_controller"]["box"]
        assert len(flat) == 441
        assert flat["identity"] == "box_v1" and flat["box_count"] == int(online)
        assert flat["auto_refill"] == []
        assert extras["buffer"] == {
            "hall0_adc": 0,
            "hall1_adc": 0,
            "photo0": False,
            "photo1": False,
            "version": "",
        }
        for key, value in extras["buffer"].items():
            assert flat["buffer_" + key] == value
            assert type(flat["buffer_" + key]) is (
                bool if key.startswith("photo") else str if key == "version" else int
            )
        assert view["multi_color_controller"]["box_warning_info"] == []
        for i, box in enumerate(extras["boxes"]):
            prefix = f"box{i}_"
            assert len([k for k in flat if k.startswith(prefix)]) == 107
            assert flat[prefix + "is_online"] == int(i == 0 and online)
            for signal in ("box", "filament"):
                assert (
                    flat[prefix + "test_date_" + signal + "_instert_change_count"] == "00,00,00,00"
                )
                assert flat[prefix + "test_date_" + signal + "_instert_state"] == "0000"
            assert flat[prefix + "box_target_temp"] is None
            for lane in range(4):
                for key in ("limit_4in1_change_count", "limit_load_change_count"):
                    assert box[key][lane] == flat[prefix + f"{key}_{lane}"] == 0
                assert flat[prefix + f"filament_inserted_{lane}"] == 0
                assert flat[prefix + f"slots_{lane}_index"] == 4 * i + lane
                assert flat[prefix + f"slots_{lane}_vendor"] == 1
                assert flat[prefix + f"slots_{lane}_type"] == 1
                assert flat[prefix + f"slots_{lane}_temp"] == 1
                assert flat[prefix + f"filament_info_{lane}_color_rgb_str"] == [""]
                assert box["filament_info"][lane]["color_rgb_str"] == []
        assert flat["box0_box_inserted_1"] == (1 if online else None)
        assert flat["box0_hall_pulses"] == (9 if online else None)


def test_external_spool_preset_is_visible_without_announcing_box(material_client):
    request, calls, status, server = material_client
    status.pop("plus4_box box1")
    status.pop("plus4_box_guard")
    status["plus4_handover"]["slot"] = None
    status["filament_switch_sensor filament"]["filament_detected"] = True
    command = LABEL.replace("SLOT=1", "SLOT=16")
    assert request("/printer/gcode/script", {"script": command})[0] == 200
    view = request(BOX_QUERY)[1]["result"]["status"]
    assert set(view) == {"multi_color_controller"}
    adapter = view["multi_color_controller"]
    assert adapter["box"] == {} and adapter["enable_box"] == adapter["box_count"] == 0
    assert adapter["extra"]["identity"] == "external"
    label = adapter["extra"]["filament_info"]
    assert label["filament_id"] == "PLA01" and label["color_rgb_str"] == ["#123ABC"]
    assert label["min_temp"] == 180 and label["box_max_temp"] == 45
    assert set(label) == {
        "filament_id",
        "filament_str",
        "filament_type",
        "color_rgb_str",
        "vendor_str",
        "min_temp",
        "max_temp",
        "box_min_temp",
        "box_max_temp",
        "filament_per",
    }
    assert label["filament_per"] is None
    assert not calls and server.box_view.panel_labels() == {}
    status["filament_switch_sensor filament"]["filament_detected"] = False
    server.box_view.observe(server.snapshot(), monitor=True)
    assert request("/printer/gcode/script", {"script": command})[0] == 409
    status["filament_switch_sensor filament"]["filament_detected"] = True
    assert "PLA01" not in json.dumps(request(BOX_QUERY)[1])
    cleared = request(BOX_QUERY)[1]["result"]["status"]["multi_color_controller"]["extra"][
        "filament_info"
    ]
    assert cleared["color_rgb_str"] == [""]
    assert all(
        cleared[key] == "" for key in ("filament_id", "filament_type", "filament_str", "vendor_str")
    )
    assert all(
        cleared[key] == 0 for key in ("min_temp", "max_temp", "box_min_temp", "box_max_temp")
    )
    assert cleared["filament_per"] is None


@pytest.mark.parametrize(
    "fault", ["paused", "unknown", "disabled", "slot", "box", "offline", "running"]
)
def test_external_spool_label_requires_stationary_confirmed_supply(material_client, fault):
    request, calls, status, _ = material_client
    if fault != "box":
        status.pop("plus4_box box1")
    else:
        status["plus4_box box1"]["path_occupied"] = True
    status["plus4_handover"]["slot"] = "slot0" if fault == "slot" else None
    status["filament_switch_sensor filament"].update(
        enabled=fault != "disabled", filament_detected=True
    )
    if fault == "unknown":
        del status["plus4_handover"]["slot"]
    if fault == "paused":
        status["pause_resume"]["is_paused"] = True
    if fault == "offline":
        status["webhooks"]["state"] = "shutdown"
    if fault == "running":
        status["plus4_handover"]["preparation"]["phase"] = "running"
    command = LABEL.replace("SLOT=1", "SLOT=16")
    assert request("/printer/gcode/script", {"script": command})[0] == 409
    assert not calls


def test_external_spool_on_passively_monitored_box_expires_on_path_change(material_client):
    request, calls, status, server = material_client
    status.pop("plus4_box_guard")
    status["plus4_handover"]["slot"] = None
    status["filament_switch_sensor filament"]["filament_detected"] = True
    command = LABEL.replace("SLOT=1", "SLOT=16")
    assert request("/printer/gcode/script", {"script": command})[0] == 200
    controller = request(BOX_QUERY)[1]["result"]["status"]["multi_color_controller"]
    assert controller["extra"]["filament_info"]["filament_id"] == "PLA01"
    assert controller["box_count"] == 1 and controller["enable_box"] == 0
    assert controller["box"]["loaded_slot"] is None
    status["plus4_box box1"]["path_occupied"] = True
    server.box_view.observe(server.snapshot(), monitor=True)
    status["plus4_box box1"]["path_occupied"] = False
    assert "PLA01" not in json.dumps(request(BOX_QUERY)[1])
    assert not calls


MATERIAL_PATH = "/printer/multi_color_controller/set_filament_info"
MATERIAL_RPC = "printer.multi_color_controller.set_filament_info"
MATERIAL_FIELDS = {"slot": 1, "vendor": "Example", "filament": "Sample PLA", "color": "#123abc"}


@pytest.mark.parametrize("channel", ["post", "rpc", "websocket"])
def test_material_endpoint_notifies_subscribers_without_sending_gcode(material_client, channel):
    request, calls, _, server = material_client
    endpoints = request("/printer/list_endpoints")[1]["result"]["endpoints"]
    assert "multi_color_controller/set_filament_info" in endpoints
    assert "multi_color_controller/flow_stop" in endpoints
    session = slicer.bridge_rpc.Session(server, live=True)
    fields = {"objects": {"multi_color_controller": ["box"], "box_extras": ["boxes"]}}
    session.call("printer.objects.subscribe", fields)
    if channel == "post":
        assert request(MATERIAL_PATH, MATERIAL_FIELDS) == (200, {"result": "ok"})
    elif channel == "rpc":
        params = dict(MATERIAL_FIELDS, slot="1", filament="Example Sample PLA")
        assert request("/server/jsonrpc", rpc(MATERIAL_RPC, params))[1]["result"] == "ok"
    else:
        msg = rpc(MATERIAL_RPC, dict(MATERIAL_FIELDS, color="123ABC"))
        assert session.message(json.dumps(msg).encode())["result"] == "ok"
    update = session.update()["params"][0]
    assert update["multi_color_controller"]["box"]["box0_filament_info_1_filament_id"] == "PLA01"
    assert update["box_extras"]["boxes"][0]["filament_info"][1]["color_rgb_str"] == ["#123ABC"]
    assert session.update() is None and not calls


@pytest.mark.parametrize(
    "change",
    [
        {"slot": True},
        {"slot": 1.0},
        {"slot": {}},
        {"slot": "01"},
        {"slot": 4},
        {"vendor": None},
        {"filament": ["Sample PLA"]},
        {"color": 123456},
        {"color": "##FF0000"},
        {"color": "#12345"},
        {"filament": "Sample PLA\nM112"},
        {"extra": "M112"},
        {"slot": ""},
        {"vendor": "Unknown"},
    ],
)
def test_material_endpoint_rejects_invalid_values_on_both_transports(material_client, change):
    request, calls, _, _ = material_client
    fields = dict(MATERIAL_FIELDS, **change)
    assert request(MATERIAL_PATH, fields)[0] == 400
    assert request("/server/jsonrpc", rpc(MATERIAL_RPC, fields))[1]["error"]["code"] == -32602
    assert "PLA01" not in json.dumps(request(BOX_QUERY)[1])
    assert not calls


def test_material_endpoint_checks_access_and_observed_supply(material_client):
    request, calls, status, server = material_client
    assert request(MATERIAL_PATH, MATERIAL_FIELDS, key="wrong")[0] == 401
    assert request(MATERIAL_PATH + "?slot=1", MATERIAL_FIELDS)[0] == 400
    assert (
        request(MATERIAL_PATH + "?slot=1&vendor=Example&filament=Sample+PLA&color=123ABC")[0] == 404
    )
    assert request(MATERIAL_PATH, {"slot": 1})[0] == 400
    status["plus4_box box1"]["path_occupied"] = True
    assert request(MATERIAL_PATH, MATERIAL_FIELDS)[0] == 409
    status["plus4_box box1"]["path_occupied"] = False
    server.control = False
    assert request(MATERIAL_PATH, MATERIAL_FIELDS)[0] == 403
    assert (
        "multi_color_controller/set_filament_info"
        not in request("/printer/list_endpoints")[1]["result"]["endpoints"]
    )
    assert "PLA01" not in json.dumps(request(BOX_QUERY)[1]) and not calls


def test_material_endpoint_requires_presets(client):
    request, calls, _, _ = client
    assert (
        "multi_color_controller/set_filament_info"
        not in request("/printer/list_endpoints")[1]["result"]["endpoints"]
    )
    assert request(MATERIAL_PATH, MATERIAL_FIELDS)[0] == 409
    assert not calls


def test_studio_plate_preview_tracks_selected_revision(client):
    request, _, status, _ = client
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as contents:
        contents.writestr("Metadata/plate_2.gcode", JOB)
        contents.writestr("Metadata/plate_2.png", png)
    body = upload(archive.getvalue(), "Set A.gcode.3mf", plateindex=2, print="true")
    assert request("/server/files/upload", body)[0] == 201
    library = "/server/files/gcodes/.thumbs/Set%20A.gcode/plate_2.png"
    active = "/server/files/.temp/plate_2.png"
    assert request(library) == (200, png)
    assert request(active)[0] == 404
    stats = status["print_stats"]
    stats.update(filename="tmp0.gcode", state="paused")
    for url in (active, library):
        assert request(url, key="wrong")[0] == 401
        assert request(url + "?date=123") == (200, png)
        for index in ("1", "", "02", "../../2"):
            assert request(url.replace("_2.", "_" + index + "."))[0] in (400, 404)
    q = "/printer/objects/query?print_stats="
    assert request(q + "plateindex")[1]["result"]["status"]["print_stats"] == {"plateindex": "2"}
    assert request(q + "filename,plateindex")[1]["result"]["status"]["print_stats"] == {
        "filename": "Set A.gcode.3mf",
        "plateindex": "2",
    }
    # Keep the original job identity and never serve the new upload's picture.
    assert (
        request(
            "/server/files/upload", upload(archive.getvalue(), "Set A.gcode.3mf", plateindex=2)
        )[0]
        == 201
    )
    assert request(library) == (200, png)
    assert request(active)[0] == 404


def test_studio_plain_preview_and_ambiguous_basenames(client):
    request, _, status, _ = client
    png = b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    job = b"; thumbnail begin 1x1 %d\n; " % len(png) + png + b"\n; thumbnail end\n" + JOB
    assert (
        request("/server/files/upload", upload(job, "sample.gcode", path="foo", print="true"))[0]
        == 201
    )
    stats = status["print_stats"]
    stats.update(filename="tmp0.gcode", state="printing")
    active = "/server/files/.temp/plate_.png"
    library = "/server/files/gcodes/.thumbs/sample.gcode/plate_1.png"
    assert request(active) == request(library) == (200, base64.b64decode(png))
    assert request("/server/files/.temp/plate_1.png")[0] == 404
    assert request("/server/files/upload", upload(job, "sample.gcode", path="bar"))[0] == 201
    assert request(library)[0] == 404
    for folder in ("foo", "bar"):
        scoped = library.replace(".thumbs/", ".thumbs/" + folder + "/")
        assert request(scoped) == (200, base64.b64decode(png))
        assert request(scoped.replace(folder + "/", "missing/"))[0] == 404
        assert request(scoped.replace(folder + "/", "../"))[0] in (400, 404)
    assert request(active)[0] == 200
    stats.update(state="standby")
    assert request(active)[0] == 404


def test_studio_subscribes_to_print_phase_and_part_fan(client):
    request, calls, status, server = client
    status.update(
        fan={"speed": 0.25, "rpm": None},
        print_stats_manager={"main_status": "bed_heating", "sub_status": "Heating"},
    )
    names = request("/printer/objects/list")[1]["result"]["objects"]
    assert {"fan", "fan_generic cooling_fan", "print_stats_manager"} <= set(names)
    sub = slicer.bridge_rpc.Session(server, live=True)
    fields = {
        "print_stats_manager": ["main_status", "sub_status"],
        "fan_generic cooling_fan": ["speed"],
    }
    initial = sub.call("printer.objects.subscribe", {"objects": fields})
    assert initial["status"] == {
        "print_stats_manager": status["print_stats_manager"],
        "fan_generic cooling_fan": {"speed": 0.25},
    }
    status.update(
        fan={"speed": 0.8},
        print_stats_manager={"main_status": "printing", "sub_status": "Printing"},
    )
    assert sub.update()["params"][0] == {
        "print_stats_manager": status["print_stats_manager"],
        "fan_generic cooling_fan": {"speed": 0.8},
    }
    assert sub.update() is None
    assert (
        request("/printer/gcode/script", {"script": "SET_FAN_SPEED FAN=cooling_fan SPEED=0.75"})[0]
        != 200
    )
    assert not calls


def test_studio_klippy_lifecycle_and_resubscription(client, monkeypatch):
    connect = pytest.importorskip("websockets.sync.client").connect
    request, calls, state, server = client
    original = printctl.request
    offline = threading.Event()

    def query(*args, **kwargs):
        if offline.is_set():
            raise ConnectionRefusedError
        return original(*args, **kwargs)

    monkeypatch.setattr(printctl, "request", query)
    url = f"ws://127.0.0.1:{server.server_port}/websocket"
    with connect(url, additional_headers={"X-Api-Key": KEY}, proxy=None) as ws:

        def receive():
            return json.loads(ws.recv(timeout=3))

        def notify(name):
            assert receive() == {"jsonrpc": "2.0", "method": "notify_klippy_" + name, "params": []}

        fields = {"objects": {"print_stats": ["state"]}}
        ws.send(json.dumps(rpc("printer.objects.subscribe", fields)))
        assert receive()["result"]["status"]["print_stats"] == {"state": "printing"}
        state["webhooks"]["state"] = "shutdown"
        notify("shutdown")
        assert request("/server/info")[1]["result"]["klippy_state"] == "shutdown"
        offline.set()
        notify("disconnected")
        info = request("/server/info")[1]["result"]
        assert info["klippy_state"] == "disconnected" and not info["klippy_connected"]
        assert request("/printer/print/resume", {})[0] == 503
        assert not calls
        state["webhooks"]["state"] = "ready"
        state["print_stats"]["state"] = "paused"
        offline.clear()
        notify("ready")
        assert receive()["params"][0] == {"print_stats": {"state": "paused"}}
        ws.send(json.dumps(rpc("printer.objects.subscribe", fields)))
        assert receive()["result"]["status"]["print_stats"] == {"state": "paused"}
        state["plus4_handover"]["instance"] = "replacement"
        notify("disconnected")
        assert request("/printer/print/resume", {})[0] == 409
        assert not calls


def test_lifecycle_suppresses_duplicate_late_and_unauthenticated_notifications(client):
    _, _, _, server = client
    events = server.events
    live = slicer.bridge_rpc.Session(server, live=True)
    guest = slicer.bridge_rpc.Session(server, live=True, authorized=False)
    events.connect(live)
    events.connect(guest)
    stamp = next(server.status_queries)
    events.klippy(stamp, "shutdown")
    events.klippy(stamp - 1, "disconnected")
    events.klippy(next(server.status_queries), "shutdown")
    assert events.pending(guest) == []
    assert events.pending(live) == [
        {"jsonrpc": "2.0", "method": "notify_klippy_shutdown", "params": []}
    ]


def test_late_success_cannot_republish_status_after_service_replacement(client, monkeypatch):
    request, calls, status, server = client
    original = printctl.request

    def query(*args, **kwargs):
        if threading.current_thread().name == "lagging":
            old = original(*args, **kwargs)
            old = dict(old, status=dict(old["status"], plus4_handover={"instance": "session"}))
            started.set()
            assert release.wait(5)
            return old
        return original(*args, **kwargs)

    monkeypatch.setattr(printctl, "request", query)
    started, release = threading.Event(), threading.Event()
    stream = slicer.bridge_rpc.Session(server, live=True)
    stream.call("printer.objects.subscribe", {"objects": {"print_stats": ["state"]}})
    status["print_stats"]["state"] = "paused"
    results = []
    thread = threading.Thread(name="lagging", target=lambda: results.append(stream.update()))
    thread.start()
    try:
        assert started.wait(2)
        status["plus4_handover"]["instance"] = "replacement"
        assert request("/server/info")[1]["result"]["klippy_connected"] is False
    finally:
        release.set()
        thread.join(5)
    assert results == [None]
    assert not calls


def test_stock_auto_reload_is_a_guarded_setting_and_live_integer(material_client, monkeypatch):
    request, calls, status, server = material_client
    colour = {"phase": "idle", "automatic": True, "auto_reload": True}
    status["plus4_handover"]["colour"] = colour
    original = printctl.request

    def dispatch(work, method, **params):
        if method != "plus4/colour":
            return original(work, method, **params)
        calls.append(params)
        colour["auto_reload"] = params["enable"] == "1"
        return colour

    monkeypatch.setattr(printctl, "request", dispatch)

    def detected():
        value = request(BOX_QUERY)[1]["result"]["status"]["multi_color_controller"][
            "auto_reload_detect"
        ]
        assert type(value) is int
        return value

    assert detected() == 1
    assert "SET_ENABLE_AUTO_RELOAD" in request("/printer/gcode/help")[1]["result"]
    path = "/printer/gcode/script"
    payload = {"script": 'SET_ENABLE_AUTO_RELOAD ENABLE="0"'}
    assert request(path, payload, key="bad")[0] == 401
    server.control = False
    assert request(path, payload)[0] == 403
    assert "SET_ENABLE_AUTO_RELOAD" not in request("/printer/gcode/help")[1]["result"]
    server.control = True
    assert request(path, payload) == (200, {"result": "ok"})
    assert detected() == 0
    assert (
        request(
            "/server/jsonrpc",
            rpc("printer.gcode.script", {"script": "SET_ENABLE_AUTO_RELOAD ENABLE=1"}),
        )[1]["result"]
        == "ok"
    )
    assert detected() == 1
    assert calls == [
        {
            "action": "auto-reload",
            "instance": "session",
            "sample": 42,
            "enable": value,
            "timeout": 3,
        }
        for value in ("0", "1")
    ]


def test_stock_auto_reload_rejects_extra_code_and_missing_commission(material_client):
    request, calls, status, _ = material_client
    path = "/printer/gcode/script"
    script = "SET_ENABLE_AUTO_RELOAD ENABLE="
    assert request(path, {"script": script + "1"})[0] == 409
    status["plus4_handover"]["colour"] = {"phase": "idle", "automatic": True, "auto_reload": False}
    for suffix in ("", "2", "01", "True", '"1', '1"', "1 ENABLE=0", "1\nM112", "1;G28", "1\n"):
        assert request(path, {"script": script + suffix})[0] == 400
    assert not calls


@pytest.mark.parametrize(
    "command,action", [("LOAD", "box-load"), ("UNLOAD", "box-unload"), ("EJECT", "box-eject")]
)
def test_qidistudio_standalone_box_requests_require_manual_and_route(
    material_client, monkeypatch, command, action
):
    request, calls, state, server = material_client
    original = printctl.request

    def dispatch(work, method, **params):
        if method != "plus4/colour":
            return original(work, method, **params)
        calls.append(params)
        return {"phase": "box_start", "operation_slot": "slot1"}

    monkeypatch.setattr(printctl, "request", dispatch)
    state["toolhead"] = {"print_time": 11.25}
    name = command + "_FILAMENT_CONTROL"
    path = "/printer/gcode/script"
    script = {"script": name + " SLOT=1"}
    colour = state["plus4_handover"]["colour"] = {
        "phase": "idle",
        "automatic": True,
        "standalone": True,
    }
    assert request(path, script)[0] == 403
    assert name not in request("/printer/gcode/help")[1]["result"]
    server.manual_controls = True
    colour["standalone"] = False
    assert request(path, script)[0] == 409
    colour["standalone"] = True
    if command == "EJECT":
        assert name not in request("/printer/gcode/help")[1]["result"]
        assert request(path, script)[0] == 409
        colour["eject_slots"] = ["slot1"]
        assert request(path, {"script": name + " SLOT=0"})[0] == 409
    assert request(path, script, key="wrong")[0] == 401
    assert name in request("/printer/gcode/help")[1]["result"]
    for extra in ("16", "01", "-1", "4", "1\nM112", "1 SLOT=0", "1;G1 E1", ""):
        assert request(path, {"script": name + " SLOT=" + extra})[0] == 400
    assert not calls
    assert request("/server/jsonrpc", rpc("printer.gcode.script", script))[1]["result"] == "ok"
    assert calls == [
        {
            "action": action,
            "slot": "slot1",
            "sample": 42,
            "instance": "session",
            "print_time": 11.25,
            "timeout": 3,
        }
    ]


@pytest.mark.parametrize("phase", ["box_heat", "box_purge", "fault", "idle"])
def test_guarded_inlet_alone_does_not_confirm_standalone_engagement(material_client, phase):
    request, _, state, _ = material_client
    state["plus4_box_guard"].update(state="armed", slot="slot1")
    state["plus4_box box1"]["path_occupied"] = True
    state["filament_switch_sensor filament"]["filament_detected"] = True
    state["plus4_handover"]["colour"] = {
        "phase": phase,
        "standalone": True,
        "operation_slot": "slot1",
    }
    view = request(BOX_QUERY)[1]["result"]["status"]
    assert view["box_extras"]["loaded_slot"] == ("slot1" if phase == "idle" else None)


def test_history_recovers_private_record_and_reports_storage_fault(client):
    request, calls, status, _ = client
    status["print_stats"].update(filename="", state="standby")
    status["plus4_run_log"] = {
        "version": 1,
        "storage": "fault",
        "recent": [["a" * 32, "tmpabcde123.gcode", "completed", 1720000000, 15, 10, 22]],
    }
    rows = request("/server/history/list")[1]["result"]["jobs"]
    [job] = [row for row in rows if row["filename"] == "tmpabcde123.gcode"]
    assert job["status"] == "completed" and job["end_time"] == 1720000015
    assert job["filament_used"] == 22
    assert any(
        "history storage" in warning for warning in request("/server/info")[1]["result"]["warnings"]
    )
    assert "plus4_run_log" not in request("/printer/objects/list")[1]["result"]["objects"]
    code, data = request("/printer/objects/query?plus4_run_log")
    assert code == 400 or (code == 200 and data["result"]["status"] == {})
    assert not calls


@pytest.mark.parametrize("external", [False, True])
def test_material_focus_stale_samples_removal_and_reset(material_client, external):
    from unofficial.handover import reporting

    request, calls, status, server = material_client
    sent = []
    client = SimpleNamespace(
        publish=lambda topic, payload, **kw: sent.append((topic, json.loads(payload)))
    )
    session = reporting.Session(client, serial="test", version="1", ver="1", clock=lambda: 1)
    if external:
        status.pop("plus4_box box1")
        status["plus4_handover"]["slot"] = None
        status["filament_switch_sensor filament"]["filament_detected"] = True
    assert (
        request(
            "/printer/gcode/script",
            {"script": LABEL.replace("SLOT=1", "SLOT=16") if external else LABEL},
        )[0]
        == 200
    )
    field = "extra" if external else "box"
    params = {"expireAt": 10000, "objects": {"multi_color_controller": [field]}}
    session.connect(shard="", user="viewer", materials=server.box_view)
    token = session.focus("focus.start", params)
    report = server.snapshot()
    assert not session.report(token, 0, dict(report, eventtime=41))
    assert session.report(token, 1, report)
    topic, frame = sent.pop()
    assert topic == "u/viewer" and "PLA01" in str(frame) and "#123ABC" in str(frame)
    assert "filament_dev" not in str(frame) and "session" not in str(frame)
    session.connect(shard="", user="other")
    different = session.focus("focus.start", params)
    session.report(different, 2, report)
    assert "PLA01" not in str(sent) and "#123ABC" not in str(sent)
    session.connect(shard="", user="viewer", materials=server.box_view)
    token = session.focus("focus.start", params)
    assert session.report(token, 3, report)
    if external:
        status["filament_switch_sensor filament"]["filament_detected"] = False
    else:
        status["plus4_box box1"]["lane_changes"][1] += 2
    assert session.report(token, 4, server.snapshot())
    cleared = sent[-1][1]["data"]["status"]["multi_color_controller"][field]
    assert "PLA01" not in str(cleared)
    assert (
        cleared["filament_info"]["color_rgb_str"]
        if external
        else cleared["box0_filament_info_1_color_rgb_str"]
    ) == [""]
    assert "PLA01" not in str(request(BOX_QUERY)[1]) and not calls


def test_material_label_over_bound_tls_subscription(material_client, loopback_broker, tmp_path):
    import queue
    import time

    import paho.mqtt.client as mqtt

    _, calls, status, _ = material_client
    profile = dict(
        loopback_broker,
        host="127.0.0.1",
        client_id="printer",
        username="fixture",
        password="disposable",
        serial="sample",
        version="2",
        ver="v1",
        shard="test",
        user="viewer",
        bound=True,
        focus_topic="d/sample",
        mapping={"standby": ["summary", "idle"]},
    )
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile))
    path.chmod(0o600)
    observer = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="viewer")
    observer.tls_set(ca_certs=profile["ca"])
    observer.username_pw_set("fixture", "disposable")
    inbox = queue.Queue()
    ready = threading.Event()
    observer.on_connect = lambda c, *args: c.subscribe("u/viewer", qos=1)
    observer.on_subscribe = lambda *args: ready.set()
    observer.on_message = lambda c, u, m: inbox.put(json.loads(m.payload))
    observer.connect(profile["host"], profile["port"])
    observer.loop_start()
    try:
        assert ready.wait(4)
        with slicer.Server(
            tmp_path,
            KEY,
            port=0,
            control=True,
            mqtt_profile=path,
            mqtt_materials=True,
            filament_presets=tmp_path / "presets.json",
        ) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.05,))
            worker.start()
            try:
                deadline = time.monotonic() + 5
                while not server.broker.online and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert server.broker.online and not server.broker.jobs
                server.invoke("POST", "/printer/gcode/script", {"script": LABEL})
                params = {
                    "action": "focus.start",
                    "expireAt": int(time.time() * 1000) + 12000,
                    "objects": {
                        "multi_color_controller": ["box"],
                        "box_extras": ["boxes", "auto_refill"],
                    },
                }
                observer.publish("d/sample", json.dumps(params), qos=1).wait_for_publish(3)
                first = inbox.get(timeout=5)["data"]["status"]
                assert first["multi_color_controller"]["box"][
                    "box0_filament_info_1_color_rgb_str"
                ] == ["#123ABC"]
                assert first["box_extras"]["boxes"][0]["filament_info"][1]["filament_id"] == "PLA01"
                assert first["box_extras"]["auto_refill"] == []
                server.invoke(
                    "POST", "/printer/gcode/script", {"script": LABEL.replace("SLOT=1", "SLOT=2")}
                )
                paired = inbox.get(timeout=5)["data"]["status"]
                expected = [
                    {"slot": ["1B", "1C"], "type": "Example Sample PLA", "color": "#123ABC"}
                ]
                assert paired["multi_color_controller"]["box"]["auto_refill"] == expected
                assert paired["box_extras"]["auto_refill"] == expected
                status["plus4_box box1"]["lane_changes"][1] += 2
                status["plus4_box box1"]["lane_changes"][2] += 2
                delta = inbox.get(timeout=5)["data"]["status"]
                assert delta["multi_color_controller"]["box"][
                    "box0_filament_info_1_color_rgb_str"
                ] == [""]
                assert delta["box_extras"]["auto_refill"] == []
                assert delta["multi_color_controller"]["box"]["auto_refill"] == []
                assert "PLA01" not in str(delta) and not calls
            finally:
                server.shutdown()
                worker.join(5)
    finally:
        observer.disconnect()
        observer.loop_stop()


def test_studio_subscription_updates_during_its_own_reader_request(material_client, monkeypatch):
    from websockets.sync.client import connect

    _, calls, status, server = material_client
    original = printctl.request
    finish = threading.Event()

    def read(work, method, **params):
        if method != "plus4/reader":
            return original(work, method, **params)
        calls.append(params["slot"])
        service["box_activity"] = {"reading": {"lane": 1, "counter": 1}}
        try:
            if not finish.wait(5):
                raise RuntimeError("No subscription update")
            return {"material": 1, "color": 4}
        finally:
            service["box_activity"] = {}

    monkeypatch.setattr(printctl, "request", read)
    status["toolhead"] = {"print_time": 11.25}
    status["plus4_box box1"]["path_changes"] = 5
    service = status["plus4_handover"]
    service["reader_map"] = "1122"
    server.manual_controls = True
    server.catalog = SimpleNamespace(
        public={
            "filament": {"1": "Sample PLA"},
            "vendor_list": {"1": "Example"},
            "colordict": {"4": "#ABCDEF"},
            "type": {"1": "PLA"},
            "min_temp": {"1": 190},
            "max_temp": {"1": 218},
            "box_min_temp": {"1": 30},
            "box_max_temp": {"1": 45},
        }
    )
    with connect(f"ws://127.0.0.1:{server.server_port}/websocket", proxy=None) as ws:

        def receive(key):
            for _ in range(15):
                data = json.loads(ws.recv(timeout=3))
                if data.get("id", data.get("method")) == key:
                    return data
                assert data.get("method") in ("notify_agent_event", "notify_proc_stat_update")
            pytest.fail(f"Missing {key}")

        identity = {
            "type": "desktop",
            "client_name": "QIDIStudio",
            "version": "1",
            "url": "local",
            "api_key": KEY,
        }
        ws.send(json.dumps(rpc("server.connection.identify", identity)))
        assert "connection_id" in receive(1)["result"]
        params = {"objects": {"multi_color_controller": ["box"]}}
        ws.send(json.dumps(rpc("printer.objects.subscribe", params, 2)))
        assert (
            receive(2)["result"]["status"]["multi_color_controller"]["box"]["box0_flow_state"] == 0
        )
        cmd = {"script": "READ_RFID SLOT=1"}
        ws.send(json.dumps(rpc("printer.gcode.script", cmd, 3)))
        try:
            flat = receive("notify_status_update")["params"][0]["multi_color_controller"]["box"]
            assert (
                flat["box0_flow_state"] == 3 and flat["box0_filament_info_1_read_rfid_state"] == 1
            )
            ws.send(json.dumps(rpc("printer.gcode.script", cmd, 4)))
            assert receive(4)["error"]["code"] == 409
        finally:
            finish.set()
        assert receive(3)["result"] == "ok"
        flat = receive("notify_status_update")["params"][0]["multi_color_controller"]["box"]
        assert flat["box0_flow_state"] == flat["box0_filament_info_1_read_rfid_state"] == 0
        assert flat["box0_filament_info_1_filament_id"] == "PLA01"
    assert calls == ["slot1"]


def test_stock_read_rfid_projects_only_confirmed_labels(material_client, monkeypatch):
    request, calls, status, server = material_client
    original = printctl.request

    def read(work, method, **params):
        if method != "plus4/reader":
            return original(work, method, **params)
        calls.append(params)
        return {"material": 1, "color": 4}

    monkeypatch.setattr(printctl, "request", read)
    status["toolhead"] = {"print_time": 11.25}
    status["plus4_box box1"]["path_changes"] = 5
    path = "/printer/gcode/script"
    cmd = {"script": "READ_RFID SLOT=1"}
    assert request(path, cmd)[0] == 403
    server.manual_controls = True
    assert request(path, cmd)[0] == 409
    status["plus4_handover"]["reader_map"] = "1122"
    assert request(path, cmd)[0] == 409
    from types import SimpleNamespace

    server.catalog = SimpleNamespace(
        public={
            "filament": {"1": "Sample PLA"},
            "vendor_list": {"1": "Example"},
            "colordict": {"4": "#ABCDEF"},
            "type": {"1": "PLA"},
            "min_temp": {"1": 190},
            "max_temp": {"1": 218},
            "box_min_temp": {"1": 30},
            "box_max_temp": {"1": 45},
        }
    )
    assert "READ_RFID" in request("/printer/gcode/help")[1]["result"]
    for slot in ["16", "4", "-1", "1 CONFIRM=1", "1\nM112"]:
        assert request(path, {"script": "READ_RFID SLOT=" + slot})[0] == 400
    assert not calls
    assert request("/server/jsonrpc", rpc("printer.gcode.script", cmd))[1]["result"] == "ok"
    assert (
        len(calls) == 1
        and calls[0]["slot"] == "slot1"
        and calls[0]["evidence"]["path_changes"] == 5
    )

    def info():
        view = request(BOX_QUERY)[1]["result"]["status"]
        box = view["box_extras"]["boxes"][0]
        row = box["filament_info"][1]
        assert (
            box["slots"][1]["info_from_rfid"]
            == row["info_from_rfid"]
            == view["multi_color_controller"]["box"]["box0_filament_info_1_info_from_rfid"]
        )
        return row

    row = info()
    assert row["info_from_rfid"] == 1 and row["color_rgb_str"] == ["#ABCDEF"]
    assert row["filament_id"] == "PLA01" and server.box_view.panel_labels()["1"] == [
        1,
        "PLA",
        "#ABCDEF",
    ]
    assert request(path, {"script": LABEL})[0] == 200
    assert info()["info_from_rfid"] == 0
    assert request(path, cmd)[0] == 200
    status["plus4_box box1"]["lane_changes"][1] += 2
    assert info()["info_from_rfid"] == 0 and info()["filament_id"] == ""
    server.catalog.public["filament"]["1"] = "Unlisted PLA"
    server.box_view.presets = None
    assert request(path, cmd)[0] == 200
    row = info()
    assert row["info_from_rfid"] == 1 and row["filament_id"] == ""
    assert row["filament_str"] == "Example Unlisted PLA" and row["max_temp"] == 218
    del server.catalog.public["colordict"]["4"]
    assert request(path, cmd)[0] == 409
    assert info()["info_from_rfid"] == 0


@pytest.mark.parametrize(
    "setting,command,field",
    [
        ("insert", "SET_ENABLE_RFID_READ", "auto_read_rfid"),
        ("boot", "SET_ENABLE_INIT_READ_RFID", "auto_init_detect"),
    ],
)
def test_reader_settings_require_authority_and_host_confirmation(
    material_client, monkeypatch, setting, command, field
):
    request, calls, status, server = material_client
    original = printctl.request
    options = {"insert": False, "boot": False}

    def dispatch(work, method, **params):
        if method != "plus4/reader-setting":
            return original(work, method, **params)
        calls.append(params)
        options[params["setting"]] = params["enable"] == "1"
        return options

    monkeypatch.setattr(printctl, "request", dispatch)
    cmd = {"script": command + ' ENABLE="1"'}
    path = "/printer/gcode/script"
    assert request(path, cmd)[0] == 403
    server.manual_controls = True
    assert request(path, cmd)[0] == 409
    status["plus4_handover"]["reader_settings"] = options
    for extra in ("2", "1 G28", "1\\nM112", "1 ENABLE=1", '"1'):
        assert request(path, {"script": command + " ENABLE=" + extra})[0] == 400
    assert not calls
    assert command in request("/printer/gcode/help")[1]["result"]
    assert request(path, cmd)[0] == 200
    assert len(calls) == 1 and calls[0]["setting"] == setting
    assert request(BOX_QUERY)[1]["result"]["status"]["multi_color_controller"][field] == 1


def test_refill_groups_use_full_labels_in_lane_order_and_expire(material_client):
    request, calls, status, server = material_client
    box = status["plus4_box box1"]
    box["present"] = [True] * 4
    labels = server.box_view.presets.rows
    labels["Example Other PLA"] = dict(labels["Example Sample PLA"], filament_id="PLA02")

    def assign(lane, name="Sample PLA", colour="123ABC"):
        fields = dict(MATERIAL_FIELDS, slot=lane, filament=name, color=colour)
        assert request(MATERIAL_PATH, fields) == (200, {"result": "ok"})

    def groups():
        view = request(BOX_QUERY)[1]["result"]["status"]
        assert (
            view["box_extras"]["auto_refill"]
            == view["multi_color_controller"]["box"]["auto_refill"]
        )
        assert view["multi_color_controller"]["auto_reload_detect"] == 0
        return view["box_extras"]["auto_refill"]

    session = slicer.bridge_rpc.Session(server, live=True)
    session.call("printer.objects.subscribe", {"objects": {"box_extras": ["auto_refill"]}})
    assert not groups()
    assign(3)
    assign(2, "Other PLA")
    assign(0, colour="ffaa00")
    assert not groups() and session.update() is None
    assign(1, colour="#123abc")
    blue = {"slot": ["1B", "1D"], "type": "Example Sample PLA", "color": "#123ABC"}
    assert groups() == [blue]
    assert session.update()["params"][0] == {"box_extras": {"auto_refill": [blue]}}
    assign(2, colour="ffaa00")
    orange = {"slot": ["1A", "1C"], "type": "Example Sample PLA", "color": "#FFAA00"}
    assert groups() == [orange, blue]
    assign(0)
    assert groups() == [dict(blue, slot=["1A", "1B", "1D"])]
    box["lane_changes"][0] += 2
    assert groups() == [blue]
    box["present"][3] = False
    assert not groups()
    assert session.update()["params"][0] == {"box_extras": {"auto_refill": []}}
    box["present"][3] = True
    assert not groups()
    assign(3)
    assert groups() == [blue]
    box["online"] = False
    assert not groups() and not calls


def test_refill_groups_require_material_sharing_on_mqtt(material_client):
    from unofficial.handover import reporting

    request, calls, _, server = material_client
    for lane in (1, 2):
        assert request(MATERIAL_PATH, dict(MATERIAL_FIELDS, slot=lane))[0] == 200
    messages = []
    client = SimpleNamespace(
        publish=lambda topic, payload, **kw: messages.append(json.loads(payload))
    )
    session = reporting.Session(client, serial="test", version="1", ver="1", clock=lambda: 1)
    params = {"expireAt": 10000, "objects": {"box_extras": ["auto_refill"]}}
    for user, materials in (("one", None), ("two", server.box_view), ("three", None)):
        session.connect(shard="", user=user, materials=materials)
        token = session.focus("focus.start", params)
        assert session.report(token, 1, server.snapshot())
        expected = (
            [{"slot": ["1B", "1C"], "type": "Example Sample PLA", "color": "#123ABC"}]
            if materials
            else []
        )
        assert messages[-1]["data"]["status"]["box_extras"]["auto_refill"] == expected
    assert not calls


SCAN = "/server/files/metascan"


def test_metascan_refreshes_native_metadata_without_replacing_queued_revision(client):
    request, calls, status, server = client
    name = "parts/Cube 1.gcode"
    args = {"filename": name}
    png = b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    data = (
        b";TIME:361\n; thumbnail begin 1x1 %d\n; " % len(png) + png + b"\n; thumbnail end\n" + JOB
    )
    assert request("/server/files/upload", upload(data, path="parts"))[0] == 201
    assert request("/server/job_queue/job", {"filenames": [name]})[0] == 200
    saved = server.library.metadata(name)
    assert saved["estimated_time"] == 361 and len(saved["thumbnails"]) == 1
    with server.library.connect() as db:
        db.execute("UPDATE jobs SET details='{}'")
        db.execute("DELETE FROM previews")
    assert request(SCAN, args) == (200, {"result": saved})
    assert request("/server/jsonrpc", rpc("server.files.metascan", args))[1]["result"] == saved
    assert server.library.metadata(name) == saved
    assert request("/server/files/gcodes/parts/Cube%201.gcode") == (200, data)
    assert not calls
    status["print_stats"]["state"] = "standby"
    assert request("/server/job_queue/start", {})[0] == 200
    assert calls == [("start", data)]


def test_metascan_refuses_corrupt_upload_and_preserves_saved_metadata(client):
    request, calls, _, server = client
    assert request("/server/files/upload", upload(b";TIME:123\n" + JOB))[0] == 201
    name = "Cube 1.gcode"
    before = server.library.metadata(name)
    with server.library.connect() as db:
        db.execute("UPDATE jobs SET digest=?", (bytes(32),))
    assert request(SCAN, {"filename": name})[0] == 409
    assert server.library.metadata(name) == before and not calls


def test_metascan_preserves_selected_plate_artwork_and_flags(client):
    request, calls, _, server = client
    name = "job.3mf"
    archive = io.BytesIO()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Metadata/plate_2.gcode", JOB)
        z.writestr("Metadata/plate_2.png", png)
        z.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="2"/><object identify_id="11" name="Part" skipped="true"/></plate></config>',
        )
    assert request("/server/files/upload", upload(archive.getvalue(), name, plateindex=2))[0] == 201
    before = server.library.metadata(name)
    assert (
        before["plateindex"] == "2"
        and before["print_objects"][0]["skipped"]
        and before["thumbnails"]
    )
    assert request(SCAN, {"filename": name}) == (200, {"result": before})
    assert server.library.plate_png(before["uuid"]) == png and not calls


def test_metascan_requires_control_and_one_local_job(client):
    request, calls, _, server = client
    args = {"filename": "missing.gcode"}
    assert request(SCAN, args, key="bad")[0] == 401
    assert request(SCAN, args)[0] == 404
    for fields in ({}, dict(args, path="x"), {"filename": "../config"}, {"filename": ["one"]}):
        assert request(SCAN, fields)[0] == 400
    server.control = False
    assert request(SCAN, args)[0] == 403
    assert not calls


def test_metascan_cannot_apply_old_results_to_new_upload(client, monkeypatch, tmp_path):
    from unofficial.handover import job_library

    request, calls, _, server = client
    name = "test.gcode"
    assert request("/server/files/upload", upload(b";TIME:123\n" + JOB, name))[0] == 201
    original = job_library.inspect_job

    def replace(path):
        other = tmp_path / "replacement"
        other.write_bytes(b";TIME:321\n" + JOB)
        server.library.publish(name, other, "start", original(other))
        return original(path)

    monkeypatch.setattr(job_library, "inspect_job", replace)
    assert request(SCAN, {"filename": name})[0] == 409
    assert server.library.metadata(name)["estimated_time"] == 321 and not calls


ZIP = "/server/files/zip"


@pytest.mark.parametrize("rpc_mode", [True, False])
def test_stock_zip_collection_round_trip_and_removal(material_client, rpc_mode):
    request, calls, _, server = material_client
    for folder in ("pair", "pair/other"):
        assert request("/server/files/upload", upload(path=folder))[0] == 201
    params = {
        "items": ["gcodes/pair", "gcodes/pair/Cube 1.gcode", "config/filament-0.4.json"],
        "store_only": rpc_mode,
    }
    if rpc_mode:
        params["dest"] = "config/client.zip"
        result = request("/server/jsonrpc", rpc("server.files.zip", params))[1]["result"]
    else:
        result = request(ZIP, params)[1]["result"]
    item = result["destination"]
    assert result["action"] == "zip_files" and item["root"] == "config"
    name = item["path"]
    if rpc_mode:
        assert name == "client.zip"
    else:
        assert name.startswith("collection-") and name.endswith(".zip")
    assert name in [i["path"] for i in request("/server/files/list?root=config")[1]["result"]]
    path = "/server/files/config/" + name
    assert request(path, key="bad")[0] == 401
    code, data = request(path)
    assert code == 200 and len(data) == item["size"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == [
            "config/filament-0.4.json",
            "gcodes/pair/Cube 1.gcode",
        ]
        assert archive.read("gcodes/pair/Cube 1.gcode") == JOB
        assert json.loads(archive.read("config/filament-0.4.json")) == PRESETS
        assert all(
            m.compress_type == (zipfile.ZIP_STORED if rpc_mode else zipfile.ZIP_DEFLATED)
            for m in archive.infolist()
        )
    assert request(ZIP, dict(params, dest="config/" + name))[0] == 409
    assert request(path) == (200, data)
    if rpc_mode:
        result = request(
            "/server/jsonrpc", rpc("server.files.delete_file", {"path": "config/" + name})
        )[1]["result"]
    else:
        result = request(path, method="DELETE")[1]["result"]
    assert result["action"] == "delete_file"
    assert request(path)[0] == 404 and len(server.library.items(True)) == 2 and not calls


def test_zip_atomic_refusals_and_public_views_only(material_client):
    request, calls, _, server = material_client
    assert request("/server/files/upload", upload(name="part.gcode"))[0] == 201
    originals = request("/server/files/list?root=config")
    params = {"dest": "config/jobs.zip", "items": ["gcodes/part.gcode"]}
    for changes in (
        {"items": []},
        {"items": [1]},
        {"store_only": 1},
        {"items": ["gcodes/part.gcode", "config/jobs.sqlite3"]},
        {"dest": "config/../part.zip"},
        {"dest": "gcodes/job.gcode"},
        {"items": ["/etc"]},
        {"items": ["gcodes/../part.gcode"]},
        {"dest": "config/sub/job.zip"},
        {"items": ["config/jobs.zip"]},
    ):
        assert request(ZIP, dict(params, **changes))[0] in (400, 403, 404)
        assert request("/server/files/config/jobs.zip")[0] == 404
    assert request("/server/files/config/filament-0.4.json", method="DELETE")[0] == 404
    assert request("/server/files/list?root=config") == originals
    server.control = False
    assert request(ZIP, params)[0] == 403 and not calls


def test_zip_selects_printable_plate_and_rejects_colliding_members(client):
    request, calls, _, server = client
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Metadata/plate_2.gcode", JOB)
    assert (
        request("/server/files/upload", upload(source.getvalue(), "demo.3mf", plateindex=2))[0]
        == 201
    )
    args = {"items": ["gcodes"], "dest": "config/sample.zip"}
    assert request(ZIP, args)[0] == 200
    with zipfile.ZipFile(io.BytesIO(request("/server/files/config/sample.zip")[1])) as archive:
        assert archive.namelist() == ["gcodes/demo.3mf.gcode"]
        assert archive.read(archive.namelist()[0]) == JOB
    assert request("/server/files/upload", upload(name="demo.3mf.gcode"))[0] == 201
    before = set(os.listdir(server.inbox.name))
    assert request(ZIP, dict(args, dest="config/collision.zip"))[0] == 400
    assert set(os.listdir(server.inbox.name)) == before and not calls


def test_zip_integrity_failure_discards_partial_export(client):
    request, calls, _, server = client
    assert request("/server/files/upload", upload(name="a.gcode"))[0] == 201
    assert request("/server/files/upload", upload(name="b.gcode"))[0] == 201
    with server.library.connect() as db:
        db.execute("UPDATE jobs SET digest=? WHERE name='b.gcode'", (bytes(32),))
    before = set(os.listdir(server.inbox.name))
    args = {"items": "gcodes/a.gcode,gcodes/b.gcode", "dest": "config/check.zip"}
    assert request(ZIP, args)[0] == 409
    assert set(os.listdir(server.inbox.name)) == before and not calls
    assert request("/server/files/config/check.zip")[0] == 404


def test_stock_history_corrections_are_display_only(client):
    request, calls, status, server = client
    base = "/server/history/"
    assert request("/server/files/upload", upload(print="true"))[0] == 201
    stats = status["print_stats"]
    stats.update(
        filename="tmp0.gcode",
        state="printing",
        total_duration=10,
        print_duration=5,
        filament_used=12,
    )
    [entry] = request(base + "list")[1]["result"]["jobs"]
    uid = entry["job_id"]
    route = base + "update/one_job_id"
    changes = {
        "user": "O'Connor",
        "filename": "jobs/Prototype.gcode",
        "status": "cancelled",
        "start_time": 100,
        "end_time": 130,
        "total_duration": 30,
        "print_duration": 19,
        "filament_used": 18.5,
    }

    def payload(key, value):
        return {"job_id": uid, "update_fields": key, "update_value": str(value)}

    params = payload("user", changes["user"])
    assert request(route, params)[0] == 409
    stats["state"] = "complete"
    totals = request(base + "totals")[1]["result"]
    server.control = False
    assert request(route, params)[0] == 403
    server.control = True
    for key, value in changes.items():
        assert request(route, payload(key, value)) == (200, {"result": {"result": "success"}})
    [row] = request(base + "list?since=99&before=120")[1]["result"]["jobs"]
    assert all(row[k] == v for k, v in changes.items())
    assert not row["exists"] and row["metadata"] == entry["metadata"]
    assert server.history.label("tmp0.gcode") == "Cube 1.gcode"
    reopened = slicer.History(server.library, server.instance)
    assert reopened.jobs({"uid": uid}, single=True)["job"] == row
    with server.library.connect() as db:
        assert db.execute(
            "SELECT name,status,elapsed,filament FROM runs WHERE serial=?", (int(uid, 16),)
        ).fetchone() == ("Cube 1.gcode", "completed", 10, 12)
    assert request(base + "totals")[1]["result"] == totals and len(calls) == 1
    method = "server.history.update.one_job_id"
    assert request("/server/jsonrpc", rpc(method, payload("filename", "Cube 1.gcode")))[1][
        "result"
    ] == {"result": "success"}
    item = base + "job?uid=" + uid
    assert request(item)[1]["result"]["job"]["exists"]
    assert request(item, method="DELETE")[0] == 200
    assert request(route, params)[0] == 404
    with server.library.connect() as db:
        assert not db.execute("SELECT * FROM run_edits").fetchall()


def test_stock_history_refuses_bad_corrections(client):
    request, calls, status, _ = client
    status["print_stats"].update(
        state="complete", total_duration=10, print_duration=5, filament_used=12
    )
    [entry] = request("/server/history/list")[1]["result"]["jobs"]
    for field, value in (
        ("status", "in_progress"),
        ("filename", "../x.gcode"),
        ("instance_id", "other"),
        ("print_duration", "nan"),
        ("total_duration", 1),
        ("print_duration", 11),
        ("end_time", 10),
        ("filament_used", -1),
        ("start_time", True),
        ("user", "a\nb"),
        ("other", 1),
    ):
        assert (
            request(
                "/server/history/update/one_job_id",
                {"job_id": entry["job_id"], "update_fields": field, "update_value": value},
            )[0]
            == 400
        )
    assert request("/server/history/list")[1]["result"]["jobs"] == [entry]
    assert not calls


def test_qidi_config_routes_share_saved_preferences(client):
    request, calls, _, _ = client
    base = "/server/database/config/"
    url = base + "select?section=general&key=sound"

    def call(method, args=None):
        return request("/server/jsonrpc", rpc("server.database.config." + method, args))[1][
            "result"
        ]

    defaults = call("select_all")
    assert defaults["general.sound"] == "1" and defaults["general.language"] == "en_US"
    assert defaults["box.auto_read_rfid"] == "1" and defaults["ai.sensitivity"] == "HIGH"
    assert request(url, {})[1]["result"] == {
        "status": "error",
        "message": "Config item 'general.sound' not found",
    }
    assert request(url + "&default=0", {})[1]["result"] == {
        "status": "success",
        "result": {"general.sound": "0"},
    }
    sound = {"section": "general", "key": "sound"}
    assert (
        call("update", dict(sound, value="0"))
        == request(url, {})[1]["result"]
        == {"status": "success", "result": {"general.sound": "0"}}
    )
    batch = [
        {"section": "general", "key": "language", "value": "fr_FR"},
        {"section": "box", "key": "auto_read_rfid", "value": "0"},
    ]
    assert call("update_batch", {"items": batch}) == {
        "status": "success",
        "count": 2,
        "result": [{"general.language": "fr_FR"}, {"box.auto_read_rfid": "0"}],
    }
    assert request(base + "select_all", {})[1]["result"] == {
        **defaults,
        "general.language": "fr_FR",
        "box.auto_read_rfid": "0",
        "general.sound": "0",
    }
    assert call("select", sound)["result"] == {"general.sound": "0"}
    assert call("delete", sound) == {
        "status": "success",
        "message": "Config item 'general.sound' deleted successfully",
    }
    assert request(url, {})[1]["result"]["status"] == "error"
    assert (
        request(base + "delete?section=general", method="DELETE")[1]["result"]["status"]
        == "success"
    )
    assert call("select_all") == {**defaults, "box.auto_read_rfid": "0"}
    assert request("/server/database/list")[1]["result"]["namespaces"] == []
    assert not calls


def test_qidi_config_batch_atomic_private_and_read_only(client):
    request, calls, _, server = client
    base = "/server/database/config/"
    first = {"section": "general", "key": "sound", "value": "0"}
    for section, key in (
        ("user", "token"),
        ("mqtt", "account"),
        ("p2p", "peer"),
        ("general", "lan_mode"),
        ("general", "wlan"),
        ("unknown", "sound"),
    ):
        item = dict(first, section=section, key=key)
        assert request(base + "update", item)[0] == 403
        assert request(base + f"select?section={section}&key={key}", {})[0] == 403
        assert request(base + "update_batch", {"items": [first, item]})[0] == 403
    assert (
        request(base + "update_batch", {"items": [first, dict(first, value="invalid")]})[0] == 400
    )
    assert request(base + "select_all", {})[1]["result"]["general.sound"] == "1"
    assert request(base + "update_batch", {"items": [first]})[0] == 200
    server.control = False
    assert request(base + "update", dict(first, value="1"))[0] == 403
    assert request(base + "update_batch", {"items": [first]})[0] == 403
    assert request(base + "delete?section=general", method="DELETE")[0] == 403
    assert request(base + "select_all", {})[1]["result"]["general.sound"] == "0"
    assert (
        request("/server/jsonrpc", rpc("server.database.config.select_all"))[1]["result"][
            "general.sound"
        ]
        == "0"
    )
    assert (
        "error"
        in request("/server/jsonrpc", rpc("server.database.config.delete", {"section": "general"}))[
            1
        ]
    )
    assert not calls


def test_local_preference_backup_restore_delete_and_compaction(client):
    request, calls, status, _ = client
    status["print_stats"]["state"] = "standby"
    base = "/server/database/"
    item = {"namespace": "fluidd", "key": "uiSettings.layout", "value": ["camera", "printer"]}
    config = {"section": "general", "key": "language", "value": "fr_FR"}
    assert request(base + "item", item)[0] == 200
    assert request(base + "config/update", config)[0] == 200

    def call(action, **args):
        return request("/server/jsonrpc", rpc("server.database." + action, args))[1]["result"]

    name = "settings.db"
    path = call("post_backup", filename=name)["backup_path"]
    assert path == "backup/database/" + name
    assert request(base + "list")[1]["result"]["backups"] == [name]
    assert request(base + "item", dict(item, value="other"))[0] == 200
    assert request(base + "config/delete?section=general", method="DELETE")[0] == 200
    assert request("/server/files/upload", upload())[0] == 201
    restored = call("restore", filename=name)
    assert restored == {
        "restored_tables": ["fluidd", "client_config"],
        "restored_namespaces": ["fluidd"],
    }
    assert call("get_item", namespace="fluidd", key=item["key"]) == item
    assert call("config.select_all")["general.language"] == "fr_FR"
    result = call("compact")
    assert result["previous_size"] > 0 and result["new_size"] > 0
    assert request("/server/files/gcodes/Cube%201.gcode") == (200, JOB)
    assert request(base + "backup?filename=settings.db", method="DELETE")[1]["result"] == {
        "backup_path": path
    }
    assert request(base + "restore", {"filename": name})[0] == 404
    generated = request(base + "backup", {})[1]["result"]["backup_path"].split("/")[-1]
    assert generated.startswith("sqldb-backup-") and generated.endswith(".db")
    assert call("delete_backup", filename=generated)["backup_path"].endswith(generated)
    assert call("list") == {"namespaces": ["fluidd"], "backups": []}
    assert not calls


def test_preferences_backup_admission_and_capacity(client):
    request, calls, status, server = client
    base = "/server/database/"
    for action in ("backup", "restore", "compact"):
        assert request(base + action, {})[0] == 409
    status["print_stats"]["state"] = "standby"
    for filename in ("../foo.db", "/tmp/name", "a\\b.db", ".db", "", None, True, "a" * 100):
        assert request(base + "backup", {"filename": filename})[0] == 400
    server.control = False
    for action in ("backup", "restore", "compact"):
        assert request(base + action, {})[0] == 403
    assert request(base + "backup?filename=first.db", method="DELETE")[0] == 403
    server.control = True
    for i in range(16):
        assert request(base + "backup", {"filename": str(i) + ".db"})[0] == 200
    assert request(base + "backup", {"filename": "excess.db"})[0] == 409
    assert request(base + "backup", {"filename": "0.db"})[0] == 200
    assert request(base + "compact", {"path": "anything"})[0] == 400
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="Persistent storage requires POSIX ownership")
def test_settings_restore_persistent_atomic_and_bounded(client, tmp_path):
    root = tmp_path / "backups"
    root.mkdir(mode=0o700)
    base = "/server/database/"
    args = {"filename": "initial.db"}
    _, _, status, _ = client
    status["print_stats"]["state"] = "complete"
    key = {"namespace": "fluidd", "key": "language"}
    with slicer.Server(tmp_path, KEY, port=0, library=root, control=True) as server:
        server.invoke("POST", base + "backup", args)
        server.invoke("POST", base + "item", dict(key, value="de"))
    with slicer.Server(tmp_path, KEY, port=0, library=root, control=True) as server:
        assert server.invoke("GET", base + "list", {})["backups"] == ["initial.db"]
        assert not server.invoke("POST", base + "restore", args)["restored_namespaces"]
        assert not server.invoke("GET", base + "list", {})["namespaces"]
        server.invoke("POST", base + "item", dict(key, value="es"))
        with server.library.connect() as db:
            db.execute("UPDATE preference_backups SET payload='{}'")
        with pytest.raises(slicer.Failure) as exc:
            server.invoke("POST", base + "restore", args)
        assert exc.value.status == 409
        assert server.invoke("GET", base + "item", key)["value"] == "es"


def test_preferences_backup_rolls_back_a_failed_second_table_write(client):
    request, calls, status, server = client
    status["print_stats"]["state"] = "standby"
    base = "/server/database/"
    key = {"namespace": "fluidd", "key": "theme"}
    language = {"section": "general", "key": "language"}
    args = {"filename": "before.db"}
    for theme, locale in (("light", "en_US"), ("dark", "fr_FR")):
        assert request(base + "item", dict(key, value=theme))[0] == 200
        assert request(base + "config/update", dict(language, value=locale))[0] == 200
        if theme == "light":
            assert request(base + "backup", args)[0] == 200
    with server.library.connect() as db:
        db.execute(
            "CREATE TRIGGER fail_restore BEFORE INSERT ON client_config "
            "BEGIN SELECT RAISE(ABORT, 'write failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        server.invoke("POST", base + "restore", args)
    assert request(base + "item?namespace=fluidd&key=theme")[1]["result"]["value"] == "dark"
    assert request(base + "config/select_all", {})[1]["result"]["general.language"] == "fr_FR"
    assert not calls


def test_database_maintenance_over_live_websocket(client):
    from websockets.sync.client import connect

    request, calls, status, server = client
    status["print_stats"]["state"] = "standby"
    address = f"127.0.0.1:{server.server_port}"
    with connect(
        "ws://" + address + "/websocket",
        origin="http://" + address,
        proxy=None,
        additional_headers={"X-Api-Key": KEY},
        open_timeout=3,
        close_timeout=2,
    ) as ws:

        def call(action, params=None):
            ws.send(json.dumps(rpc("server.database." + action, params)))
            return json.loads(ws.recv(timeout=3))

        args = {"filename": "web.db"}
        assert call("post_backup", args)["result"]["backup_path"] == "backup/database/web.db"
        assert call("list")["result"]["backups"] == ["web.db"]
        assert call("post_backup", {"filename": 1})["error"]["code"] == -32602
        status["print_stats"]["state"] = "paused"
        assert call("restore", args)["error"]["code"] == 409
        status["print_stats"]["state"] = "complete"
        assert not call("restore", args)["result"]["restored_namespaces"]
        assert call("compact")["result"]["new_size"] > 0
        assert call("delete_backup", args)["result"]["backup_path"] == "backup/database/web.db"
    assert request("/server/database/list")[1]["result"]["backups"] == []
    assert not calls


def test_sensor_api_serves_only_valid_contiguous_klippy_readings(material_client):
    request, calls, status, server = material_client
    server.control = False
    status["heaters"] = {
        "available_sensors": ["extruder", "private"],
        "available_monitors": ["temperature_sensor chamber_guard"],
    }
    status["private"] = {"temperature": 50}
    status["temperature_sensor chamber_guard"] = {"temperature": None}
    status["extruder"] = {"temperature": 202.5, "power": 0.45, "target": 205}
    status["aht10 box1"] = {"temperature": 23.4, "humidity": 44.2}
    base = "/server/sensors/"

    def sample(t):
        server.temperatures.observe({"status": status, "eventtime": t})

    sample(51)
    status["aht10 box1"]["humidity"] = 40.5
    sample(52)
    assert "sensor" in request("/server/info")[1]["result"]["components"]
    names = request(base + "list")[1]["result"]["sensors"]
    assert set(names) == {"extruder", "box1_climate"}
    assert names["extruder"]["values"] == status["extruder"]
    assert names["box1_climate"]["values"] == status["aht10 box1"]
    args = {"sensor": "box1_climate", "extended": True}
    info = request("/server/jsonrpc", rpc("server.sensors.info", args))[1]["result"]
    assert info == request(base + "list?extended=true")[1]["result"]["sensors"]["box1_climate"]
    assert info["history_fields"] == [] and {v["name"] for v in info["parameter_info"]} == {
        "temperature",
        "humidity",
    }
    assert request(base + "info?sensor=extruder")[1]["result"] == names["extruder"]
    series = {"temperature": [23.4, 23.4], "humidity": [44.2, 40.5]}
    assert request(base + "measurements?sensor=box1_climate")[1]["result"] == {
        "box1_climate": series
    }
    assert request(base + "measurements")[1]["result"]["box1_climate"] == series
    assert request(base + "info?sensor=private")[0] == 400
    assert request(base + "list?extended=maybe")[0] == 400
    assert request(base + "measurements?extended=true")[0] == 400
    assert request(base + "list", key="bad")[0] == 401
    assert "box1_climate" not in request("/server/temperature_store")[1]["result"]
    status["aht10 box1"] = {"temperature": 0, "humidity": 0}
    sample(53)
    assert request(base + "measurements?sensor=box1_climate")[0] == 400
    status["aht10 box1"] = {"temperature": 25, "humidity": 41}
    sample(54)
    assert request(base + "measurements")[1]["result"]["box1_climate"]["humidity"] == [41]
    status["plus4_box box1"]["online"] = False
    sample(55)
    assert "box1_climate" not in request(base + "list")[1]["result"]["sensors"]
    assert not calls


def test_sensor_value_events_over_authenticated_websocket(client):
    from websockets.sync.client import connect

    _, calls, status, server = client
    status["heaters"] = {"available_sensors": ["extruder", "heater_bed"]}
    status["heater_bed"] = {"temperature": 45}
    status["extruder"] = {"temperature": 199}

    def sample(t):
        server.temperatures.observe({"eventtime": t, "status": status})

    sample(50)
    address = f"127.0.0.1:{server.server_port}"
    with connect(
        "ws://" + address + "/websocket",
        origin="http://" + address,
        proxy=None,
        additional_headers={"X-Api-Key": KEY},
        open_timeout=3,
        close_timeout=2,
    ) as ws:
        ws.send(json.dumps(rpc("server.sensors.list")))
        assert set(json.loads(ws.recv(timeout=3))["result"]["sensors"]) == {
            "extruder",
            "heater_bed",
        }
        sample(51)
        with pytest.raises(TimeoutError):
            ws.recv(timeout=0.65)
        status["extruder"]["temperature"] = 201
        sample(52)
        assert json.loads(ws.recv(timeout=3)) == {
            "jsonrpc": "2.0",
            "method": "notify_sensor_update",
            "params": [{"extruder": {"temperature": 201}}],
        }
    assert not calls


def test_sensor_measurements_restart_all_parameters_after_null_monitor(client):
    request, _, status, server = client
    chamber = "temperature_sensor chamber_guard"
    status["heaters"] = {"available_monitors": [chamber]}
    for i, value in enumerate((22, None, 24, 25)):
        status[chamber] = {"temperature": value, "target": 50 + i}
        server.temperatures.observe({"status": status, "eventtime": 50 + i})
    assert request("/server/sensors/measurements")[1]["result"] == {
        chamber: {"temperature": [24, 25], "target": [52, 53]}
    }
    assert request("/server/temperature_store?include_monitors=true")[1]["result"][chamber][
        "temperatures"
    ] == [22, None, 24, 25]


def test_saved_webcam_views_and_live_notifications(client):
    from websockets.sync.client import connect

    from unofficial.handover import camera

    request, calls, _, server = client
    device = camera.Camera(lambda stop: iter([]))
    server.camera = device
    server.resources.callback(device.close)
    base = "/server/webcams/"
    args = {
        "name": "Face",
        "stream_url": camera.INFO["stream_url"],
        "rotation": 90,
        "flip_horizontal": True,
    }
    address = f"127.0.0.1:{server.server_port}"
    with connect(
        "ws://" + address + "/websocket",
        origin="http://" + address,
        proxy=None,
        additional_headers={"X-Api-Key": KEY},
        open_timeout=3,
        close_timeout=2,
    ) as ws:
        ws.send(json.dumps(rpc("server.webcams.post_item", args)))
        item = json.loads(ws.recv(timeout=3))["result"]["webcam"]
        assert item["source"] == "database" and item["rotation"] == 90 and item["flip_horizontal"]
        assert item["uid"] != camera.INFO["uid"]

        def notice():
            msg = json.loads(ws.recv(timeout=3))
            assert msg["method"] == "notify_webcams_changed"
            assert msg["params"] == [request(base + "list")[1]["result"]]
            return msg["params"][0]["webcams"]

        assert notice() == [camera.INFO, item]
        assert request(base + "item?name=Face")[1]["result"]["webcam"] == item
        update = {"uid": item["uid"], "name": "Desk", "rotation": 180, "enabled": False}
        edited = request(base + "item", update)[1]["result"]["webcam"]
        assert edited == dict(item, **update) and notice() == [camera.INFO, edited]
        assert request(base + "item?name=Face")[0] == 404
        assert request(base + "test", {"uid": item["uid"]})[1]["result"]["name"] == "Desk"
        server.control = False
        assert request(base + "item?name=Desk", method="DELETE")[0] == 403
        assert request(base + "item", args)[0] == 403
        server.control = True
        ws.send(json.dumps(rpc("server.webcams.delete_item", {"uid": item["uid"]})))
        assert json.loads(ws.recv(timeout=3))["result"]["webcam"] == edited
        assert notice() == [camera.INFO]
    assert not calls


def test_config_camera_is_fixed_and_saved_views_are_local(client):
    from unofficial.handover import camera

    request, calls, _, server = client
    device = camera.Camera(lambda stop: iter([]))
    server.camera = device
    server.resources.callback(device.close)
    path = "/server/webcams/item"
    assert request(path + "?name=Plus4", method="DELETE")[0] == 403
    assert request(path, {"uid": camera.INFO["uid"], "rotation": 90})[0] == 403
    base = {"name": "Local", "stream_url": camera.INFO["stream_url"]}
    for fields in (
        {"stream_url": "http://example.invalid/stream"},
        {"snapshot_url": "file:///unknown"},
        {"name": "Plus4"},
        {"service": "webrtc"},
        {"rotation": 45},
        {"enabled": 1},
        {"target_fps": 10000},
        {"extra_data": {"source": "Other"}},
        {"uid": "unknown"},
        {"location": "<script>"},
        {"name": "../remote"},
    ):
        assert request(path, dict(base, **fields))[0] >= 400
    assert request("/server/webcams/list")[1]["result"]["webcams"] == [camera.INFO]
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="Persistent storage requires POSIX ownership")
def test_saved_webcam_settings_persist_but_never_enable_capture(client, tmp_path):
    from unofficial.handover import camera

    folder = tmp_path / "saved"
    folder.mkdir(mode=0o700)
    path = "/server/webcams/"
    with slicer.Server(
        tmp_path, KEY, port=0, library=folder, control=True, camera_source="mjpeg"
    ) as server:
        saved = server.invoke(
            "POST",
            path + "item",
            {"name": "Mirror", "stream_url": camera.INFO["stream_url"], "flip_vertical": True},
        )
    with slicer.Server(tmp_path, KEY, port=0, library=folder) as server:
        assert server.invoke("GET", path + "list", {}) == {"webcams": []}
    with slicer.Server(tmp_path, KEY, port=0, library=folder, camera_source="mjpeg") as server:
        assert server.invoke("GET", path + "item", {"name": "Mirror"}) == saved


def test_dashboard_network_opt_in_http_rpc_and_live(client, monkeypatch):
    request, _, _, server = client
    dash = slicer.dashboard
    device = {
        "ifname": "wlan0",
        "operstate": "UP",
        "link_type": "ether",
        "address": "02:00:00:00:00:01",
        "addr_info": [
            {"family": "inet", "local": "192.0.2.7", "scope": "global"},
            {"family": "inet6", "local": "fe80::b", "scope": "link"},
        ],
    }
    other = dict(device, ifname="other", address="02:00:00:00:00:02")
    calls = []

    def probe(*args, **kwargs):
        calls.append(args)
        return json.dumps([device, other])

    monkeypatch.setattr(dash, "ip_snapshot", probe)

    def info():
        status, body = request("/machine/system_info")
        assert status == 200
        return body["result"]["system_info"]["network"]

    assert info() == {} and not calls
    host = server.host = dash.Host(["wlan0"])
    fields = {
        "mac_address": device["address"],
        "ip_addresses": [
            {"family": "ipv4", "address": "192.0.2.7", "is_link_local": False},
            {"family": "ipv6", "address": "fe80::b", "is_link_local": True},
        ],
    }
    assert info() == {"wlan0": fields}
    device["operstate"] = "DOWN"
    assert request("/server/jsonrpc", rpc("machine.system_info"))[1]["result"]["system_info"][
        "network"
    ] == {"wlan0": fields}
    assert len(calls) == 1
    host.network_due = 0
    assert info() == {}
    traffic = "wlan0: 100 4 1 2 0 0 0 0 200 5 3 4 0 0 0 0"
    fixture = {"/proc/net/dev": traffic + "\n" + traffic.replace("wlan0", "other")}
    monkeypatch.setattr(dash, "read", lambda name: fixture.get(name, ""))
    host.observe()
    session = slicer.bridge_rpc.Session(server, live=True)
    assert session.call("machine.proc_stats", {})["network"] == {
        "wlan0": {
            "rx_bytes": 100,
            "rx_packets": 4,
            "rx_errs": 1,
            "rx_drop": 2,
            "tx_bytes": 200,
            "tx_packets": 5,
            "tx_errs": 3,
            "tx_drop": 4,
            "bandwidth": 0.0,
        }
    }
    fixture["/proc/net/dev"] = traffic.replace("100", "130").replace("200", "250")
    host.last -= 2
    before = host.last
    host.observe()
    result = session.stats_update()["params"][0]["network"]
    assert result["wlan0"]["bandwidth"] == round(80 / (host.last - before), 2)
    fixture["/proc/net/dev"] = traffic
    host.last -= 1
    host.observe()
    assert session.stats_update()["params"][0]["network"]["wlan0"]["bandwidth"] == 0.0


@pytest.mark.parametrize("bad", ["", "../wlan0", "eth0:", "*", "-j", "a" * 16, "wlan 0"])
def test_network_reporting_expects_exact_interfaces(bad):
    with pytest.raises(ValueError):
        slicer.dashboard.Host([bad])


@pytest.mark.parametrize("fault", ["missing", "timeout", "invalid", "empty"])
def test_interface_lookup_failure_forgets_previous_addresses(monkeypatch, fault):
    dash = slicer.dashboard
    host = dash.Host(["wlan0"])
    host.network = {"wlan0": {"mac_address": "02:00:00:00:00:01"}}
    monkeypatch.setattr(
        dash.shutil, "which", lambda *a, **kw: None if fault == "missing" else "/sbin/ip"
    )

    def output(cmd, **kw):
        assert cmd == ["/sbin/ip", "-json", "-det", "address"] and kw["timeout"] == 1
        if fault == "timeout":
            raise dash.subprocess.TimeoutExpired(cmd, 1)
        return b"{" if fault == "invalid" else b"[]"

    monkeypatch.setattr(dash.subprocess, "check_output", output)
    assert host.system_info()["system_info"]["network"] == {}


def test_network_partial_and_malformed_samples(monkeypatch):
    dash = slicer.dashboard
    entries = [
        {"family": "inet6", "local": "192.0.2.1"},
        {"family": "inet6", "local": "fe80::1%eth0"},
        {"family": "inet", "local": "bad"},
        None,
        {"local": "192.0.2.3"},
    ]
    device = {
        "ifname": "eth0",
        "link_type": "ether",
        "operstate": "UP",
        "address": "02:00:00:00:00:01",
        "addr_info": entries,
    }
    monkeypatch.setattr(
        dash,
        "ip_snapshot",
        lambda: json.dumps([device, None, {"ifname": []}, {"ifname": "eth0", "operstate": "DOWN"}]),
    )
    assert not dash.links({"eth0"})
    monkeypatch.setattr(dash, "read", lambda p: "eth0: 100 20 30\neth0: bad " + "0 " * 15)
    assert not dash.traffic({"eth0"}, {}, 1)


def test_announcements_follow_native_faults_without_exposing_jobs(client):
    request, calls, status, server = client
    live = slicer.bridge_rpc.Session(server, live=True)
    guest = slicer.bridge_rpc.Session(server, live=True, authorized=False)
    for s in (live, guest):
        server.events.connect(s)
    assert "announcements" in request("/server/info")[1]["result"]["components"]
    assert live.call("server.announcements.feeds", {}) == {"feeds": ["plus4"]}
    assert live.call("server.announcements.list", {}) == {"entries": [], "feeds": ["plus4"]}
    status["plus4_handover"]["colour"] = {
        "phase": "fault",
        "fault_id": "sensitive",
        "reason": "private",
    }
    result = live.call("server.announcements.update", {"subscriptions": ["plus4"]})
    # A periodic observation can win the race with an explicit refresh.
    assert type(result["modified"]) is bool
    [entry] = result["entries"]
    assert entry["source"] == "internal" and entry["feed"] == "plus4" and not entry["dismissed"]
    assert "private" not in str(entry) and "sensitive" not in str(entry)
    assert entry["title"] == "Box service stopped"
    assert server.events.pending(live) == [
        {"jsonrpc": "2.0", "method": "notify_announcement_update", "params": [{"entries": [entry]}]}
    ]
    ident = {"entry_id": entry["entry_id"]}
    url = "/server/announcements/"
    assert request(url + "dismiss", dict(ident, wake_time=30)) == (200, {"result": ident})
    assert live.call("server.announcements.dismiss", ident) == ident
    assert request(url + "list?include_dismissed=false")[1]["result"]["entries"] == []
    [notice] = server.events.pending(live)
    assert notice["method"] == "notify_announcement_dismissed" and notice["params"] == [ident]
    [row] = live.call("server.announcements.list", {})["entries"]
    assert row["dismiss_wake"] == row["date_dismissed"] + 30
    server.announcements.wake(row["dismiss_wake"])
    [notice] = server.events.pending(live)
    assert notice["method"] == "notify_announcement_wake" and notice["params"] == [ident]
    assert live.call("server.announcements.list", {"include_dismissed": False})["entries"] == [
        entry
    ]
    assert request(url + "update", {})[1]["result"]["modified"] is False
    status["plus4_handover"]["colour"] = None
    status["plus4_run_log"] = {
        "version": 1,
        "storage": "ready",
        "recent": [["a" * 32, "tmpabcde123.gcode", "interrupted", 1720000000, 15, 10, 22]],
    }
    result = request(url + "update", {})[1]["result"]
    [interrupted] = result["entries"]
    assert interrupted["title"] == "Print interrupted" and "tmpabcde123" not in str(result)
    assert request(url + "dismiss", ident)[0] == 404
    status["plus4_run_log"]["recent"] = []
    assert request(url + "update", {})[1]["result"]["entries"] == []
    assert not calls and not server.events.pending(guest)


def test_announcements_refuse_invalid_requests_and_read_only_writes(client):
    request, calls, _status, server = client
    url = "/server/announcements/"
    assert request(url + "feed", {"name": "updates"})[0] == 403
    assert request(url + "feed?name=updates", method="DELETE")[0] == 403
    for bad in (True, 0, 1.5, -1, "3.2", 10**14):
        assert request(url + "dismiss", {"entry_id": "a", "wake_time": bad})[0] == 400
    assert request(url + "list?include_dismissed=maybe")[0] == 400
    assert request(url + "update", {"subscriptions": ["http://invalid"]})[0] == 400
    server.control = False
    assert request(url + "list")[0] == 200
    assert request(url + "dismiss", {"entry_id": "a"})[0] == 403
    assert request(url + "update", {})[0] == 403
    assert not calls


def test_announcements_wake_only_for_the_same_incident():
    events = slicer.bridge_rpc.Notifications()
    announcements = slicer.Announcements(events)

    def observe(stamp, key):
        status = {
            "plus4_handover": {"colour": {"phase": "fault", "fault_id": key}},
            "plus4_run_log": {"storage": "fault", "recent": [["invalid"]]},
        }
        return announcements.observe({"eventtime": stamp, "status": status})

    assert observe(2, "first")
    [storage] = [
        row for row in announcements.entries() if row["title"] == "Print history unavailable"
    ]
    [box] = [row for row in announcements.entries() if row["title"] == "Box service stopped"]
    announcements.dismiss({"entry_id": box["entry_id"], "wake_time": 1})
    announcements.dismiss({"entry_id": storage["entry_id"]})
    assert not announcements.entries(False)
    assert not observe(3, "first") and not observe(1, "other")
    assert observe(4, "replacement")
    [replacement] = announcements.entries(False)
    assert replacement["title"] == box["title"] and replacement["entry_id"] != box["entry_id"]
    announcements.dismiss({"entry_id": replacement["entry_id"]})
    announcements.wake(replacement["date"] + 3600)
    assert not announcements.entries(False)


@pytest.mark.parametrize(
    ("filename", "duration", "expected"),
    [("a", 10, "resumed"), ("b", 10, "started"), ("a", 9, "started"), ("a", 0, "started")],
)
def test_notifier_observes_transitions_without_replaying_initial_job(
    monkeypatch, filename, duration, expected
):
    from unofficial.handover import notifier

    monkeypatch.setattr(
        notifier.mqtt_report,
        "private_json",
        lambda _: {"url": "jsons://localhost", "events": ["*"]},
    )

    def sample(n, state, job="a", seconds=9):
        return {
            "eventtime": n,
            "status": {"print_stats": {"state": state, "filename": job, "total_duration": seconds}},
        }

    messages = notifier.Notifier(None, sample(1, "printing"))
    messages.observe(sample(2, "printing"))
    messages.observe(sample(3, "paused"))
    messages.observe(sample(2, "error"))
    messages.observe(sample(4, "printing", filename, duration))
    messages.observe(sample(5, "complete"))
    messages.observe(sample(6, "standby"))
    messages.observe(sample(7, "printing"))
    messages.observe(sample(8, "cancelled"))
    messages.observe(sample(9, "error"))
    assert [messages.pending.get_nowait()[1] for _ in range(6)] == [
        "paused",
        expected,
        "complete",
        "started",
        "cancelled",
        "error",
    ]
    assert messages.pending.empty()


@pytest.mark.parametrize(
    "change",
    [
        {"url": "json://localhost"},
        {"url": "jsons://user:pass@host"},
        {"url": "jsons://host/../file"},
        {"url": "jsons://host/notify?verify=no"},
        {"events": []},
        {"events": ["*", "error"]},
        {"events": ["idle"]},
        {"events": ["paused", "paused"]},
        {"attach": "/tmp/private"},
    ],
)
def test_notifier_rejects_invalid_profile(monkeypatch, change):
    from unofficial.handover import notifier

    monkeypatch.setattr(
        notifier.mqtt_report,
        "private_json",
        lambda _: dict({"url": "jsons://localhost", "events": ["*"]}, **change),
    )
    with pytest.raises(ValueError):
        notifier.Notifier(None, {})


def test_notifier_routes_require_auth_even_while_disabled(client):
    request, calls, _, _ = client
    path = "/server/notifiers/list"
    assert request(path, key="wrong")[0] == 401
    assert request(path) == (200, {"result": {"notifiers": []}})
    assert request("/server/jsonrpc", rpc("server.notifiers.list", {}))[1]["result"] == {
        "notifiers": []
    }
    assert not calls


def test_notifier_queue_stays_bounded_and_drops_expired_events(monkeypatch):
    from unofficial.handover import notifier

    monkeypatch.setattr(
        notifier.mqtt_report,
        "private_json",
        lambda _: {"url": "jsons://localhost", "events": ["complete"]},
    )

    def sample(n, state):
        return {"eventtime": n, "status": {"print_stats": {"state": state}}}

    messages = notifier.Notifier(None, sample(1, "standby"))
    for n in range(2, 42, 2):
        messages.observe(sample(n, "printing"))
        messages.observe(sample(n + 1, "complete"))
    assert messages.pending.qsize() == 8
    assert all(messages.pending.get_nowait()[1] == "complete" for _ in range(8))
    stop = threading.Event()
    posted = []

    def post(event):
        posted.append(event)
        stop.set()
        raise OSError("delivery unavailable")

    monkeypatch.setattr(messages, "post", post)
    messages.pending.put_nowait((notifier.time.monotonic() - 60, "paused"))
    messages.pending.put_nowait((notifier.time.monotonic(), "complete"))
    messages.run(stop)
    assert posted == ["complete"]


@pytest.mark.parametrize("name", ["klippy", "moonraker"])
def test_fluidd_system_log_download_is_filtered_and_single_use(client, name):
    request, calls, status, server = client
    path = f"/server/files/{name}.log"
    assert request(path, key="wrong")[0] == 401
    assert request(path + "?date=invalid")[0] == 400
    assert request(path + "?path=/private/path")[0] == 400
    ticket = request("/access/oneshot_token")[1]["result"]
    target = path + "?date=1700000000000&token=" + ticket
    status["print_stats"].update(state="paused", message="private.gcode")
    status["webhooks"]["state_message"] = "private error"
    status["plus4_handover"]["colour"] = {"phase": "fault", "fault_id": "private"}
    server.logs.observe(server, status)
    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        conn.request("GET", target)
        reply = conn.getresponse()
        assert reply.status == 200
        assert reply.getheader("Content-Disposition") == f'attachment; filename="{name}.log"'
        assert reply.getheader("Cache-Control") == "no-store"
        text = reply.read().decode("ascii")
    finally:
        conn.close()
    assert "filtered" in text and "private" not in text and KEY not in text
    if name == "klippy":
        assert "print=printing" in text and "print=paused" in text and "box_fault=yes" in text
    else:
        assert "mqtt=disabled" in text and "service=ready" in text and "history=unknown" in text
    assert request(target)[0] == 401
    assert request(path)[0] == 200
    assert request("/server/files/other.log")[0] != 200
    assert request(path, method="DELETE")[0] != 200
    assert not calls


def test_service_log_caps_changes_and_records_loss_without_raw_details(client):
    _, _, status, server = client
    for n in range(600):
        status["print_stats"]["state"] = "paused" if n % 2 else "printing"
        server.logs.observe(server, status)
    server.logs.observe(server, None)
    server.logs.observe(server, None)
    status["print_stats"]["state"] = "private\nunsafe"
    server.logs.observe(server, status)
    klippy = server.logs.read("klippy")
    assert (
        len(klippy.splitlines()) == 257 and b"private" not in klippy and b"print=unknown" in klippy
    )
    assert server.logs.read("moonraker").count(b"service=disconnected") == 1


def test_read_model_configuration_snapshot(client, tmp_path):
    request, calls, _, server = client
    path = "/server/mqtt/model_config"
    assert request(path) == (200, {"result": {"error": "model_config directory not found"}})
    first = tmp_path / "Plus4.json"
    second = tmp_path / "Profile-0.4.json"
    first.write_text('{"model":"Plus4","nozzle":[0.4]}')
    second.write_text('["basic",2]')
    (tmp_path / "private.json").write_text('{"private":"not shared"}')
    expected = {"Plus4": {"model": "Plus4", "nozzle": [0.4]}, "Profile-0.4": ["basic", 2]}
    with slicer.Server(tmp_path, KEY, port=0, model_config=[first, second]) as source:
        assert not source.control
        second.write_text('{"replaced":true}')
        assert source.invoke("GET", path, {}) == expected
        server.model_config = source.model_config
    assert request(path, key="bad")[0] == 401
    assert request(path + "?path=private.json")[0] == 400
    assert request(path, {})[0] >= 400
    assert request(path) == (200, {"result": expected})
    rpc = {"jsonrpc": "2.0", "method": "server.mqtt.model_config", "id": 7}
    assert request("/server/jsonrpc", rpc) == (200, {"jsonrpc": "2.0", "id": 7, "result": expected})
    assert slicer.bridge_rpc.Session(server, live=True).call(rpc["method"], {}) == expected
    assert not calls


@pytest.mark.parametrize(
    "issue",
    [
        "symlink",
        "huge",
        "duplicate",
        "extension",
        "keys",
        "nonfinite",
        "error",
        "malformed",
        "depth",
        "escape",
        "many",
    ],
)
def test_model_config_refuses_invalid_snapshot(tmp_path, issue):
    path = tmp_path / "Fixture.json"
    path.write_text("{}")
    paths = [path]
    if issue == "symlink":
        if os.name != "posix":
            pytest.skip("requires symlinks")
        link = tmp_path / "linked.json"
        link.symlink_to(path)
        paths = [link]
    if issue == "huge":
        path.write_text(" " * 262145 + "{}")
    if issue == "duplicate":
        paths.append(path)
    if issue == "extension":
        paths = [path.rename(tmp_path / "notes.txt")]
    if issue == "keys":
        path.write_text('{"k":0,"k":1}')
    if issue == "nonfinite":
        path.write_text("[1e999]")
    if issue == "error":
        paths = [path.rename(tmp_path / "error.json")]
    if issue == "malformed":
        path.write_text("{")
    if issue == "depth":
        path.write_text("[" * 1250 + "]" * 1250)
    if issue == "escape":
        path.write_text('["' + chr(92) + 'ud800"]')
    if issue == "many":
        paths *= 33
    with pytest.raises(ValueError, match="model config"):
        slicer.dashboard.model_config(paths)


@pytest.mark.parametrize("option", ["mqtt_profile", "device_report_profile", "notifier_profile"])
def test_blocks_model_config_alias_of_a_private_profile(tmp_path, option):
    secret = tmp_path / "private.json"
    secret.write_text('{"token":"fixture"}')
    other = tmp_path / "broker.json"
    other.write_text("{}")
    alias = secret
    if os.name == "posix":
        alias = tmp_path / "Public.json"
        os.link(secret, alias)
    options = {"mqtt_profile": other, option: secret}
    with pytest.raises(ValueError, match="model config"):
        slicer.Server(tmp_path, KEY, port=0, model_config=[alias], **options)


def test_studio_desktop_live_config_tracks_updates_and_reset(client):
    from websockets.sync.client import connect

    request, calls, status, server = client
    status["configfile"] = {"settings": {"extruder": {"nozzle_diameter": 0.6, "private": "secret"}}}
    server.snapshot()
    with server.library.connect() as db:
        db.execute("INSERT INTO client_config VALUES('user.token','secret')")
    url = f"ws://127.0.0.1:{server.server_port}/websocket"
    with connect(url, proxy=None) as ws:
        args = {
            "client_name": "QIDIStudio",
            "type": "desktop",
            "url": "https://example.org",
            "version": "1",
        }
        ws.send(json.dumps(rpc("server.connection.identify", args)))
        assert json.loads(ws.recv(timeout=3))["error"]["code"] == 401
        ws.send(json.dumps(rpc("server.connection.identify", dict(args, api_key=KEY))))
        assert "connection_id" in json.loads(ws.recv(timeout=3))["result"]

        stale = {
            "PLUS4-INTERRUPTED",
            "PLUS4-BOX",
            "PLUS4-CLIMATE",
            "PLUS4-STORAGE",
            "PLUS4-PANEL",
            "PLUS4-PRINT",
            "PLUS4-PREPARATION",
        }
        while stale:
            initial = json.loads(ws.recv(timeout=4))
            assert initial["method"] == "notify_agent_event"
            detail = initial["params"][0]["data"]
            assert detail["event"] == "remove"
            stale.remove(detail["results"]["error_code"])

        def check(expected):
            for _ in range(4):
                notice = json.loads(ws.recv(timeout=4))
                assert notice["method"] == "notify_proc_stat_update"
                sample = notice["params"][0]
                assert "secret" not in json.dumps(sample)
                assert sample["timelapse"]["enabled"] is False
                values = sample["config_items"]
                assert values["nozzle.diameter"] == "0.6"
                if values["printing.polar_cooler"] == expected:
                    return
            pytest.fail("No matching live client preference")

        check("1")
        base = "/server/database/config/"
        key = {"section": "printing", "key": "polar_cooler"}
        assert request(base + "update", dict(key, value=0))[0] == 200
        check("0")
        assert request(base + "delete?section=printing&key=polar_cooler", method="DELETE")[0] == 200
        check("1")
    assert not calls


@pytest.mark.parametrize("failure", ["Cancelled", "Download failed", None])
def test_studio_transfer_notification_on_authenticated_socket(client, failure):
    from websockets.sync.client import connect

    _, _, _, server = client
    url = f"ws://127.0.0.1:{server.server_port}/websocket"
    with connect(url, additional_headers={"X-Api-Key": KEY}, proxy=None) as ws:
        ws.send(json.dumps(rpc("server.websocket.id")))
        assert "websocket_id" in json.loads(ws.recv(timeout=3))["result"]
        transfer = {
            "filename": "private.gcode",
            "uid": "job-1",
            "jobState": "downloading",
            "progress": "downloading_25%",
        }
        done = dict(transfer, jobState="started", progress="downloading_100%")
        expected = {"jobState": "started", "progress": "100%"}
        if failure:
            done = dict(transfer, jobState="failed", failCause=failure)
            expected = {"jobState": "ERROR", "progress": failure, "failCause": failure}
        for item in (transfer, done):
            server.events.publish("notify_slice_download_print", item)
        for item, summary in (
            (transfer, {"jobState": "downloading", "progress": "25%"}),
            (done, expected),
        ):
            event = json.loads(ws.recv(timeout=3))
            assert event["method"] == "notify_slice_download_print" and event["params"] == [item]
            assert json.loads(ws.recv(timeout=3)) == {
                "jsonrpc": "2.0",
                "method": "notify_cloud_job_state",
                "params": [{"data": summary}],
            }


def test_studio_incidents_follow_monitor_over_authenticated_socket(client):
    import time

    from websockets.sync.client import connect

    _, calls, status, server = client
    with connect(f"ws://127.0.0.1:{server.server_port}/websocket", proxy=None) as ws:
        args = {
            "client_name": "QIDIStudio",
            "type": "desktop",
            "url": "https://example.org",
            "version": "1",
            "api_key": KEY,
        }
        ws.send(json.dumps(rpc("server.connection.identify", args)))
        assert "connection_id" in json.loads(ws.recv(timeout=4))["result"]

        def wait_for(code, event):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                frame = json.loads(ws.recv(timeout=4))
                if frame.get("method") != "notify_agent_event":
                    continue
                detail = frame["params"][0]["data"]
                row = detail["results"]
                assert "private" not in json.dumps(detail)
                if row["error_code"] == code and detail["event"] == event:
                    return row
            pytest.fail("Missing desktop incident update")

        wait_for("PLUS4-PREPARATION", "remove")
        service = status["plus4_handover"]
        service.update(
            preparation={"phase": "fault", "step": "mesh"}, preparation_fault_id="private"
        )
        row = wait_for("PLUS4-PREPARATION", "update")
        assert row["prossess_message"].startswith("Bed mesh stopped.")
        service["preparation_fault_id"] = "private-2"
        assert wait_for("PLUS4-PREPARATION", "update") == row
        service["preparation"] = {"phase": "complete"}
        wait_for("PLUS4-PREPARATION", "remove")
        service["panel"] = "fault"
        assert wait_for("PLUS4-PANEL", "update")["error_message"] == "Touchscreen disconnected"
        service["panel"] = "connected"
        wait_for("PLUS4-PANEL", "remove")
    assert not calls


def test_studio_incidents_reconcile_on_connect_change_and_clear(client):
    _, calls, status, server = client

    def desktop():
        stream = slicer.bridge_rpc.Session(server, live=True)
        server.events.connect(stream)
        stream.call(
            "server.connection.identify",
            {
                "type": "desktop",
                "client_name": "QIDIStudio",
                "version": "1",
                "url": "https://example.org",
            },
        )
        return stream

    def changes(session):
        result = {}
        for notice in session.notifications():
            if notice["method"] != "notify_agent_event":
                continue
            [detail] = notice["params"]
            assert detail["event"] == "error" and detail["agent"] == "plus4"
            data = detail["data"]
            row = data["results"]
            assert type(row["error_type"]) is int and row["error_type"] > 0
            assert type(row["error_weight"]) is int and row["error_popup"] is False
            assert row["error_message"] and row["prossess_message"]
            assert "sensitive" not in json.dumps(row) and "tmpabcde" not in json.dumps(row)
            result[row["error_code"]] = data["event"]
        return result

    other = slicer.bridge_rpc.Session(server, live=True)
    server.events.connect(other)
    status["plus4_handover"]["colour"] = {"phase": "fault", "fault_id": "sensitive"}
    [box] = other.call("server.announcements.update", {})["entries"]
    stream = desktop()
    assert changes(stream) == {
        "PLUS4-BOX": "update",
        "PLUS4-PREPARATION": "remove",
        "PLUS4-PANEL": "remove",
        "PLUS4-PRINT": "remove",
        "PLUS4-CLIMATE": "remove",
        "PLUS4-STORAGE": "remove",
        "PLUS4-INTERRUPTED": "remove",
    }
    assert not changes(stream) and not changes(other)
    stream.call("server.announcements.dismiss", {"entry_id": box["entry_id"]})
    assert not changes(stream)
    status["plus4_handover"]["colour"] = None
    status["plus4_run_log"] = {
        "version": 1,
        "storage": "fault",
        "recent": [["a" * 32, "tmpabcde123.gcode", "interrupted", 1720000000, 15, 10, 22]],
    }
    stream.call("server.announcements.update", {})
    assert changes(stream) == {
        "PLUS4-BOX": "remove",
        "PLUS4-STORAGE": "update",
        "PLUS4-INTERRUPTED": "update",
    }
    assert changes(desktop())["PLUS4-BOX"] == "remove"
    status["plus4_run_log"] = {"storage": "ready", "recent": []}
    stream.call("server.announcements.update", {})
    assert changes(stream) == {"PLUS4-STORAGE": "remove", "PLUS4-INTERRUPTED": "remove"}
    health = {"air": "ok", "a": "pending", "b": "ok"}
    status["plus4_handover"]["box_environment"] = {"sensors": health}
    assert stream.call("server.announcements.update", {})["entries"] == []
    health["a"] = "stale"
    [notice] = stream.call("server.announcements.update", {})["entries"]
    assert notice["title"] == "Box sensor unavailable"
    assert changes(stream) == {"PLUS4-CLIMATE": "update"}
    assert changes(desktop())["PLUS4-CLIMATE"] == "update"
    stream.call("server.announcements.dismiss", {"entry_id": notice["entry_id"]})
    assert not changes(stream)
    health.update(a="ok", air="invalid")
    [replacement] = stream.call("server.announcements.update", {})["entries"]
    assert replacement["entry_id"] != notice["entry_id"]
    assert changes(stream) == {"PLUS4-CLIMATE": "update"}
    health["air"] = "ok"
    assert not stream.call("server.announcements.update", {})["entries"]
    assert changes(stream) == {"PLUS4-CLIMATE": "remove"}
    service = status["plus4_handover"]
    service.update(
        panel="fault",
        preparation={"phase": "fault", "step": "mesh"},
        preparation_fault_id="sensitive",
        colour={
            "phase": "fault",
            "fault_phase": "purging",
            "fault_slot": "slot1",
            "fault_id": "sensitive",
        },
    )
    notices = stream.call("server.announcements.update", {})["entries"]
    assert len(notices) == 3 and "sensitive" not in str(notices)
    assert any("Box lane 2 - Purge stopped" in row["description"] for row in notices)
    assert any("Bed mesh stopped" in row["description"] for row in notices)
    assert changes(stream) == {
        "PLUS4-PANEL": "update",
        "PLUS4-PREPARATION": "update",
        "PLUS4-BOX": "update",
    }
    service.update(panel="connected", preparation={"phase": "complete"}, colour=None)
    assert not stream.call("server.announcements.update", {})["entries"]
    assert changes(stream) == {
        "PLUS4-PANEL": "remove",
        "PLUS4-PREPARATION": "remove",
        "PLUS4-BOX": "remove",
    }
    status["print_stats"].update(state="error", message="sensitive", filename="tmpabcde.gcode")
    [failure] = stream.call("server.announcements.update", {})["entries"]
    assert failure["title"] == "Print failed" and "sensitive" not in str(failure)
    assert changes(stream) == {"PLUS4-PRINT": "update"}
    status["print_stats"]["state"] = "standby"
    assert not stream.call("server.announcements.update", {})["entries"]
    assert changes(stream) == {"PLUS4-PRINT": "remove"}
    assert not calls


def test_live_endstops_through_read_only_dashboard_and_console(client, monkeypatch):
    request, calls, state, server = client
    server.control = False
    path = "/printer/query_endstops/status"
    readings = {"stepper_x": "open", "stepper_y": "TRIGGERED", "stepper_z": "open"}
    original = printctl.request
    queried = []

    def native(work, method, **params):
        if method != "query_endstops/status":
            return original(work, method, **params)
        assert params == {"timeout": 3}
        queried.append(method)
        return dict(readings)

    monkeypatch.setattr(printctl, "request", native)
    assert request(path, key="wrong")[0] == 401
    assert request(path + "?axis=x")[0] == 400
    with server.endstop_lock:
        assert request(path)[0] == 409
    assert not queried
    assert "query_endstops/status" in request("/printer/list_endpoints")[1]["result"]["endpoints"]
    assert request(path)[1]["result"] == readings
    readings.update(stepper_x="TRIGGERED", stepper_y="open")
    assert request("/server/jsonrpc", rpc("printer.query_endstops.status"))[1]["result"] == readings
    for command in ("M119", "QUERY_ENDSTOPS"):
        assert command in request("/printer/gcode/help")[1]["result"]
        assert request("/printer/gcode/script", {"script": command.lower()})[1]["result"] == "ok"
        assert (
            request("/server/gcode_store?count=1")[1]["result"]["gcode_store"][0]["message"]
            == "stepper_x:TRIGGERED stepper_y:open stepper_z:open"
        )
    assert request("/printer/gcode/script", {"script": "M119\nG28"})[0] == 403
    state["webhooks"]["state"] = "shutdown"
    assert request(path)[0] == 409
    assert len(queried) == 4
    assert not calls


def test_endstops_reject_stale_partial_or_unavailable_readings(client, monkeypatch):
    request, calls, state, _ = client
    original = printctl.request
    path = "/printer/query_endstops/status"

    def native(work, method, **params):
        if method != "query_endstops/status":
            return original(work, method, **params)
        if mode == "offline":
            raise TimeoutError("private")
        if mode == "restart":
            state["plus4_handover"]["instance"] = "other"
            return {"stepper_x": "open", "stepper_y": "open", "stepper_z": "open"}
        return mode

    monkeypatch.setattr(printctl, "request", native)
    for mode in (
        "offline",
        None,
        {"stepper_x": "open"},
        {"stepper_x": "open", "stepper_y": True, "stepper_z": "open"},
        {"stepper_x": "open", "stepper_y": "open", "stepper_z": "open", "private": "open"},
    ):
        code, body = request(path)
        assert code == 503 and "private" not in str(body)
    mode = "restart"
    assert request(path)[0] == 409
    assert not calls


def test_dashboard_levelling_requires_separate_opt_in_and_fresh_service(
    client, monkeypatch, tmp_path
):
    request, calls, state, server = client
    path = "/printer/gcode/script"
    command = "BED_MESH_CALIBRATE"
    with pytest.raises(ValueError, match="control"):
        slicer.Server(tmp_path, KEY, port=0, dashboard_levelling=True)
    server.manual_controls = True
    assert request(path, {"script": command})[0] == 403
    assert command not in request("/printer/gcode/help")[1]["result"]
    server.manual_controls = False
    server.dashboard_levelling = True
    state.update(
        toolhead={"homed_axes": "xyz", "print_time": 8.5},
        configfile={"settings": {"z_tilt": {"points": "private"}}},
    )
    state["print_stats"]["state"] = "standby"
    state["virtual_sdcard"].update(file_path=None, is_active=False)
    assert (
        request("/printer/objects/query?configfile=settings")[1]["result"]["status"]["configfile"][
            "settings"
        ]["z_tilt"]
        == {}
    )
    original = printctl.request
    actions = []

    def native(work, method, **args):
        if method != "plus4/prepare":
            return original(work, method, **args)
        action = args.pop("action")
        assert args == {"instance": "session", "sample": 42, "print_time": 8.5, "timeout": 2110}
        actions.append(action)
        return {"phase": "complete" if action == "dashboard-mesh" else "idle", "step": None}

    monkeypatch.setattr(printctl, "request", native)
    for script in (
        "BED_MESH_CALIBRATE PROFILE=bad",
        "BED_MESH_CLEAR\nG28",
        "Z_TILT_ADJUST X=1",
        'BED_MESH_PROFILE SAVE="x/G28"',
    ):
        assert request(path, {"script": script})[0] == 400
    session = slicer.bridge_rpc.Session(server, live=True)
    work = []
    packet = rpc("printer.gcode.script", {"script": command})
    assert session.message(json.dumps(packet), submit=work.append) is None and work == [packet]
    assert "error" in session.message(json.dumps([packet]), submit=work.append)
    assert not actions
    for script in ("Z_TILT_ADJUST", command, "BED_MESH_CLEAR"):
        assert script in request("/printer/gcode/help")[1]["result"]
        assert (
            request("/server/jsonrpc", rpc("printer.gcode.script", {"script": script.lower()}))[1][
                "result"
            ]
            == "ok"
        )
    assert actions == ["dashboard-tram", "dashboard-mesh", "dashboard-clear"]
    state["toolhead"]["homed_axes"] = ""
    assert request(path, {"script": command})[0] == 409
    state["webhooks"]["state"] = "shutdown"
    assert request(path, {"script": "BED_MESH_CLEAR"})[0] == 409
    server.control = False
    assert request(path, {"script": command})[0] == 403
    assert len(actions) == 3 and not calls


def test_dashboard_level_profile_keeps_quoted_names_and_denies_other_scripts(client, monkeypatch):
    request, calls, state, server = client
    server.dashboard_levelling = True
    state["print_stats"]["state"] = "standby"
    state["toolhead"] = {"print_time": 2, "homed_axes": "xyz"}
    original = printctl.request

    def native(work, method, **params):
        if method != "plus4/prepare":
            return original(work, method, **params)
        assert params["action"] == "dashboard-profile" and params["profile"] == "Plate A"
        calls.append(params["operation"])
        return {"phase": "profile", "step": None}

    monkeypatch.setattr(printctl, "request", native)

    def post(tail):
        return request("/printer/gcode/script", {"script": "BED_MESH_PROFILE " + tail})[0]

    for tail in ('SAVE="Plate A"', 'load="Plate A"', 'REMOVE="Plate A"'):
        assert post(tail) == 200
    for tail in (
        'SAVE="A" LOAD="B"',
        'SAVE="a;\\"G28"',
        'SAVE="a\\nG28"',
        "LOAD=bad/dir",
        'SAVE="default"',
        "SAVE=X\nG28",
        "REMOVE=",
        "LOAD='X'",
    ):
        assert post(tail) == 400
    assert calls == ["SAVE", "LOAD", "REMOVE"]


def test_dashboard_level_live_socket_can_interrupt_and_issue_paired_profile_commands(
    client, monkeypatch
):
    connect = pytest.importorskip("websockets.sync.client").connect
    _, calls, state, server = client
    server.dashboard_levelling = True
    state.update(toolhead={"homed_axes": "xyz", "print_time": 2})
    state["print_stats"]["state"] = "standby"
    entered, stop = threading.Event(), threading.Event()
    original = printctl.request

    def native(work, method, **params):
        if method == "plus4/interrupt":
            assert params["action"] == "breakmacro"
            stop.set()
            return {"accepted": True}
        if method == "plus4/prepare":
            if params["action"] == "dashboard-profile":
                calls.append(params["operation"])
                return {"phase": "profile", "step": None}
            entered.set()
            assert stop.wait(6)
            raise RuntimeError("aborted")
        return original(work, method, **params)

    monkeypatch.setattr(printctl, "request", native)
    with connect(
        "ws://127.0.0.1:" + str(server.server_port) + "/websocket",
        additional_headers={"X-Api-Key": KEY},
        proxy=None,
        close_timeout=2,
    ) as ws:

        def send(command, number):
            ws.send(json.dumps(rpc("printer.gcode.script", {"script": command}, number)))

        def read():
            while True:
                data = json.loads(ws.recv(timeout=3))
                if "id" in data:
                    return data

        send("BED_MESH_CALIBRATE", 1)
        assert entered.wait(2)
        send("Z_TILT_ADJUST", 2)
        assert read()["error"]["code"] == 409
        ws.send(json.dumps(rpc("printer.breakmacro", {}, 3)))
        results = [read(), read()]
        by_id = {row["id"]: row for row in results}
        assert "error" in by_id[1] and by_id[3]["result"] == "ok"
        send('BED_MESH_PROFILE SAVE="Bad/Name"', 6)
        send('BED_MESH_PROFILE REMOVE="default"', 7)
        assert read()["error"]["code"] == -32602
        assert read()["error"]["code"] == 409
        assert not calls
        send('BED_MESH_PROFILE SAVE="Plate A"', 4)
        send('BED_MESH_PROFILE REMOVE="default"', 5)
        assert read()["result"] == "ok"
        assert read()["result"] == "ok"
        assert calls == ["SAVE", "REMOVE"]


def test_stock_devices_require_specific_opt_in_and_fresh_reads(client, monkeypatch, tmp_path):
    request, calls, _, server = client
    base = "/machine/peripherals/"
    for group in ("serial", "usb", "video"):
        assert request(base + group, key="wrong")[0] == 401
        assert request(base + group)[0] == 403
    with pytest.raises(ValueError):
        slicer.Server(tmp_path, KEY, port=0, peripheral_groups=["other"])
    server.control = False
    server.peripheral_groups = {"usb"}
    sysroot = tmp_path / "sys"
    monkeypatch.setattr(slicer.peripherals, "SYS", sysroot)
    monkeypatch.setattr(slicer.peripherals, "USB_IDS", ())
    device = sysroot / "bus/usb/devices/1-1.3"
    device.mkdir(parents=True)

    def put(key, value):
        (device / key).write_text(value + "\n", encoding="utf-8")

    for name, v in {
        "busnum": "1",
        "devnum": "3",
        "idVendor": "1D50",
        "idProduct": "614E",
        "bDeviceClass": "00",
        "bDeviceSubClass": "00",
        "bDeviceProtocol": "00",
        "manufacturer": "Example",
        "serial": "DEMO",
        "product": "Box fixture",
    }.items():
        put(name, v)
    assert request(base + "usb?path=other")[0] == 400
    assert request(base + "serial")[0] == 403
    result = request(base + "usb")[1]["result"]
    assert result == {
        "usb_devices": [
            {
                "bus_num": 1,
                "device_num": 3,
                "vendor_id": "1d50",
                "product_id": "614e",
                "manufacturer": "Example",
                "product": "Box fixture",
                "serial": "DEMO",
                "class": None,
                "subclass": None,
                "protocol": None,
                "description": None,
                "usb_location": "1:3",
            }
        ]
    }
    assert request("/server/jsonrpc", rpc("machine.peripherals.usb"))[1]["result"] == result
    put("devnum", "stale")
    assert request(base + "usb")[1]["result"] == {"usb_devices": []}
    assert not calls


def test_stock_devices_serial_video_and_disconnection(client, tmp_path, monkeypatch):
    request, calls, _, server = client
    p = slicer.peripherals
    sys, dev = tmp_path / "sys", tmp_path / "dev"
    monkeypatch.setattr(p, "SYS", sys)
    monkeypatch.setattr(p, "DEV", dev)
    monkeypatch.setattr(p, "camera_devices", list)
    server.peripheral_groups = {"serial", "video"}
    server.control = False
    driver = sys / "bus/usb/drivers/cdc_acm"
    usb = sys / "devices/usb1/1-1"
    function = usb / "interface"
    for folder in (
        driver,
        function,
        sys / "class/tty/ttyACM0",
        sys / "class/video4linux/video2",
        dev / "serial/by-id",
    ):
        folder.mkdir(parents=True)
    for key, value in (("busnum", "1"), ("devnum", "7")):
        (usb / key).write_text(value, encoding="ascii")
    (dev / "ttyACM0").touch()
    try:
        (function / "driver").symlink_to(driver, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        pytest.skip("Requires local symlinks")
    (sys / "class/tty/ttyACM0/device").symlink_to(function, target_is_directory=True)
    (dev / "serial/by-id/usb-Example").symlink_to(dev / "ttyACM0")
    (sys / "class/video4linux/video2/device").symlink_to(function, target_is_directory=True)
    (sys / "class/video4linux/video2/name").write_text("Fixture", encoding="ascii")
    serial = request("/machine/peripherals/serial")[1]["result"]["serial_devices"]
    assert serial == [
        {
            "device_name": "ttyACM0",
            "device_path": "/dev/ttyACM0",
            "usb_location": "1:7",
            "driver_name": "cdc_acm",
            "path_by_hardware": None,
            "path_by_id": "/dev/serial/by-id/usb-Example",
            "device_type": "usb",
        }
    ]
    assert request("/machine/peripherals/usb")[0] == 403
    (function / "driver").unlink()
    assert request("/machine/peripherals/serial")[1]["result"] == {"serial_devices": []}
    monkeypatch.setattr(p, "video_info", lambda node: {"camera_name": "Example"})
    video = request("/server/jsonrpc", rpc("machine.peripherals.video"))[1]["result"]
    assert video == {
        "libcamera_devices": [],
        "v4l2_devices": [
            {
                "device_name": "video2",
                "device_path": "/dev/video2",
                "usb_location": "1:7",
                "camera_name": "Example",
                "alt_name": "Fixture",
                "path_by_hardware": None,
                "path_by_id": None,
            }
        ],
    }
    assert not calls


def test_stock_video_metadata_never_requests_capture(monkeypatch):
    import errno
    import struct

    p = slicer.peripherals
    calls = []

    def ioctl(fd, command, request):
        assert fd == 17
        calls.append(command)
        if command == 0x80685600:
            assert request == bytes(104)
            return struct.pack(
                "=16s32s32sIII12x",
                b"uvcvideo",
                b"Example",
                b"usb-1",
                0x6010C,
                0x80000000,
                0x04000001,
            )
        index = struct.unpack_from("=I", request)[0]
        if command == 0xC0405602:
            assert len(request) == 64 and struct.unpack_from("=I", request, 4)[0] == 1
            if index == 0:
                return struct.pack("=III32s4s16x", 0, 1, 1, b"Motion-JPEG", b"MJPG")
        else:
            assert command == 0xC02C564A and len(request) == 44 and request[4:8] == b"MJPG"
            if index == 0:
                return struct.pack("=I4sIII24x", 0, b"MJPG", 1, 1280, 720)
        raise OSError(errno.EINVAL, "end of list")

    meta = p.video_metadata(17, ioctl)
    assert meta == {
        "camera_name": "Example",
        "driver_name": "uvcvideo",
        "hardware_bus": "usb-1",
        "capabilities": ["VIDEO_CAPTURE", "STREAMING"],
        "version": "6.1.12",
        "modes": [
            {
                "format": "MJPG",
                "description": "Motion-JPEG",
                "flags": ["COMPRESSED"],
                "resolutions": ["1280x720"],
            }
        ],
    }
    assert len(calls) == 5
    assert p.video_metadata(17, lambda *args: bytes(104)) is None


def test_stock_devices_camera_modes_and_usb_descriptions(client, monkeypatch, tmp_path):
    import sys
    from collections import namedtuple

    request, calls, _, server = client
    p = slicer.peripherals
    monkeypatch.setattr(p, "SYS", tmp_path)
    monkeypatch.setattr(p, "DEV", tmp_path)
    database = tmp_path / "usb.ids"
    database.write_text(
        "1234  Test Vendor\n\t5678  Test model\nC 0e  Video\n\t02  Streaming\n\t\t01  Demo\n",
        encoding="ascii",
    )
    monkeypatch.setattr(p, "USB_IDS", (database,))
    server.peripheral_groups = {"usb", "video"}
    first = tmp_path / "bus/usb/devices/1-1"
    first.mkdir(parents=True)
    for key, value in {
        "busnum": "1",
        "devnum": "2",
        "idVendor": "1234",
        "idProduct": "5678",
        "manufacturer": "On device",
        "bDeviceClass": "0e",
        "bDeviceSubClass": "02",
        "bDeviceProtocol": "01",
    }.items():
        (first / key).write_text(value, encoding="ascii")
    record = request("/machine/peripherals/usb")[1]["result"]["usb_devices"][0]
    assert record["manufacturer"] == "On device"
    assert record["description"] == "Test Vendor Test model" and record["product"] == "Test model"
    assert [record[k] for k in ("class", "subclass", "protocol")] == ["Video", "Streaming", "Demo"]

    def configuration(roles):
        assert roles == ["raw"]
        return [
            SimpleNamespace(
                formats=SimpleNamespace(pixel_formats=["SBGGR10"], sizes=lambda _: ["640x480"])
            )
        ]

    prop = namedtuple("Property", "name")
    camera = SimpleNamespace(
        id="test", properties={prop("Model"): "Fixture"}, generate_configuration=configuration
    )
    lib = SimpleNamespace(
        CameraManager=SimpleNamespace(singleton=lambda: SimpleNamespace(cameras=[camera])),
        StreamRole=SimpleNamespace(Raw="raw"),
    )
    monkeypatch.setitem(sys.modules, "libcamera", lib)
    assert request("/machine/peripherals/video")[1]["result"] == {
        "v4l2_devices": [],
        "libcamera_devices": [
            {
                "libcamera_id": "test",
                "model": "Fixture",
                "modes": [{"format": "SBGGR10", "resolutions": ["640x480"]}],
            }
        ],
    }
    assert not calls


@pytest.mark.parametrize("temp", [-1, 1, 34, 121, 60.5, False, "60"])
def test_heated_levelling_requires_valid_opt_in(tmp_path, temp):
    with pytest.raises(ValueError, match="bed"):
        slicer.Server(
            tmp_path, KEY, port=0, control=True, dashboard_levelling=True, levelling_bed=temp
        )
    with pytest.raises(ValueError, match="bed"):
        slicer.Server(tmp_path, KEY, port=0, control=True, levelling_bed=60)


def test_heated_dashboard_mesh_only(client, monkeypatch):
    request, _, state, server = client
    server.dashboard_levelling = True
    server.levelling_bed = 60
    state["toolhead"] = {"homed_axes": "xyz", "print_time": 8.5}
    state["print_stats"]["state"] = "standby"
    state["virtual_sdcard"].update(file_path=None, is_active=False)
    original = printctl.request
    calls = []

    def native(work, method, **args):
        if method != "plus4/prepare":
            return original(work, method, **args)
        calls.append(args)
        return {"phase": "complete" if args["action"] == "dashboard-mesh" else "idle", "step": None}

    monkeypatch.setattr(printctl, "request", native)
    for script in ("Z_TILT_ADJUST", "BED_MESH_CALIBRATE", "BED_MESH_CLEAR"):
        assert request("/printer/gcode/script", {"script": script})[0] == 200
    assert [c.get("bed_target") for c in calls] == [None, "60", None]
    assert calls[1]["timeout"] == 2110
    assert request("/printer/gcode/script", {"script": "BED_MESH_CALIBRATE TARGET=100"})[0] == 400


def test_climate_subscription_clears_lost_readings_and_restores_the_same_values(
    material_client, monkeypatch
):
    _, _, status, server = material_client
    probe = "temperature_sensor heater_temp_a_box1"
    status["heaters"] = {"available_sensors": [probe]}
    status[probe] = {"temperature": 24}
    status["aht10 box1"] = {"temperature": 23, "humidity": 40}
    values = {probe: {"temperature": 24}, "box1_climate": {"temperature": 23, "humidity": 40}}
    cleared = {
        probe: {"temperature": None},
        "box1_climate": {"temperature": None, "humidity": None},
    }
    observer = slicer.bridge_rpc.Session(server, live=True)
    now = [1.0]
    monkeypatch.setattr(server.temperatures, "clock", lambda: now[0])

    def sample(t):
        server.temperatures.observe({"eventtime": t, "status": status})

    sample(51)
    assert observer.call("server.sensors.list", {})["sensors"][probe]["values"] == values[probe]
    assert observer.sensor_update() is None
    status[probe] = {"temperature": None}
    status["aht10 box1"] = dict.fromkeys(("temperature", "humidity"))
    sample(52)
    assert observer.sensor_update()["params"] == [cleared]
    assert observer.sensor_update() is None
    status[probe] = values[probe]
    status["aht10 box1"] = values["box1_climate"]
    sample(53)
    assert observer.sensor_update()["params"] == [values]
    now[0] += 4
    assert observer.sensor_update()["params"] == [cleared]
    assert not server.temperatures.sensors("measurements", {})
    assert server.temperatures.read({}) == {}
    sample(54)
    assert observer.sensor_update()["params"] == [values]
    assert server.temperatures.read({})[probe] == {"temperatures": [24]}
