"""Paired 2.1.3 browser, preview and opt-in start replays."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from unofficial.handover import accessories, printctl, slicer
from unofficial.screen.protocol import END
from unofficial.screen.session import _Transcript


def test_packaged_panel_import_does_not_require_host_database():
    # ARM64 Klippy has a smaller runtime than the system Python bridge.
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-S",
            "-c",
            "import sys; sys.modules['sqlite3'] = None; import accessories",
        ],
        cwd=Path(accessories.__file__).parent,
        check=True,
    )


@pytest.fixture
def replay(tmp_path, monkeypatch, request):
    status = {
        "webhooks": {"state": "ready"},
        "plus4_panel": {"profile": "2.1.3", "instance": "c" * 32, "job": 0},
        "plus4_handover": {"instance": "a" * 32, "colour": None},
        "extruder": {"temperature": 22},
        "heater_bed": {"temperature": 23},
        "temperature_sensor chamber_probe": {"temperature": 24},
        "print_stats": {"state": "standby"},
        "virtual_sdcard": {"is_active": False},
        "pause_resume": {"is_paused": False},
    }
    clock = [10]

    def read(work, method, **args):
        if method == "plus4/ownership":
            return {"profile": "0" * 64, "sealed": False}
        assert method == "objects/query"
        if "objects" in args and getattr(request, "param", None) == "mapping":
            result = {}
            for key, fields in args["objects"].items():
                if key in status:
                    result[key] = (
                        status[key]
                        if fields is None
                        else {field: status[key][field] for field in fields if field in status[key]}
                    )
            return {"status": result, "eventtime": clock[0]}
        return {"status": status, "eventtime": clock[0]}

    monkeypatch.setattr(printctl, "request", read)
    monkeypatch.setattr(
        accessories,
        "time",
        SimpleNamespace(
            clock_gettime=lambda c: clock[0], CLOCK_MONOTONIC_RAW=14, monotonic=lambda: 10**10
        ),
    )
    session = accessories.panel_session()

    def tick(page, widget=None, nav=None, *, action=None, elapsed=1):
        clock[0] += elapsed
        frames = []

        fields = {}

        class Display(_Transcript):
            def write(self, frame):
                if frame.startswith(b"\x3a\xa1\xbb\x44"):
                    frames.append(frame)
                    self.pending = b"\xfd" + END
                    return len(frame)
                frames.append(frame[:-3])
                assert frame.endswith(END)
                if frame[:-3] == b"tsw 255,1":
                    assert getattr(request, "param", None) not in ("short-rows", "bad-row")
                if getattr(request, "param", None) in ("rows", "empty", "short-rows", "bad-row"):
                    body = frame[:-3]
                    if body == b"page 4":
                        count = 5 if request.param == "short-rows" else 6
                        self.reply = (b"\x06" + END) * count + self.reply
                    if body.startswith(b"get "):
                        self.pending = fields[body[4:]] + END
                        if request.param == "bad-row":
                            self.pending = b"\x06" + END
                        return len(frame)
                    if (
                        b"=" in body
                        and body[:1] in (b"b", b"t")
                        and body[1:2] in b"012345"
                        and body[2:3] == b"."
                        and page in (3, 4)
                        and b"page 4" in frames
                    ):
                        key, value = body.split(b"=", 1)
                        fields[key] = (
                            b"\x70" + value[1:-1]
                            if key.endswith(b".txt")
                            else b"\x71" + int(value).to_bytes(4, "little")
                        )
                        self.pending = b"\x06" + END
                        return len(frame)
                return super().write(frame)

        port = Display(
            {
                "reply_hex": (page if isinstance(page, bytes) else bytes([102, page]) + END).hex(),
                "events_hex": (
                    widget if isinstance(widget, bytes) else bytes([101, page, widget, 1]) + END
                ).hex()
                if widget is not None
                else "",
                "navigation_hex": (bytes([102, nav]) + END).hex() if nav else "",
            }
        )
        report = accessories.cycle(session, port, tmp_path, threading.Event())
        assert report["action"] == action
        return report["page"], frames

    wifi = getattr(request, "param", False) == "wifi"
    accounts = getattr(request, "param", False) == "accounts"
    if accounts:
        (tmp_path / "library").mkdir(mode=0o700)
    if wifi or accounts:
        monkeypatch.setattr(slicer.dashboard, "ip_snapshot", lambda: "[]")
        status["plus4_handover"]["panel"] = "connected"
    adjust = getattr(request, "param", False) == "adjust"
    manual = getattr(request, "param", False) == "manual"
    logs = getattr(request, "param", False) == "logs"
    restarts = getattr(request, "param", False) == "restarts"
    updates = getattr(request, "param", False) == "updates"
    if updates:
        inventory = tmp_path / "versions.json"
        inventory.write_text(
            json.dumps(
                {"system": {"version": "1.0", "remote_version": "1.1", "rollback_version": None}}
            )
        )
        inventory.chmod(0o600)
    if restarts or updates:
        (tmp_path / "library").mkdir(mode=0o700)
        status["plus4_handover"]["panel"] = "connected"
    level = getattr(request, "param", False) == "level"
    more = getattr(request, "param", None) == "more"
    if more:
        status["plus4_handover"]["panel"] = "connected"
    control = level or more or getattr(request, "param", False) in (True, "mapping")
    box = getattr(request, "param", False) == "box"
    reload_control = getattr(request, "param", False) == "reload"
    icons = more or getattr(request, "param", False) == "icons"
    pictures = icons or getattr(request, "param", False) == "pictures"
    if pictures:
        pytest.importorskip("PIL.Image")
    with slicer.Server(
        tmp_path,
        "a" * 64,
        port=0,
        panel_files=True,
        panel_more=more,
        panel_chime=more,
        panel_thumbnails=pictures,
        panel_file_icons=icons,
        control=control
        or box
        or reload_control
        or logs
        or manual
        or adjust
        or wifi
        or restarts
        or updates
        or accounts,
        panel_restarts=restarts,
        library=tmp_path / "library" if restarts or accounts or updates else None,
        panel_updates=updates,
        update_state=inventory if updates else None,
        accounts=accounts,
        panel_accounts=accounts,
        wifi=wifi,
        wifi_forget=wifi,
        panel_network=wifi or accounts,
        network_interfaces=["wlan0"] if wifi or accounts else (),
        panel_adjust=adjust,
        panel_manual=manual,
        panel_diagnostics=tmp_path / "media" if logs else None,
        panel_reload=reload_control,
        panel_start=control,
        manual_controls=box,
        panel_box_service=box,
        panel_levelling=level,
    ) as server:
        job = tmp_path / "fixture"
        job.write_bytes(b"M0\n")
        if getattr(request, "param", None) != "empty":
            for label in ['jobs/a"bad.gcode'] + [f"sample{i}.gcode" for i in range(7)]:
                server.library.publish(label, job, "native/start/" + "0" * 64, ({}, []))
        server.refresh_panel()
        assert tick(3)[0] == 3
        yield tick, server, status


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["mapping"], indirect=True)
@pytest.mark.parametrize(
    "change", ["swap", "back", "spool", "expired", "replaced", "staging", "label", "ambiguous"]
)
def test_panel_job_mapping(replay, monkeypatch, tmp_path, change):
    tick, server, status = replay
    status["plus4_handover"].update(panel="connected", lanes=[0, 1], colour={"automatic": True})
    box = status["plus4_box box1"] = {
        "present": [True] * 4,
        "lane_changes": [2] * 4,
        "path_changes": 0,
        "motion_edges": 0,
    }
    server.job_mapping = True
    job = tmp_path / "colour.gcode"
    job.write_bytes(b"PRINT_START BED=50 HOTEND=205\nT0\nG90\nT1\nPRINT_END\n")
    started = []

    def operate(work, action, source, *, staged):
        if change == "staging":
            box["motion_edges"] += 1
        staged("tmpsd.gcode")
        started.append((action, source.read_bytes()))

    monkeypatch.setattr(printctl, "operate", operate)
    server.prepare_upload(server.library, "sample0.gcode", job)
    server.refresh_panel()
    tick(3, 35, 4)
    tick(4, 1, 5)
    page, frames = tick(5, 1, 121)
    assert page == 121 and b't22.txt="1A"' in frames and b"tsw b8,0" in frames
    assert b"tsw b1,0" in tick(121, 11)[1]
    assert not started and not server.panel_response
    if change == "back":
        assert tick(121, 1, 4)[0] == 4
    elif change == "ambiguous":
        assert tick(121, bytes([101, 121, 8, 1]) + END + bytes([101, 121, 2, 1]) + END, 4)[0] == 4
    else:
        frames = tick(121, 8)[1]
        assert b't22.txt="1B"' in frames and b't23.txt="1A"' in frames and b"tsw b1,1" in frames
        if change == "expired":
            monkeypatch.setattr(
                accessories.panel_files,
                "time",
                SimpleNamespace(monotonic=lambda: time.monotonic() + 61),
            )
            server.refresh_panel()
        if change == "spool":
            box["lane_changes"][1] += 2
        if change == "replaced":
            server.prepare_upload(server.library, "sample0.gcode", job)
            server.refresh_panel()
        if change == "label":
            monkeypatch.setattr(
                server.box_view, "panel_labels", lambda **kw: {"1": [2, "PLA", "#112233"]}
            )
        if change in ("swap", "staging", "label"):
            assert tick(121, 2, 5)[0] == 5
            assert reply(server) == ("accepted" if change == "swap" else "declined")
        else:
            assert tick(121, 2, 4)[0] == 4
    if change == "swap":
        assert started == [("start-auto", job.read_bytes().replace(b"T0\nG90\nT1", b"T1\nG90\nT0"))]
    else:
        assert not started


def test_job_mapping_page_sparse_tools_and_label_validation():
    catalog = SimpleNamespace(
        materials={"0": [0, 'PLA"bad', "#121212"], "3": [0, "PETG", "#123456"]}
    )
    state = {
        "plus4_handover": {"panel": "connected", "lanes": [0, 1, 3], "colour": {"automatic": True}},
        "plus4_panel": {"instance": "b" * 32},
        "plus4_box box1": {
            "present": [True, False, True, True],
            "lane_changes": [0] * 4,
            "motion_edges": 0,
            "path_changes": 0,
        },
    }
    page = accessories.panel_files.MappingPage([[0, 15], "", ""], state, catalog)
    lines = page.lines()
    assert 't2.txt="1A"' in lines and 't5.txt="1D"' in lines
    assert 'b6.txt="?"' in lines and 'b9.txt="PETG"' in lines
    assert "j3.bco=4522" in lines and "j3.pco=4522" in lines and "vis j3,1" in lines
    assert "tsw b9,0" in lines and "b6.picc=397" in lines
    assert 't21.txt="T15"' in lines and 't37.txt="?"' in lines
    assert not page.ready() and not page.press(10)
    assert page.press(26) and not page.press(8) and not page.press(9)
    assert "tsw b9,1" in page.lines()
    assert page.press(10) and page.ready() and page.picks == [0] + [-1] * 14 + [3]
    assert 't37.txt="1D"' in page.lines()
    assert not page.lines()


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["mapping"], indirect=True)
@pytest.mark.parametrize("case", ["closest", "tie", "stale", "mismatch", "unsafe"])
def test_panel_job_mapping_material_review(replay, monkeypatch, tmp_path, case):
    tick, server, status = replay
    server.job_mapping = True
    status["plus4_handover"].update(panel="connected", lanes=[0, 1, 2], colour={"automatic": True})
    status["plus4_box box1"] = {
        "present": [True] * 4,
        "lane_changes": [2] * 4,
        "path_changes": 0,
        "motion_edges": 0,
    }
    labels = {"0": [2, "PLA", "#0011FE"], "1": [2, "PLA", "#EE1122"], "2": [2, "PETG", "#FF0000"]}
    if case == "tie":
        labels["1"][2] = labels["0"][2]
    if case == "stale":
        labels["1"][0] = 1
    if case == "mismatch":
        labels["1"][1] = "ABS"
    monkeypatch.setattr(server.box_view, "panel_labels", lambda **kwargs: labels)
    job = tmp_path / "selection.gcode"
    job.write_bytes(
        (b'; filament_type = PLA";PLA\n' if case == "unsafe" else b"; filament_type = PLA;PLA\n")
        + b"; filament_colour = #FF0000;#0000FF\nPRINT_START BED=50 HOTEND=205\nT0\nT1\nPRINT_END\n"
    )
    server.prepare_upload(server.library, "sample0.gcode", job)
    server.refresh_panel()
    tick(3, 35, 4)
    tick(4, 1, 5)
    page, frames = tick(5, 1, 121)
    assert page == 121 and not server.panel_response
    if case == "unsafe":
        assert b't6.txt="T0"' in frames and b't22.txt="1A"' in frames
        return
    assert b't6.txt="PLA"' in frames and b"t6.bco=63488" in frames
    assert b"t7.bco=31" in frames
    if case == "closest":
        assert b't22.txt="1B"' in frames and b't23.txt="1A"' in frames
        assert b"tsw b1,1" in frames
    else:
        assert b't22.txt="?"' in frames and b"tsw b1,0" in frames
    assert tick(121, 1, 4)[0] == 4 and not server.panel_response


@pytest.mark.parametrize("replay", ["rows", "short-rows", "bad-row"], indirect=True)
def test_files_row_notifications_require_readback(replay, request):
    tick, server, _ = replay
    event = bytes.fromhex("650323ffffff")
    if request.node.callspec.params["replay"] != "rows":
        with pytest.raises(ValueError, match="row"):
            tick(3, event, 4)
    else:
        page, frames = tick(3, event, 4)
        assert page == 4 and b"get t0.txt" in frames and b"get b5.picc2" in frames
        assert b"get t0.txt" not in tick(4)[1]
        assert tick(4, bytes.fromhex("650421ffffff"), 3)[0] == 3
    assert not server.panel_response


@pytest.mark.parametrize("replay", ["empty", "rows"], indirect=True)
def test_doc_enables_touch_after_confirmed_render_even_without_previews(replay):
    tick, server, _ = replay
    for _ in range(2):
        page, frames = tick(3, bytes.fromhex("650323ffffff"), 4)
        assert page == 4
        assert frames.count(b"tsw 255,1") == 1
        assert frames.index(b"get b5.picc2") < frames.index(b"tsw 255,1")
        assert b"tsw 255,1" not in tick(4)[1]
        page, frames = tick(4, bytes.fromhex("650421ffffff"), 3)
        assert page == 3 and b"tsw 255,1" not in frames
    assert not server.panel_response


def test_short_files_and_home_navigation(replay):
    tick, server, _ = replay
    assert tick(3, bytes.fromhex("650323ffffff"), 4)[0] == 4
    assert tick(4, bytes.fromhex("650421ffffff"), 3)[0] == 3
    assert not server.panel_response


@pytest.mark.parametrize("replay", ["rows"], indirect=True)
@pytest.mark.parametrize("count", [2, 3, 8])
def test_global_doc_repeated_home_is_one_navigation(replay, count):
    tick, server, _ = replay
    doc = bytes.fromhex("650323ffffff")
    home = bytes.fromhex("650421ffffff")
    assert tick(3, doc, 4)[0] == 4
    assert tick(4, doc + home)[0] == 4
    assert tick(4, bytes.fromhex("650400ffffff") * count)[0] == 4
    page, frames = tick(4, home * count, 3)
    assert page == 3 and frames.count(b"page 3") == 1
    assert not server.panel_response


@pytest.mark.parametrize("reply", ["650421ffffff6604ffffff", "6604ffffff650421ffffff"])
def test_global_home_during_doc_page_query(replay, reply):
    tick, server, _ = replay
    assert tick(3, 35, 4)[0] == 4
    assert tick(bytes.fromhex(reply), nav=3)[0] == 3
    assert not server.panel_response


@pytest.mark.parametrize(
    "reply",
    [
        "650421ffffff6603ffffff",  # different page
        "6604ffffff650400ffffff",  # row tap
        "6604ffffff650421ffff",  # incomplete
        "6604ffffff650421ffffff650400ffffff",  # competing action
    ],
)
def test_doc_query_accepts_only_home_and_matching_page(replay, reply):
    tick, server, _ = replay
    assert tick(3, 35, 4)[0] == 4
    with pytest.raises(ValueError, match="Unconfirmed library page"):
        tick(bytes.fromhex(reply), nav=3)
    assert not server.panel_response


def test_slow_doc_refresh_only_permits_home_with_same_panel(replay):
    tick, server, status = replay
    home = bytes.fromhex("650421ffffff")
    assert tick(3, 35, 4)[0] == 4
    assert tick(4, 1, elapsed=2.1)[0] == 4
    status["plus4_panel"] = dict(status["plus4_panel"], instance="d" * 32)
    assert tick(4, home, elapsed=2.1)[0] == 4
    assert tick(4, home, 3, elapsed=2.1)[0] == 3
    assert not server.panel_response


def test_global_control_round_trip_and_repeated_doc(replay):
    tick, server, status = replay
    controls_status(status)
    doc = bytes.fromhex("650323ffffff")
    assert tick(3, doc * 2)[0] == 3
    assert tick(3, bytes.fromhex("650322ffffff"), 35)[0] == 35
    assert tick(35, bytes.fromhex("652321ffffff"), 3)[0] == 3
    assert tick(3, doc, 4)[0] == 4
    assert tick(4, doc)[0] == 4
    assert tick(4, bytes.fromhex("650421ffffff"), 3)[0] == 3
    assert not server.panel_response


@pytest.mark.parametrize("reply", ["650322ffffff6603ffffff", "6603ffffff650322ffffff"])
def test_global_touch_during_home_query_requires_a_new_gesture(replay, reply):
    tick, _, _ = replay
    assert tick(bytes.fromhex(reply))[0] is None
    assert tick(3)[0] == 3
    assert tick(3, 35, 4)[0] == 4


@pytest.mark.parametrize("widget", [0, 2, 4, 36])
def test_short_home_commands_are_not_presses(replay, widget):
    tick, _, _ = replay
    assert tick(3, bytes([101, 3, widget]) + END)[0] == 3
    assert tick(3, 35, 4)[0] == 4


def test_files_page_browse_and_no_print(replay):
    tick, _, _ = replay
    page, frames = tick(3, 35, 4)
    assert page == 4 and b"page 4" in frames and b't0.txt="jobs"' in frames
    assert b"b8.picc=18" in frames and b"b9.picc=18" in frames and b"b10.picc=15" in frames
    assert b"b0.picc=18" in frames and b"b1.picc=15" in frames
    assert b't0.txt="sample5.gcode"' in tick(4, 10)[1]
    assert b't0.txt="jobs"' in tick(4, 9)[1]
    _, inside = tick(4, 0)
    assert b't0.txt="a_bad.gcode"' in inside and b't1.txt=""' in inside
    assert all(frame.count(b'"') in (0, 2) for frame in inside)
    page, preview = tick(4, 0, 5)
    assert (
        page == 5 and b't1.txt="jobs/a_bad.gcode"' in preview and b't2.txt="Read only"' in preview
    )
    assert tick(5, 1)[0] == 5
    page, frames = tick(5, 0, 4)
    assert page == 4 and frames.count(b"tsw 255,1") == 1
    assert b't0.txt="jobs"' in tick(4, 8)[1]
    assert tick(4, 33, 3)[0] == 3


def test_no_stale_rows_or_unconfirmed_page_writes(replay):
    tick, server, status = replay
    tick(3, 35, 4)
    server.library.folder("gcodes/aaa", True)
    server.refresh_panel()
    assert b't0.txt="aaa"' in tick(4, 0)[1]
    status["plus4_handover"]["instance"] = "b" * 32
    assert tick(4, 0, 3)[0] == 3
    assert tick(3, 35)[0] == 3


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["more"], indirect=True)
def test_more_controls_share_sound_and_change_picture_and_notice_settings(replay):
    tick, server, status = replay
    page, frames = tick(3, 37, 33)
    assert page == 33
    for button in (7, 9, 10):
        assert f"b{button}.picc=108".encode() in frames
        assert f"b{button}.picc2=110".encode() in frames
    for widget, field in ((7, 7), (11, 9), (10, 10)):
        server.panel_response = []
        assert tick(33, widget)[0] == 33
        assert reply(server) == "accepted"
        server.refresh_panel()
        frames = tick(33)[1]
        assert f"b{field}.picc=107".encode() in frames
        assert f"b{field}.picc2=109".encode() in frames
    assert not accessories.panel_files.read(server.work, status).icons
    assert server.invoke("POST", "/server/database/config/select_all", {})["general.sound"] == "0"
    server.invoke(
        "POST", "/server/database/config/update", {"section": "general", "key": "sound", "value": 1}
    )
    server.panel_response = []
    tick(33, 7)
    assert reply(server) == "declined"
    server.refresh_panel()
    assert b"b7.picc=108" in tick(33)[1]
    assert tick(33, 4, 32)[0] == 32
    assert tick(32, 5, 33)[0] == 33
    assert tick(33, 35, 4)[0] == 4


def test_more_controls_disabled_by_default(replay):
    tick, server, status = replay
    assert server.more is None
    assert accessories.panel_files.read(server.work, status).more is None
    assert tick(3, 37)[0] == 3


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["more", True], indirect=True)
def test_sound_preference_object_and_macros(replay):
    tick, server, _ = replay
    stream = slicer.bridge_rpc.Session(server, live=True)
    sound = "output_pin sound"
    objects = stream.call("printer.objects.list", {})["objects"]
    commands = server.invoke("GET", "/printer/gcode/help", {})
    selection = {"objects": {sound: ["value"]}}
    initial = stream.call("printer.objects.subscribe", selection)["status"]
    if not server.more:
        assert sound not in objects and not initial
        assert "BEEP_ON" not in commands and "BEEP_OFF" not in commands
        with pytest.raises(slicer.Failure):
            stream.call("printer.gcode.script", {"script": "beep_on"})
        return
    assert sound in objects and "output_pin beeper" not in objects
    assert initial == {sound: {"value": 1.0}}
    assert {"BEEP_ON", "BEEP_OFF"} <= set(commands)
    for bad in ("beep_on\nM112", "beep_off VALUE=1", "SET_PIN PIN=sound VALUE=0", "BEEP"):
        with pytest.raises(slicer.Failure):
            stream.call("printer.gcode.script", {"script": bad})
    assert stream.call("printer.gcode.script", {"script": "beep_off"}) == "ok"
    assert stream.update()["params"][0] == {sound: {"value": 0.0}}
    assert server.invoke("POST", "/printer/gcode/script", {"script": "BEEP_OFF"}) == "ok"
    assert stream.update() is None
    server.refresh_panel()
    assert b"b7.picc=107" in tick(3, 37, 33)[1]
    tick(33, 7)
    assert reply(server) == "accepted"
    assert stream.update()["params"][0] == {sound: {"value": 1.0}}
    server.invoke(
        "POST", "/server/database/config/update", {"section": "general", "key": "sound", "value": 0}
    )
    assert stream.call("printer.objects.query", selection)["status"] == {sound: {"value": 0.0}}
    assert stream.call("printer.gcode.script", {"script": "BEEP_ON"}) == "ok"
    assert server.more.snapshot()["sound"] is True


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["more"], indirect=True)
@pytest.mark.parametrize(
    "material,page,case",
    [
        ("filament_type = PLA+;ABS", 6, "hide"),
        ("filament_type = PETG-CF", 6, "dismiss"),
        ("filament_type = PETG", 6, "cancel-dialog"),
        ("filament_type = ABS;PLA", 7, "timeout"),
        ("filament_name = QIDI ABS", 7, "hide"),
        ("filament_type = TPU", 17, "unknown"),
        ("filament_type = PLA", 17, "foreign"),
        ("filament_type = PLA", 17, "paused"),
        ("filament_type = ABS", 7, "runout"),
        ("filament_type = PLA", 6, "wrong-job"),
        ("filament_type = PETG", 6, "complete"),
        ("filament_type = PLA", 17, "off"),
    ],
)
def test_preview_material_notice(replay, tmp_path, monkeypatch, material, page, case):
    tick, server, status = replay
    started = []

    def operate(work, action, source, *, staged):
        staged("tmp12345678.gcode")
        started.append(action)

    monkeypatch.setattr(printctl, "operate", operate)
    if case == "off":
        tick(3, 37, 33)
        tick(33, 10)
        assert reply(server) == "accepted"
        server.refresh_panel()
        tick(33)
        tick(33, 33, 3)
        server.panel_response = []
    source = tmp_path / "plate"
    source.write_text(f"; {material}\nPRINT_START BED=50 HOTEND=205\nPRINT_END\n")
    server.prepare_upload(server.library, "sample0.gcode", source)
    server.refresh_panel()
    tick(3, 35, 4)
    tick(4, 1, 5)
    tick(5, 1)
    assert reply(server) == "accepted" and started == ["start"]
    server.panel_response = []
    status.update(
        plus4_panel=dict(status["plus4_panel"], job=7), plus4_job={"checked": True, "ok": True}
    )
    status["print_stats"].update(
        state="printing", filename="other.gcode" if case == "foreign" else "tmp12345678.gcode"
    )
    status["virtual_sdcard"].update(is_active=True, progress=0.02)
    status["extruder"]["target"] = 205
    status["heater_bed"]["target"] = 55

    def pause():
        status["print_stats"]["state"] = "paused"
        status["virtual_sdcard"]["is_active"] = False
        status["pause_resume"]["is_paused"] = True

    if case == "paused":
        pause()
    assert tick(5, None, page)[0] == page
    if page == 17:
        return
    assert tick(page)[0] == page
    widget = None
    destination = 17
    if case == "timeout":
        monkeypatch.setattr(
            accessories.panel_files, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 8)
        )
    elif case == "runout":
        pause()
    elif case == "wrong-job":
        status["plus4_panel"]["job"] += 1
        widget = 1
    elif case == "complete":
        status["print_stats"]["state"] = "complete"
        status["virtual_sdcard"]["is_active"] = False
        status["plus4_panel"]["job"] = 0
        destination = 3
    else:
        widget = int(case == "hide")
    assert tick(page, widget, destination)[0] == destination
    if case == "hide":
        assert reply(server) == "accepted"
        values = server.more.snapshot()
        assert values["pla"] is (page != 6) and values["abs"] is (page != 7)
    else:
        assert not server.panel_response
    assert started == ["start"]
    if case in ("dismiss", "hide"):
        assert tick(17, bytes([101, page, widget, 0]) + END)[0] == 17
    if case == "cancel-dialog":
        assert tick(17, 0, 53)[0] == 53
        assert started == ["start"]


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["more"], indirect=True)
@pytest.mark.parametrize(
    "finish", ["complete", "cancelled", "error", "standby", "other", "silent", "failure"]
)
def test_job_chime_is_once_and_never_replayed(replay, monkeypatch, finish):
    tick, server, status = replay
    if finish == "silent":
        tick(3, 37, 33)
        tick(33, 7)
        assert reply(server) == "accepted"
    calls = []

    def record(work, method, **params):
        if method == "objects/query":
            objects = params["objects"]
            assert "panel" in objects["plus4_handover"]
            return {"eventtime": 42.0, "status": status}
        assert method == "plus4/chime"
        calls.append(params)
        if finish == "failure":
            raise RuntimeError
        return {"played": True}

    monkeypatch.setattr(printctl, "request", record)

    def observe(state, name="tmp12345678.gcode"):
        status["print_stats"].update(state=state, filename=name)
        if finish == "complete":
            stop = iter((False, True))
            server._monitor(SimpleNamespace(wait=lambda seconds: next(stop)))
        else:
            server.more.observe({"status": status, "eventtime": 42.0})

    observe("complete")
    observe("printing")
    observe("paused")
    assert not calls
    for _ in range(2):
        observe(
            "complete" if finish in ("silent", "failure", "other") else finish,
            "tmp00000000.gcode" if finish == "other" else "tmp12345678.gcode",
        )
    if finish in ("complete", "cancelled", "failure"):
        assert len(calls) == 1 and calls[0]["filename"] == "tmp12345678.gcode"
        assert calls[0]["sample"] == 42.0 and calls[0]["instance"] == "a" * 32
    else:
        assert not calls


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
def test_panel_preferences_survive_restart_without_granting_icon_access(replay, tmp_path):
    _, _, status = replay
    status["plus4_handover"]["panel"] = "connected"
    root = tmp_path / "retained"
    root.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        slicer.Server(tmp_path, "a" * 64, port=0, control=True, panel_chime=True)

    def reopen():
        return slicer.Server(
            tmp_path, "a" * 64, port=0, control=True, panel_more=True, library=root
        )

    with reopen() as active:
        view = active.more.snapshot()
        assert view["icons"] is None and view["pla"] and view["abs"]
        active.panel_request(json.dumps(["1" * 32, 11, "c" * 32, "more-toggle", 10, view]).encode())
        assert reply(active) == "accepted"
    with reopen() as active:
        active.panel_request(
            json.dumps(["2" * 32, 11, "c" * 32, "more-toggle", 11, active.more.snapshot()]).encode()
        )
        assert reply(active) == "declined"
        view = active.more.snapshot()
        assert not view["pla"] and not view["abs"] and view["icons"] is None


def test_page_change_requires_fresh_confirmation(replay):
    tick, _, _ = replay
    with pytest.raises(ValueError):
        tick(3, 35, 17)


def test_new_checked_job_while_browsing_goes_to_status(replay):
    tick, _, status = replay
    tick(3, 35, 4)
    status.update(
        plus4_panel=dict(status["plus4_panel"], job=7), plus4_job={"checked": True, "ok": True}
    )
    status["print_stats"].update(state="printing", filename="work.gcode")
    status["virtual_sdcard"].update(is_active=True, progress=0.02)
    status["extruder"]["target"] = 205
    status["heater_bed"]["target"] = 55
    page, frames = tick(4, 0, 17)
    assert page == 17 and b"page 17" in frames and b"b0.picc=15" not in frames


def test_stale_catalog_does_not_open_page(replay, monkeypatch):
    from unofficial.handover import panel_files

    tick, _, _ = replay
    monkeypatch.setattr(panel_files, "time", SimpleNamespace(monotonic=lambda: 10**10))
    assert tick(3, 35)[0] == 3


def test_panel_interrupt_before_first_row(replay):
    tick, _, _ = replay
    tick(3, 35, 4)
    with pytest.raises(ValueError, match="Unexpected file browser event"):
        tick(4, 128)


def test_new_upload_under_the_same_name_invalidates_selection(replay, tmp_path):
    tick, server, _ = replay
    tick(3, 35, 4)
    server.library.publish(
        "sample0.gcode", tmp_path / "fixture", "test", ({"estimated_time": 3600}, [])
    )
    server.refresh_panel()
    assert tick(4, 1)[0] == 4
    page, frames = tick(4, 1, 5)
    assert (
        page == 5 and b't1.txt="sample0.gcode"' in frames and b't2.txt="1h0m / Read only"' in frames
    )
    server.library.publish("sample0.gcode", tmp_path / "fixture", "test", ({}, []))
    server.refresh_panel()
    assert tick(5, 1, 4)[0] == 4


@pytest.mark.parametrize(
    ("comment", "seconds"),
    [
        ("; estimated printing time (normal mode) = 1d 1h 2m 30s", 90150),
        ("; model printing time: 41m 55s; total estimated time: 43m 10s", 2590),
        ("; model printing time: 10m", 600),
        (";TIME:987", 987),
        (";TIME:-1", None),
        ("; estimated printing time (normal mode) = 9m bad", None),
    ],
)
def test_slicer_estimate_for_preview_and_metadata(tmp_path, comment, seconds):
    job = tmp_path / "part.gcode"
    job.write_text(comment + "\n")
    assert slicer.inspect_job(job)[0].get("estimated_time") == seconds


def test_panel_start_requires_explicit_control(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="control"):
        slicer.Server(tmp_path, "a" * 64, port=0, panel_start=True)


def reply(server):
    deadline = time.monotonic() + 3
    while (
        not server.panel_response or server.panel_response[1] == "preparing"
    ) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.panel_response
    return server.panel_response[1]


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
def test_panel_request_starts_exact_revision_once_and_acknowledges(replay, monkeypatch):
    tick, server, _ = replay
    started = []

    def operate(work, action, source, *, staged):
        staged("tmpsd.gcode")
        started.append((action, source.read_bytes()))

    monkeypatch.setattr(printctl, "operate", operate)
    tick(3, 35, 4)
    assert b't1.txt="sample0.gcode"' in tick(4, 1, 5)[1]
    assert not started
    assert b't2.txt="Requested"' in tick(5, 1)[1]
    assert reply(server) == "accepted"
    server.refresh_panel()
    assert b't2.txt="Starting"' in tick(5, 1)[1]
    assert started == [("start", b"M0\n")]


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
@pytest.mark.parametrize(
    "changed", ["replacement", "instance", "stale", "duplicate", "disabled", "unknown"]
)
def test_bridge_rechecks_identity_and_timestamp_before_dispatch(
    replay, monkeypatch, tmp_path, changed
):
    tick, server, status = replay
    tick(3, 35, 4)
    tick(4, 1, 5)
    calls = []
    monkeypatch.setattr(printctl, "operate", lambda *a, **kw: calls.append(a))
    if changed == "replacement":
        server.library.publish(
            "sample0.gcode", tmp_path / "fixture", "native/start/" + "0" * 64, ({}, [])
        )
        tick(5, 1)
        assert reply(server) == "declined"
    else:
        panel = status["plus4_panel"]["instance"]
        data = [
            "d" * 32,
            13,
            panel,
            "sample0.gcode",
            server.library.metadata("sample0.gcode")["uuid"],
            "start",
            None,
        ]
        if changed == "instance":
            data[2] = "f" * 32
        elif changed == "stale":
            data[1] = 9
        elif changed == "duplicate":
            server.panel_stamp = 13
        else:
            data[5] = "level-start" if changed == "disabled" else "gcode"
        server.panel_request(json.dumps(data).encode())
        assert server.panel_response[1] == "declined"
    assert not calls


def test_runout_on_first_move_follows_checked_job_from_preview(replay):
    tick, _, status = replay
    tick(3, 35, 4)
    tick(4, 1, 5)
    status.update(
        plus4_panel=dict(status["plus4_panel"], job=7), plus4_job={"checked": True, "ok": True}
    )
    status["print_stats"].update(state="paused", filename="work.gcode")
    status["pause_resume"]["is_paused"] = True
    status["virtual_sdcard"]["progress"] = 0.03
    status["extruder"]["target"] = 205
    status["heater_bed"]["target"] = 55
    assert tick(5, 1, 17)[0] == 17


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
def test_recording_switch_is_acknowledged_and_separate_from_print(replay, tmp_path):
    from unofficial.handover import timelapse

    tick, server, _ = replay
    storage = tmp_path / "recording"
    storage.mkdir(mode=0o700)
    server.recorder = server.resources.enter_context(timelapse.Recorder(storage, object()))
    server.refresh_panel()
    tick(3, 35, 4)
    assert b"b3.picc=25" in tick(4, 1, 5)[1]
    tick(5, 3)
    assert reply(server) == "updated"
    server.refresh_panel()
    assert b"b3.picc=24" in tick(5)[1]
    assert not server.recorder.settings["enabled"]
    server.panel_response = []
    server.recorder.configure({"enabled": True})
    tick(5, 3)
    assert reply(server) == "declined"
    assert server.recorder.settings["enabled"]


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
def test_staged_job_cannot_start_if_printer_changed(replay, monkeypatch):
    tick, server, status = replay
    submitted = []

    def operate(work, action, source, *, staged):
        status["virtual_sdcard"]["is_active"] = True
        staged("temporary.gcode")
        submitted.append(action)

    monkeypatch.setattr(printctl, "operate", operate)
    tick(3, 35, 4)
    tick(4, 1, 5)
    tick(5, 1)
    assert reply(server) == "declined" and not submitted


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
def test_ambiguous_display_path_stays_read_only(replay):
    tick, server, _ = replay
    tick(3, 35, 4)
    tick(4, 0)
    assert b't2.txt="Read only"' in tick(4, 0, 5)[1]
    assert b't2.txt="Read only"' in tick(5, 1)[1]
    assert server.panel_response == []


@pytest.mark.skipif(os.name != "posix", reason="Linux USB cache and panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
def test_usb_tabs_preview_start_and_removal(replay, tmp_path, monkeypatch):
    from unofficial.handover import usb

    tick, server, _ = replay
    selected = []

    def capture(work, action, source, *, staged):
        staged("sd.gcode")
        selected.append(source.read_bytes())

    monkeypatch.setattr(printctl, "operate", capture)
    folder = tmp_path / "mounted"
    server.usb = usb.Media(folder, server)
    server.usb.refresh()
    server.refresh_panel()
    tick(3, 35, 4)
    assert b't6.txt="NO USB"' in tick(4, 7)[1]
    folder.mkdir()
    data = b";TIME:120\nPRINT_START\nPRINT_END\n"
    (folder / "cube.gcode").write_bytes(data)
    server.usb.refresh()
    server.refresh_panel()
    _, frames = tick(4)
    assert b't0.txt="cube.gcode"' in frames and b't1.txt=""' in frames
    assert b't0.txt="cube.gcode"' in tick(4, 8)[1]
    assert b't0.txt="jobs"' in tick(4, 6)[1]
    tick(4, 7)
    frames = tick(4, 0, 5)[1]
    assert b't1.txt="USB/cube.gcode"' in frames and b't2.txt="0h2m"' in frames
    tick(5, 1)
    assert reply(server) == "accepted" and selected == [data]
    folder.rename(tmp_path / "detached")
    server.usb.refresh()
    server.refresh_panel()
    assert b't6.txt="NO USB"' in tick(5, 1, 4)[1]
    assert b't0.txt="jobs"' in tick(4, 6)[1]


@pytest.mark.skipif(os.name != "posix", reason="Linux USB cache and panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
@pytest.mark.parametrize("remove", [False, True])
def test_panel_plate_usb_start_and_removal(replay, tmp_path, monkeypatch, remove):
    import zipfile

    from unofficial.handover import usb

    tick, server, _ = replay
    folder = tmp_path / "mounted"
    folder.mkdir()
    data = b";TIME:180\nPRINT_START\nPRINT_END\n"
    with zipfile.ZipFile(folder / "pair.3mf", "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", b"PRINT_START\nPRINT_END\n")
        archive.writestr("Metadata/plate_5.gcode", data)
    server.usb = usb.Media(folder, server)
    server.usb.refresh()
    server.refresh_panel()
    started = []

    def operate(work, action, source, *, staged):
        staged("sd.gcode")
        started.append(source.read_bytes())

    monkeypatch.setattr(printctl, "operate", operate)
    tick(3, 35, 4)
    tick(4, 7)
    assert b't1.txt="Plate 5"' in tick(4, 0)[1]
    assert b't2.txt="P5 / 0h3m"' in tick(4, 1, 5)[1]
    if remove:
        folder.rename(tmp_path / "detached")
    tick(5, 1)
    if remove:
        assert reply(server) == "declined" and not started
    else:
        assert reply(server) == "accepted" and started == [data]


@pytest.mark.parametrize("replay", ["icons"], indirect=True)
def test_panel_plate_icons_use_secondary_preview(replay):
    import io

    image = pytest.importorskip("PIL.Image")
    tick, server, _ = replay
    output = io.BytesIO()
    image.new("RGB", (64, 64), (255, 0, 0)).save(output, "PNG")
    path = server.work / "fixture"
    server.library.publish(
        "pair.3mf",
        path,
        "test",
        ({"plateindex": "1"}, []),
        [(path, ({"plateindex": "2"}, [(64, 64, output.getvalue())]))],
    )
    server.refresh_panel()
    tick(3, 35, 4)
    tick(4, 1)
    server.refresh_panel()
    assert not any(f.startswith(b"twfile") for f in tick(4)[1])
    server.refresh_panel()
    assert any(f.startswith(b'twfile "ram/file1.jpg",') for f in tick(4)[1])


def panel_plates(server, images=()):
    other = server.work / "alternate"
    other.write_bytes(b"G90\n")
    server.library.publish(
        "pair.3mf",
        server.work / "fixture",
        "native/start/" + "0" * 64,
        ({"plateindex": "10", "estimated_time": 3600}, list(images)),
        [
            (other, ({"plateindex": str(i), "estimated_time": i * 60}, []))
            for i in (1, 2, 3, 4, 5, 6, 7)
        ],
    )
    server.refresh_panel()


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", [True], indirect=True)
def test_panel_plate_selection_and_replacement(replay, monkeypatch):
    tick, server, _ = replay
    started = []

    def operate(work, action, source, *, staged):
        staged("tmpsd.gcode")
        started.append(source.read_bytes())

    monkeypatch.setattr(printctl, "operate", operate)
    panel_plates(server)
    assert b't1.txt="pair.3mf"' in tick(3, 35, 4)[1]
    assert b't1.txt="Plate 2"' in tick(4, 1)[1]
    assert b't1.txt="Plate 10"' in tick(4, 10)[1]
    assert b't2.txt="P10 / 1h0m"' in tick(4, 1, 5)[1]
    assert b't0.txt="Plate 7"' in tick(5, 0, 4)[1]
    assert b't1.txt="pair.3mf"' in tick(4, 8)[1]
    tick(4, 1)
    panel_plates(server)
    assert b't1.txt="pair.3mf"' in tick(4, 1)[1]
    tick(4, 1)
    assert b't2.txt="P2 / 0h2m"' in tick(4, 1, 5)[1]
    panel_plates(server)
    assert tick(5, 1, 4)[0] == 4 and not started
    tick(4, 1)
    tick(4, 1, 5)
    assert b't2.txt="P2 / 0h2m / Requested"' in tick(5, 1)[1]
    assert reply(server) == "accepted" and started == [b"G90\n"]
    assert server.history.selection("tmpsd.gcode")["plateindex"] == "2"


@pytest.mark.parametrize("replay", ["pictures"], indirect=True)
def test_panel_plate_home_and_missing_artwork(replay):
    import io

    image = pytest.importorskip("PIL.Image")
    tick, server, _ = replay
    output = io.BytesIO()
    image.new("RGB", (64, 64), (255, 0, 0)).save(output, "PNG")
    panel_plates(server, [(64, 64, output.getvalue())])
    tick(3)
    server.refresh_panel()
    assert b"vis cp0,1" in tick(3)[1]
    assert b't1.txt="Plate 2"' in tick(3, 3, 4)[1]
    tick(4, 10)
    tick(4, 1, 5)
    server.refresh_panel()
    assert b"vis cp0,1" in tick(5)[1]
    tick(5, 0, 4)
    tick(4, 0, 5)
    assert b"vis cp0,1" not in tick(5)[1]
    server.refresh_panel()
    assert b"vis cp0,1" not in tick(5)[1]


def publish_red(server, name="sample0.gcode"):
    import io

    image = pytest.importorskip("PIL.Image")
    output = io.BytesIO()
    image.new("RGB", (64, 64), (255, 0, 0)).save(output, "PNG")
    server.library.publish(
        name, server.work / "fixture", "test", ({}, [(64, 64, output.getvalue())])
    )
    server.refresh_panel()


@pytest.mark.parametrize("replay", ["pictures"], indirect=True)
def test_home_artwork_and_revision_bound_preview(replay):
    tick, server, status = replay
    publish_red(server)
    status["output_pin caselight"] = {"value": 0}
    frames = tick(3)[1]
    assert b't3.txt="sample0.gcode"' in frames and b"cp0.close()" in frames
    assert b"b0.picc=11" in frames
    assert tick(3, 3)[0] == 3
    status["output_pin caselight"]["value"] = 1
    server.refresh_panel()
    frames = tick(3)[1]
    assert b"b0.picc=12" in frames and b"vis q0,1" in frames and b"vis cp0,1" in frames
    assert not any(b"cp0" in frame for frame in tick(3)[1])
    publish_red(server)
    assert tick(3, 3)[0] == 3
    assert b"cp0.close()" in tick(3)[1]
    server.refresh_panel()
    assert b"vis q0,1" in tick(3)[1]
    page, frames = tick(3, 3, 5)
    assert page == 5 and b't1.txt="sample0.gcode"' in frames and not server.panel_response
    assert tick(5, 0, 4)[0] == 4
    assert tick(4, 33, 3)[0] == 3
    assert b"cp0.close()" in tick(3)[1]


@pytest.mark.parametrize("replay", ["icons"], indirect=True)
def test_file_icons_follow_the_visible_revision(replay):
    tick, server, _ = replay
    publish_red(server)
    frames = tick(3, 35, 4)[1]
    assert b'delfile "ram/file1.jpg"' in frames
    server.refresh_panel()
    frames = tick(4)[1]
    assert any(frame.startswith(b'twfile "ram/file1.jpg",') for frame in frames)
    packet = next(frame for frame in frames if frame.startswith(b"\x3a\xa1\xbb\x44"))
    assert packet[12:14] == b"\xff\xd8" and packet[-4:-2] == b"\xff\xd9"
    assert b"vis q1,1" in frames
    frames = tick(4)[1]
    assert not any(frame.startswith(b"twfile") for frame in frames)
    assert b"vis q1,0" not in frames
    publish_red(server)
    assert b'delfile "ram/file1.jpg"' in tick(4)[1]
    server.refresh_panel()
    frames = tick(4, 10)[1]
    assert not any(frame.startswith(b"twfile") for frame in frames)
    assert b'delfile "ram/file1.jpg"' in frames


@pytest.mark.parametrize("replay", ["icons"], indirect=True)
def test_corrupt_icon_response_cannot_start_a_binary_write(replay):
    from pathlib import Path

    tick, server, _ = replay
    publish_red(server)
    tick(3, 35, 4)
    folder = Path(server.inbox.name)
    revision = (folder / "icon.request").read_bytes()
    (folder / "icon.jpg").write_bytes(revision + b"page 17\xff\xff\xff")
    frames = tick(4)[1]
    assert not any(frame.startswith((b"twfile", b"page")) for frame in frames)
    assert (folder / "icon.request").read_bytes() != revision


@pytest.mark.parametrize("replay", ["pictures"], indirect=True)
def test_selected_preview_is_chunked_once_and_cancelled_on_replacement(replay, tmp_path):
    import io

    from unofficial.handover import panel_images

    image = pytest.importorskip("PIL.Image")
    tick, server, _ = replay
    buffer = io.BytesIO()
    picture = image.new("RGB", (272, 272))
    picture.putdata([(255, 0, 0), (0, 255, 0)] * (272 * 136))
    picture.save(buffer, "PNG")
    png = buffer.getvalue()
    server.library.publish("sample0.gcode", tmp_path / "fixture", "test", ({}, [(272, 272, png)]))
    server.refresh_panel()
    tick(3, 35, 4)
    assert b"cp0.close()" in tick(4, 1, 5)[1]
    server.refresh_panel()
    sent = []
    for _ in range(40):
        page, frames = tick(5)
        assert page == 5 and not any(f.startswith(b"baud") for f in frames)
        parts = [f for f in frames if f.startswith(b'cp0.write("')]
        assert 0 < len(parts) <= 2 and all(len(f) <= 2061 and f.endswith(b'")') for f in parts)
        sent.extend(f[11:-2] for f in parts)
        if b"vis cp0,1" in frames:
            break
    else:
        pytest.fail("Preview never completed")
    assert b"".join(sent) == panel_images.convert(png)
    assert not any(b"cp0" in f for f in tick(5)[1])
    tick(5, 0, 4)
    tick(4, 1, 5)
    assert any(f.startswith(b"cp0.write") for f in tick(5)[1])
    server.library.publish("sample0.gcode", tmp_path / "fixture", "test", ({}, []))
    server.refresh_panel()
    page, frames = tick(5, 1, 4)
    assert page == 4 and not any(f.startswith(b"cp0.write") for f in frames)
    assert not server.panel_response


@pytest.mark.parametrize("replay", ["pictures"], indirect=True)
def test_thumbnail_never_forwards_corrupt_or_stale_serial_text(replay):
    from pathlib import Path

    tick, server, _ = replay
    tick(3, 35, 4)
    tick(4, 1, 5)
    root = Path(server.inbox.name)
    revision = server.library.metadata("sample0.gcode")["uuid"].encode()
    for data in (
        b"b" * 32 + b"0" * 100,
        revision + b'");page 7\xff\xff\xff',
        revision + b"0" * 300000,
    ):
        (root / "preview.colpic").write_bytes(data)
        _, frames = tick(5)
        assert not any(b"cp0.write" in f or b"page 7" in f or b"vis cp0,1" in f for f in frames)
    assert tick(5, 0, 4)[0] == 4


@pytest.fixture
def slots(replay, tmp_path):
    tick, server, status = replay
    status["extruder"]["target"] = status["heater_bed"]["target"] = 0
    status.update(
        {
            "fan": {"speed": 0},
            "fan_generic auxiliary_cooling_fan": {"speed": 0},
            "fan_generic chamber_circulation_fan": {"speed": 0},
            "plus4_box box1": {
                "online": True,
                "present": [False, True, True, False],
                "lane_changes": [0, 1, 3, 0],
                "path_occupied": False,
                "motion_edges": 9,
            },
            "plus4_box_guard": {"state": "disarmed", "slot": None, "latched": False},
            "idle_timeout": {"state": "Ready"},
            "filament_switch_sensor filament": {"enabled": True, "filament_detected": False},
        }
    )
    status["virtual_sdcard"]["file_path"] = None
    status["plus4_handover"]["slot"] = "slot1"
    path = tmp_path / "synthetic.json"
    path.write_text(
        '{"Example Green":{"type":"PLA","filament_vendor":"Example","filament_id":"PLA01","nozzle_temperature":[180,230],"box_temperature_range_high":["0"],"box_temperature_range_low":["0"]}}'
    )
    server.box_view = slicer.box_view.BoxView(path)
    server.control = True
    assert (
        server.invoke(
            "POST",
            "/printer/gcode/script",
            {
                "script": "UPDATE_FILAMENT_INFORMATION FILAMENT=Green COLOR=00FF00 SLOT=1 VENDOR=Example"
            },
        )
        == "ok"
    )
    server.refresh_panel()
    assert tick(3, 34, 35)[0] == 35
    return tick, status


def test_box_panel_view_discards_old_labels_and_returns_to_controls(slots):
    tick, status = slots
    page, frames = tick(35, 13, 114)
    assert page == 114 and b"page 114" in frames
    assert b't6.txt="PLA"' in frames and b"t6.bco=2016" in frames
    assert b"vis t5,0" in frames and b"vis t6,1" in frames and b't13.txt="?"' in frames
    status["plus4_box box1"]["lane_changes"][1] += 2
    page, frames = tick(114, 3)
    assert page == 114 and b't6.txt="?"' in frames and b't6.txt="PLA"' not in frames
    assert tick(114, 1, 35)[0] == 35


def test_box_panel_refuses_wrong_destination_and_mixed_sources(slots):
    tick, status = slots
    status["box_extras"] = {"boxes": []}
    assert tick(35, 13)[0] == 35
    del status["box_extras"]
    with pytest.raises(ValueError, match="Unconfirmed"):
        tick(35, 13, 113)


def test_box_panel_hides_stale_catalog_and_ignores_unsafe_labels(slots, tmp_path):
    from unofficial.handover import panel_files

    tick, status = slots
    view = panel_files.box_lines(status, {"1": [1, 'PLA" bad', "#FFFFFF"]})
    assert 't6.txt="?"' in view and not any("bad" in frame for frame in view)
    assert tick(35, 13, 114)[0] == 114
    (tmp_path / panel_files.CATALOG).unlink()
    assert tick(114, None, 3)[0] == 3


def test_level_requires_explicit_panel_start(tmp_path):
    with pytest.raises(ValueError, match="panel start"):
        slicer.Server(tmp_path, "a" * 64, port=0, control=True, panel_levelling=True)


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["level"], indirect=True)
@pytest.mark.parametrize(
    "mode,expected",
    [("start", "prepare-start"), ("start-auto", "prepare-auto"), ("start-colour", None)],
)
def test_level_needs_separate_print_and_compatible_profile(replay, monkeypatch, mode, expected):
    tick, server, status = replay
    if mode != "start":
        status["plus4_handover"]["colour"] = {"automatic": mode == "start-auto"}
        server.library.publish(
            "sample0.gcode", server.work / "fixture", "native/" + mode + "/" + "0" * 64, ({}, [])
        )
        server.refresh_panel()
    started = []

    def operate(work, action, source, *, staged, panel):
        assert panel == printctl.PanelStart(server.instance, status["plus4_panel"]["instance"], 20)
        staged("tmpsd.gcode")
        started.append(action)

    monkeypatch.setattr(printctl, "operate", operate)
    tick(3, 35, 4)
    assert b"b2.picc=24" in tick(4, 1, 5)[1]
    on = tick(5, 2)[1]
    assert b"b2.picc=25" in on and b"b2.picc2=22" in on and b't2.txt="Level"' in on
    assert b"b2.picc=24" in tick(5, 2)[1]
    tick(5, 2)
    tick(5, 0, 4)
    assert b"b2.picc=24" in tick(4, 1, 5)[1]
    tick(5, 2)
    assert not started and not server.panel_response
    tick(5, 1)
    assert reply(server) == ("accepted" if expected else "declined")
    server.refresh_panel()
    tick(5, 1)
    assert started == ([expected] if expected else [])


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["level"], indirect=True)
def test_level_change_invalidates_preview(replay):
    tick, server, _ = replay
    tick(3, 35, 4)
    tick(4, 1, 5)
    tick(5, 2)
    server.panel_levelling = False
    server.refresh_panel()
    assert tick(5, 1, 4)[0] == 4
    assert not server.panel_response


def test_panel_box_requires_manual_control(tmp_path):
    with pytest.raises(ValueError, match="manual"):
        slicer.Server(tmp_path, "a" * 64, port=0, control=True, panel_box_service=True)


@pytest.fixture
def box_requests(slots, replay, monkeypatch):
    tick, status = slots
    _, server, _ = replay
    status["plus4_handover"].update(panel="connected", colour={"phase": "idle", "standalone": True})
    status["toolhead"] = {"print_time": 15.0}
    status["plus4_box box1"]["path_changes"] = 2
    original = printctl.request
    requests = []

    def client(work, method, **params):
        if method != "plus4/colour":
            return original(work, method, **params)
        requests.append(params)
        return {"phase": "box_start", "operation_slot": params["slot"]}

    monkeypatch.setattr(printctl, "request", client)
    assert tick(35, 13, 114)[0] == 114
    return tick, server, status, requests


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["box"], indirect=True)
@pytest.mark.parametrize("widget,lane", [(2, 1), (3, 1), (3, 2), (4, 1)])
def test_panel_box_two_distinct_presses(box_requests, widget, lane):
    tick, server, status, requests = box_requests
    assert not server.panel_start
    if widget == 2:
        status["plus4_handover"]["colour"]["eject_slots"] = ["slot1"]
        tick(114)
    if widget == 4:
        status["plus4_box_guard"].update(state="armed", slot="slot1")
        tick(114)
    field = "t6" if lane == 1 else "t13"
    assert f'{field}.txt="Sel {lane + 1}"'.encode() in tick(114, 11 + lane)[1]
    assert not requests
    tick(114, widget)
    for _ in range(100):
        if server.panel_response:
            break
        time.sleep(0.01)
    assert server.panel_response[1:] == ["accepted"]
    tick(114, widget)
    assert len(requests) == 1
    req = requests[0]
    assert req["instance"] == "a" * 32 and req["panel"] == "c" * 32
    assert (
        req["action"] == {2: "panel-box-eject", 3: "panel-box-load", 4: "panel-box-unload"}[widget]
    )
    assert req["slot"] == f"slot{lane}" and req["print_time"] == 15
    assert req["evidence"]["lane_changes"] == [0, 1, 3, 0]


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["box"], indirect=True)
@pytest.mark.parametrize(
    "change",
    [
        "unselected",
        "eject",
        "external",
        "box2",
        "stale",
        "counter",
        "path",
        "encoder",
        "tool",
        "panel",
        "busy",
        "wrong_lane",
        "offline",
        "empty",
        "bridge",
    ],
)
def test_panel_box_discards_selection(box_requests, change):
    tick, server, status, requests = box_requests
    box = status["plus4_box box1"]
    if change != "unselected":
        tick(114, 12)
    if change in ("eject", "external", "box2", "empty"):
        tick(114, {"eject": 2, "external": 10, "box2": 17, "empty": 11}[change])
    elif change == "stale":
        for _ in range(11):
            tick(114)
    elif change == "counter":
        box["lane_changes"][1] += 2
    elif change == "path":
        box["path_changes"] += 2
    elif change == "encoder":
        box["motion_edges"] += 1
    elif change == "tool":
        status["toolhead"]["print_time"] += 1
    elif change == "panel":
        status["plus4_panel"] = {**status["plus4_panel"], "instance": "d" * 32}
    elif change == "busy":
        status["plus4_handover"]["colour"]["phase"] = "box_feed"
    elif change == "offline":
        status["plus4_handover"]["panel"] = "fault"
    elif change == "bridge":
        server.panel_box_service = False
        server.refresh_panel()
    tick(114, 4 if change == "wrong_lane" else 3)
    tick(114, 3)
    time.sleep(0.03)
    assert not requests and not server.panel_response


def test_panel_box_read_only_by_default(box_requests):
    tick, _, _, requests = box_requests
    assert b't6.txt="PLA"' in tick(114, 12)[1]
    tick(114, 3)
    assert not requests


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["box"], indirect=True)
@pytest.mark.parametrize(
    "event",
    [
        bytes([101, 114, 10, 0]) + END,
        bytes([101, 114, 12, 0]) + END + bytes([101, 114, 3, 1]) + END,
    ],
)
def test_panel_box_ambiguous_events_cancel_selection(box_requests, event):
    tick, server, _, requests = box_requests
    tick(114, 12)
    assert b't6.txt="Sel 2"' not in tick(114, event)[1]
    tick(114, 3)
    time.sleep(0.04)
    assert not requests and not server.panel_response


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["box"], indirect=True)
def test_panel_box_progress_and_fault_are_not_load_confirmation(box_requests):
    tick, _, status, requests = box_requests
    colour = status["plus4_handover"]["colour"]
    colour.update(phase="box_heat", operation_slot="slot1")
    assert b't6.txt="Heat"' in tick(114, 12)[1]
    colour.update(phase="box_purge")
    assert b't6.txt="Purge"' in tick(114, 3)[1]
    colour.update(phase="fault", operation_slot=None, fault_phase="box_purge")
    assert b't6.txt="Check"' in tick(114, 3)[1]
    assert not requests


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["box"], indirect=True)
def test_panel_service_denies_file_start_and_old_box_request(box_requests):
    tick, server, _, requests = box_requests
    tick(114, 12)
    assert b't6.txt="Sel 2"' in tick(114, bytes([101, 114, 12, 0]) + END)[1]
    tick(114, 3)
    for _ in range(100):
        if server.panel_response:
            break
        time.sleep(0.01)
    assert len(requests) == 1
    req = requests[0]
    server.panel_request(
        json.dumps(["d" * 32, req["sample"], "c" * 32, req["action"], req["slot"], req["evidence"]])
    )
    assert server.panel_response == ["d" * 32, "declined"]
    tick(114)
    server.panel_request(
        json.dumps(
            [
                "e" * 32,
                req["sample"] + 1,
                "c" * 32,
                "sample0.gcode",
                server.library.metadata("sample0.gcode")["uuid"],
                "start",
                None,
            ]
        )
    )
    assert server.panel_response == ["e" * 32, "declined"]
    assert len(requests) == 1


def test_panel_reload_requires_control(tmp_path):
    with pytest.raises(ValueError, match="control"):
        slicer.Server(tmp_path, "b" * 64, port=0, panel_reload=True)


@pytest.fixture
def setting(slots, replay, monkeypatch):
    tick, status = slots
    _, server, _ = replay
    colour = {"phase": "idle", "automatic": True, "auto_reload": True}
    status["plus4_handover"].update(colour=colour, panel="connected")
    original = printctl.request
    calls = []

    def client(work, method, **params):
        if method != "plus4/colour":
            return original(work, method, **params)
        calls.append(params)
        colour["auto_reload"] = params["enable"] == "1"
        return colour

    monkeypatch.setattr(printctl, "request", client)
    assert tick(35, 13, 114)[0] == 114
    return tick, server, colour, calls


def test_panel_reload_view_is_read_only(setting):
    tick, _, colour, calls = setting
    page, frames = tick(114, 20, 133)
    assert page == 133 and b"b5.picc=403" in frames and b"b5.picc2=403" in frames
    assert b"vis b3,0" in frames and b"vis b4,0" in frames
    for widget in (4, 5, 6):
        assert tick(133, widget)[0] == 133
    assert not calls and colour["auto_reload"]
    colour["auto_reload"] = None
    assert b"vis b5,0" in tick(133, 6)[1]
    assert tick(133, 2, 114)[0] == 114
    assert tick(114, 20, 133)[0] == 133
    assert tick(133, 1, 35)[0] == 35


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["reload"], indirect=True)
def test_panel_reload_tracks_actual_setting_and_denies_stale_presses(setting):
    tick, server, colour, calls = setting
    assert not server.panel_start and not server.manual_controls
    tick(114, 20, 133)
    colour["auto_reload"] = False
    assert b"b5.picc=402" in tick(133, 6)[1]
    colour["phase"] = "box_start"
    tick(133, 6)
    colour["phase"] = "idle"
    tick(133, 6)
    for widget in (4, 5):
        tick(133, widget)
    time.sleep(0.04)
    assert not calls
    for i in range(2):
        server.panel_response = []
        tick(133, 6)
        for _ in range(100):
            if server.panel_response:
                break
            time.sleep(0.01)
        assert server.panel_response[1:] == ["accepted"]
        assert len(calls) == i + 1 and calls[i]["enable"] == str(1 - i)
        assert calls[i]["panel"] == "c" * 32 and calls[i]["action"] == "panel-reload"
        server.refresh_panel()
        assert f"b5.picc={403 - i}".encode() in tick(133, 6)[1]
        assert len(calls) == i + 1


@pytest.mark.parametrize("widget", [2, 3, 4, 71, 72, 73, 74])
def test_reader_only_selection_cannot_move_a_lane(widget):
    from unofficial.handover.panel_files import BoxSelection

    state = {
        "plus4_handover": {"panel": "connected", "reader_map": "1122", "colour": None},
        "plus4_box_guard": {"latched": False, "slot": None, "state": "disarmed"},
        "plus4_box box1": {
            "present": [False, True, False, False],
            "lane_changes": [0, 1, 0, 0],
            "motion_edges": 0,
            "path_changes": 0,
        },
        "plus4_panel": {"instance": "a" * 32},
        "toolhead": {"print_time": 2},
        "virtual_sdcard": {"file_path": None},
    }
    catalog = SimpleNamespace(box_route="test", materials={}, response=[])
    selection = BoxSelection()
    selection.update(state, catalog, {}, 1)
    assert selection.update(state, catalog, {"widget": 12}, 2) == (1, "Sel 2")
    selection.update(state, catalog, {"widget": widget}, 3)
    if widget < 71:
        assert selection.request is None
    else:
        assert selection.message(3, widget)[3:5] == ["panel-box-tag", "slot1"]


def test_read_only_panel_shows_insert_and_keeps_fault_after_lane_loss(slots):
    tick, status = slots
    colour = status["plus4_handover"]["colour"] = {
        "phase": "box_insert_wait",
        "operation_slot": "slot1",
    }
    assert b't6.txt="Wait"' in tick(35, 13, 114)[1]
    for phase, label in [
        ("box_insert", "Insert"),
        ("box_insert_back", "Park"),
        ("box_insert_settle", "Wait"),
    ]:
        colour["phase"] = phase
        assert f't6.txt="{label}"'.encode() in tick(114, 12)[1]
    status["plus4_box box1"]["present"][1] = False
    colour.update(
        phase="fault", operation_slot=None, fault_slot="slot1", fault_phase="box_insert_back"
    )
    frames = tick(114, 3)[1]
    assert b't6.txt="Check"' in frames and b"vis t6,1" in frames and b"t6.bco=63488" in frames
    assert b't13.txt="?"' in frames and b"vis t5,0" in frames
    colour.update(phase="idle", fault_slot=None, fault_phase=None)
    assert b"vis t6,0" in tick(114, 12)[1]


@pytest.mark.parametrize("passive", [False, True])
def test_external_spool_page_follows_assignment_and_rejects_stale_label(
    slots, replay, passive, tmp_path
):
    tick, status = slots
    _, server, _ = replay
    status["plus4_handover"]["slot"] = None
    if not passive:
        status["plus4_handover"]["uart_only"] = True
        del status["plus4_box box1"]
        del status["plus4_box_guard"]
        server.box_view = slicer.box_view.BoxView(tmp_path / "synthetic.json")
    page = 114 if passive else 113
    switch = status["filament_switch_sensor filament"]
    switch["filament_detected"] = True
    command = "UPDATE_FILAMENT_INFORMATION SLOT=16 FILAMENT=Green COLOR=ff0000 VENDOR=Example"

    def assign():
        assert server.invoke("POST", "/printer/gcode/script", {"script": command}) == "ok"
        server.refresh_panel()

    assign()
    observed, frames = tick(35, 13, page)
    assert observed == page and b't1.txt="PLA"' in frames and b"t1.bco=63488" in frames
    for widget in (2, 3, 4, 6, 10):
        assert tick(page, widget)[0] == page
        assert not server.panel_response
    switch["filament_detected"] = False
    assert b't1.txt="Empty"' in tick(page)[1]
    switch["filament_detected"] = True
    assert b't1.txt="?"' in tick(page)[1]
    assign()
    assert b't1.txt="PLA"' in tick(page)[1]
    if passive:
        status["plus4_box box1"]["path_occupied"] = True
        assert b't1.txt="?"' in tick(page)[1]
    assert tick(page, 1, 35)[0] == 35


def test_external_spool_page_requires_confirmed_topology_and_switch(slots):
    tick, status = slots
    del status["plus4_box box1"]
    del status["plus4_box_guard"]
    assert tick(35, 13)[0] == 35
    status["plus4_handover"]["slot"] = None
    switch = status["filament_switch_sensor filament"]
    switch["enabled"] = False
    assert tick(35, 13)[0] == 35
    switch["enabled"] = True
    assert tick(35, 13)[0] == 35
    status["plus4_handover"]["uart_only"] = True
    assert tick(35, 13, 113)[0] == 113
    assert b't1.txt="Empty"' in tick(113, bytes([101, 35, 13, 0]) + END)[1]
    switch["enabled"] = False
    assert tick(113, None, 3)[0] == 3


@pytest.mark.skipif(os.name != "posix", reason="Linux media and panel socket")
@pytest.mark.parametrize("replay", ["logs"], indirect=True)
@pytest.mark.parametrize("fault", ["ok", "absent", "link", "mismatch", "storage", "stale"])
def test_export_diagnostics_from_confirmed_settings_page(replay, tmp_path, monkeypatch, fault):
    tick, server, status = replay
    media = tmp_path / "media"
    media.mkdir()
    status["plus4_handover"]["panel"] = "connected"
    status["print_stats"]["filename"] = "sensitive.gcode"
    status["webhooks"]["state_message"] = "sensitive"
    status["plus4_run_log"] = {
        "version": 1,
        "storage": "ready",
        "recent": [["d" * 32, "tmpabcde123.gcode", "completed", 1720000000, 15, 10, 22]],
    }
    if fault != "absent":
        monkeypatch.setattr(slicer.usb, "mounted", lambda fd: True)
    if fault == "link":
        (media / "QD_Log").symlink_to(tmp_path, target_is_directory=True)
    if fault == "storage":

        def fail(fd, content):
            raise OSError("Disk full")

        monkeypatch.setattr(slicer.usb, "write_diagnostics", fail)
    page, frames = tick(3, 37, 29)
    assert page == 29 and b"page 29" in frames
    assert tick(29, 7)[0] == 29 and tick(29, 8)[0] == 29 and not server.panel_response
    if fault == "mismatch":
        status["plus4_panel"]["instance"] = "f" * 32
        assert tick(29, 6, 3)[0] == 3 and not server.panel_response
        return
    if fault == "stale":
        server.panel_stamp = 999
    assert tick(29, 6)[0] == 29
    assert reply(server) == ("accepted" if fault == "ok" else "declined")
    server.refresh_panel()
    expected = 51 if fault == "ok" else 52
    assert tick(29, 6, expected)[0] == expected
    assert tick(expected, 0, 3)[0] == 3
    files = list(tmp_path.rglob("plus4-*.json"))
    if fault != "ok":
        assert not files
        return
    [report] = files
    assert report.parent == media / "QD_Log"
    text = report.read_text()
    for token in ("sensitive", "tmpabcde123", "d" * 32, "a" * 32, "c" * 32):
        assert token not in text
    data = json.loads(text)
    assert data["outcomes"] == {"completed": 1}
    assert data["temperatures"]["extruder"] == 22 and data["mqtt"] == "disabled"
    assert data["print_state"] == "standby"


@pytest.mark.parametrize("button,armed", [(0, False), (0, True), (1, False), (1, True)])
def test_interruption_display_requires_current_release(replay, monkeypatch, button, armed):
    tick, _, status = replay
    status["plus4_handover"]["panel"] = "connected"
    status["toolhead"] = {"print_time": 5.5}
    permit = "e" * 32 if armed else ""
    status["plus4_recovery"] = {"offer": "d" * 32, "permit": permit}
    calls = []
    read = printctl.request

    def send(work, method, **args):
        if method != "plus4/power_loss":
            return read(work, method, **args)
        calls.append(args)
        return {"accepted": args["action"]}

    monkeypatch.setattr(printctl, "request", send)
    assert tick(3, None, 56)[0] == 56
    assert tick(56, 2)[0] == 56
    assert tick(56, bytes([101, 56, button, 0]) + END)[0] == 56
    assert not calls
    assert tick(56, button, 3)[0] == 3
    assert tick(3, bytes([101, 56, button, 0]) + END)[0] == 3
    assert tick(3)[0] == 3
    if button or armed:
        assert calls == [
            {
                "action": "panel-discard" if button else "panel-resume",
                "offer": "d" * 32,
                "permit": permit,
                "panel": "c" * 32,
                "instance": "a" * 32,
                "sample": 15,
                "print_time": 5.5,
                "timeout": 1.5,
            }
        ]
    else:
        assert not calls
        status["plus4_recovery"]["permit"] = "f" * 32
        assert tick(3, None, 56)[0] == 56


@pytest.mark.parametrize("change", ["expired", "armed", "job", "wrong-page", "sleep", "renew"])
def test_interruption_display_drops_racing_touch(replay, change):
    tick, _, status = replay
    status["plus4_handover"]["panel"] = "connected"
    status["toolhead"] = {"print_time": 5.5}
    point = status["plus4_recovery"] = {"offer": "d" * 32, "permit": "e" * 32}
    if change == "armed":
        point["permit"] = ""
    assert tick(3, None, 56)[0] == 56
    if change == "wrong-page":
        with pytest.raises(ValueError, match="destination"):
            tick(56, 0, 17)
    elif change == "sleep":
        assert tick(56, bytes([101, 56, 0, 1]) + END + b"\x86" + END)[0] == 56
        assert tick(56, b"\x87" + END, 3)[0] == 3
    else:
        if change == "job":
            del status["plus4_recovery"]
        else:
            point["permit"] = "" if change == "expired" else "f" * 32
        assert tick(56, 0, 3)[0] == 3


@pytest.mark.parametrize("state,page", [("standby", 44), ("cancelled", 45)])
def test_fault_display_tracks_current_box_failure(replay, state, page):
    tick, server, status = replay
    status["print_stats"].update(state=state, filename="private.gcode")
    service = status["plus4_handover"]
    fault = {
        "phase": "fault",
        "fault_id": "d" * 32,
        "fault_phase": "purging",
        "fault_slot": "slot2",
        "reason": 'private"\\xFF',
    }
    service.update(panel="connected", colour=fault)
    shown, frames = tick(3, None, page)
    assert shown == page and b't0.txt="Box lane 3 - Purge stopped"' in frames
    assert b"private" not in b"".join(frames)
    assert tick(page)[0] == page
    assert tick(page, bytes([101, page, 0, 0]) + END)[0] == page
    fault.update(fault_id="e" * 32, fault_phase="cutting", fault_slot="slot0")
    shown, frames = tick(page, 0)
    assert shown == page and b't0.txt="Box lane 1 - Cut stopped"' in frames
    assert tick(page, 0, 3)[0] == 3
    assert tick(3, bytes([101, page, 0, 0]) + END)[0] == 3
    assert tick(3)[0] == 3
    assert fault["phase"] == "fault" and not server.panel_response
    fault.update(fault_id="f" * 32, fault_phase='tmp"private', fault_slot="bad")
    assert b't0.txt="Box service stopped"' in tick(3, None, page)[1]
    service["colour"] = None
    assert tick(page, None, 3)[0] == 3


def test_fault_display_sleep_and_new_job(replay):
    tick, _, status = replay
    service = status["plus4_handover"]
    service.update(
        panel="connected",
        preparation={"phase": "fault", "step": "mesh"},
        preparation_fault_id="e" * 32,
    )
    assert b't0.txt="Bed mesh stopped"' in tick(3, None, 44)[1]
    assert not tick(44, b"\x86" + END)[1]
    assert tick(44, b"\x87" + END, 3)[0] == 3
    assert tick(3, None, 44)[0] == 44
    assert tick(44, 0, 3)[0] == 3
    assert tick(3)[0] == 3
    service["preparation_fault_id"] = "f" * 32
    assert tick(3, None, 44)[0] == 44
    service["preparation"] = {"phase": "started", "step": None}
    status["plus4_panel"]["job"] = 1
    status["print_stats"].update(state="printing", filename="job.gcode", print_duration=1)
    status["extruder"]["target"] = 205
    status["heater_bed"]["target"] = 55
    status["plus4_job"] = {"checked": True, "ok": True}
    status["virtual_sdcard"].update(is_active=True, progress=0.5)
    assert tick(44, 0, 17)[0] == 17


def test_fault_display_refuses_changed_panel(replay):
    tick, _, status = replay
    status["plus4_handover"].update(
        panel="connected", slot="slot1", feed={"phase": "fault"}, feed_fault_id="e" * 32
    )
    assert b't0.txt="Box lane 2 - Feed stopped"' in tick(3, None, 44)[1]
    status["plus4_panel"]["instance"] = "f" * 32
    with pytest.raises(ValueError, match="changed"):
        tick(44, 0)


def test_fault_display_refuses_unconfirmed_destination(replay):
    tick, _, status = replay
    status["plus4_handover"].update(panel="connected", feed={"phase": "fault"})
    with pytest.raises(ValueError, match="Unconfirmed"):
        tick(3, None, 45)


def test_fault_display_acknowledges_only_the_current_incident(replay):
    tick, _, status = replay
    service = status["plus4_handover"]
    service.update(
        panel="connected",
        feed={"phase": "fault"},
        feed_fault_id="e" * 32,
        preparation={"phase": "fault", "step": "preflight"},
        preparation_fault_id="b" * 32,
    )
    assert b't0.txt="Box - Feed stopped"' in tick(3, None, 44)[1]
    assert tick(44, 0, 3)[0] == 3
    assert b't0.txt="Job check stopped"' in tick(3, None, 44)[1]
    assert tick(44, 0, 3)[0] == 3
    assert tick(3)[0] == 3
    service["feed_fault_id"] = "a" * 32
    assert tick(3, None, 44)[0] == 44
    assert tick(44, bytes([101, 44, 0, 1]) + END + bytes([101, 44, 0, 0]) + END, 3)[0] == 3
    assert tick(3)[0] == 3


def test_diagnostics_unavailable_by_default(replay):
    tick, _, _ = replay
    assert tick(3, 37)[0] == 3


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["restarts"], indirect=True)
@pytest.mark.parametrize("widget,reason", [(7, "restart"), (8, "firmware_restart")])
@pytest.mark.parametrize("case", ["ok", "warm", "stale", "changed", "sealed"])
def test_panel_restart_is_local_and_cold(replay, monkeypatch, widget, reason, case):
    tick, server, status = replay
    calls = []
    original = printctl.request

    def check(work, method, **options):
        if method == "plus4/ownership":
            if case == "changed":
                status["plus4_panel"]["instance"] = "d" * 32
            return {"idle": case != "warm", "sealed": case == "sealed", "profile": "0" * 64}
        if method == "plus4/panel_restart":
            calls.append(options)
            return {"accepted": options["reason"]}
        return original(work, method, **options)

    monkeypatch.setattr(printctl, "request", check)
    monkeypatch.setattr(server, "shutdown", lambda: None)
    page, frames = tick(3, 37, 29)
    assert page == 29 and b"vis b6,0" in frames and b"vis b7,1" in frames and b"vis b8,1" in frames
    assert tick(29, 6)[0] == 29 and not server.panel_response
    assert not server.client_restarts
    with pytest.raises(slicer.Failure):
        server.invoke("POST", "/printer/restart", {}, caller=SimpleNamespace(admin=True))
    if case == "stale":
        server.panel_stamp = 999
    assert tick(29, widget)[0] == 29
    assert reply(server) == ("accepted" if case == "ok" else "declined")
    if case == "ok":
        assert calls == [
            {
                "instance": "a" * 32,
                "profile": "0" * 64,
                "panel": "c" * 32,
                "reason": reason,
                "sample": 14,
                "timeout": 5,
            }
        ]
        assert server.restarting == ("a" * 32, "0" * 64, reason)
        assert tick(29, widget)[0] == 29
        assert len(calls) == 1
    else:
        assert not calls and not server.restarting
        if case != "changed":
            server.refresh_panel()
            assert tick(29)[0] == 29


def test_panel_restart_requires_explicit_control_and_library(tmp_path):
    for opts in ({"control": True}, {"library": tmp_path}):
        with pytest.raises(ValueError, match="restart"):
            slicer.Server(tmp_path, "a" * 64, port=0, panel_restarts=True, **opts)


@pytest.mark.skipif(os.name != "posix", reason="Linux media and panel socket")
@pytest.mark.parametrize("replay", ["logs"], indirect=True)
def test_diagnostic_ack_timeout_does_not_resubmit(replay, monkeypatch):
    tick, _, status = replay
    status["plus4_handover"]["panel"] = "connected"
    sent = []
    monkeypatch.setattr(accessories.panel_files, "send_box", lambda *args: sent.append(args[-1]))
    assert tick(3, 37, 29)[0] == 29
    assert tick(29, 6)[0] == 29
    for _ in range(9):
        assert tick(29, 6)[0] == 29
    assert tick(29, 6, 52)[0] == 52
    assert len(sent) == 1 and sent[0][3:] == ["panel-diagnostics", True]


def test_read_only_network_page_uses_fresh_approved_ips(replay, monkeypatch):
    tick, server, _ = replay
    from unofficial.handover import dashboard

    def link(name, ip):
        return {
            "ifname": name,
            "link_type": "ether",
            "operstate": "UP",
            "address": "02:00:00:00:00:01",
            "addr_info": [{"family": "inet", "local": ip}],
        }

    records = [link("eth0", "192.0.2.2"), link("wlan0", "192.0.2.3"), link("other", "192.0.2.4")]
    monkeypatch.setattr(dashboard, "ip_snapshot", lambda: json.dumps(records))
    assert tick(3, 1)[0] == 3
    server.host = dashboard.Host(["eth0", "wlan0", "other"])
    server.panel_network = True
    server.refresh_panel()
    page, frames = tick(3, 1, 62)
    assert page == 62 and b't7.txt="192.0.2.3"' in frames
    assert b"vis b10,0" in frames and b"vis b20,0" in frames
    assert not any(b"02:00:" in line or b"192.0.2.4" in line for line in frames)
    page, frames = tick(62, 7)
    assert page == 62 and b't7.txt="192.0.2.2"' in frames
    records.pop(0)
    server.host.network_due = 0
    server.refresh_panel()
    assert b't7.txt="NULL"' in tick(62)[1]
    assert b't7.txt="192.0.2.3"' in tick(62, 6)[1]
    for widget in (2, 8, 10, 20, 21, 22):
        assert tick(62, widget)[0] == 62
    assert tick(62, 33, 3)[0] == 3
    assert not server.panel_response


def test_panel_network_requires_a_named_printer_interface(tmp_path):
    with pytest.raises(ValueError, match="eth0"):
        slicer.Server(tmp_path, "a" * 64, port=0, panel_network=True, network_interfaces=["lo"])


def test_panel_wifi_is_explicit(tmp_path):
    with pytest.raises(ValueError, match="--panel-wifi"):
        slicer.Server(tmp_path, "a" * 64, port=0, wifi_save=True)
    with pytest.raises(ValueError, match="wlan0"):
        slicer.Server(
            tmp_path,
            "a" * 64,
            port=0,
            wifi=True,
            panel_network=True,
            control=True,
            network_interfaces=["eth0"],
        )


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["wifi"], indirect=True)
@pytest.mark.parametrize(
    "outcome", ["success", "failure", "changed", "wrong", "expired", "connected", "cancel"]
)
def test_panel_wifi_session(replay, monkeypatch, outcome):
    import hashlib

    tick, server, status = replay
    calls = []

    def scan(request, panel):
        server.wifi.until = time.monotonic() + 120
        server.wifi.snapshot = {
            "id": request,
            "names": [f"Shop {n}" for n in range(6)],
            "available": outcome != "connected",
            "connected": "Shop 0" if outcome == "connected" else None,
        }

    def join(panel, request, index, key, guard):
        guard()
        calls.append((panel, request, index, key))
        if outcome == "failure":
            raise ValueError

    monkeypatch.setattr(server.wifi, "scan", scan)
    monkeypatch.setattr(server.wifi, "join", join)
    assert b"vis b8,1" in tick(3, 1, 62)[1]
    assert tick(62, 8, 22)[0] == 22
    assert reply(server) == "accepted"
    server.refresh_panel()
    revision = server.wifi.snapshot["id"]
    server.panel_response = []
    assert b'wifit1.txt="Shop 0"' in tick(22)[1]
    if outcome == "connected":
        server.wifi.snapshot["forget"] = True
        monkeypatch.setattr(
            server.wifi, "remove", lambda panel, revision, guard: calls.append((panel, revision))
        )
        server.host.network = {
            "wlan0": {
                "ip_addresses": [
                    {"family": "ipv4", "is_link_local": False, "address": "192.0.2.44"}
                ]
            }
        }
        server.refresh_panel()
        # Changing a cached row cannot enable a newly visible destructive control.
        assert tick(22, 17, 27)[0] == 27
        assert not calls
        assert tick(27, 0, 22)[0] == 22
        assert reply(server) == "accepted"
        server.wifi.snapshot["forget"] = True
        server.refresh_panel()
        assert b"vis b17,1" in tick(22)[1]
        assert tick(22, 12)[0] == 22
        assert b't10.txt="Shop 0"' in tick(22, 10, 62)[1]
        server.panel_response = []
        assert tick(62, 8, 22)[0] == 22
        assert reply(server) == "accepted"
        server.wifi.snapshot["forget"] = True
        revision = server.wifi.snapshot["id"]
        server.refresh_panel()
        tick(22)
        assert tick(22, 17, 111)[0] == 111 and not calls
        assert tick(111, 1, 22)[0] == 22 and not calls
        assert tick(22, 17, 111)[0] == 111
        server.panel_response = []
        assert tick(111, 0)[0] == 111
        assert reply(server) == "accepted"
        assert calls == [("c" * 32, revision)]
        server.refresh_panel()
        assert tick(111, None, 22)[0] == 22
        return
    assert b'wifit1.txt="Shop 5"' in tick(22, 8)[1]
    assert tick(22, 12)[0] == 22
    assert b't0.txt="Shop 5"' in tick(22, 11, 23)[1]
    if outcome == "cancel":
        assert tick(23, 0, 22)[0] == 22
        assert tick(22, 10, 62)[0] == 62
        assert not calls
        return
    if outcome == "changed":
        server.wifi.snapshot["id"] = "e" * 32
        server.refresh_panel()
    if outcome == "expired":
        status["plus4_handover"]["panel"] = "offline"
    keyboard = bytes([112, 22, 12 if outcome == "wrong" else 11]) + b"example input" + END
    if outcome in ("changed", "wrong", "expired"):
        assert tick(23, keyboard, 27)[0] == 27
        assert not calls and not server.panel_response
        return
    page, frames = tick(23, keyboard, 24)
    assert page == 24 and not any(b"example input" in frame for frame in frames)
    assert reply(server) == ("accepted" if outcome == "success" else "declined")
    key = hashlib.pbkdf2_hmac("sha1", b"example input", b"Shop 5", 4096, 32).hex()
    assert calls == [("c" * 32, revision, 5, key)]
    server.refresh_panel()
    data = (server.work / slicer.catalog.CATALOG).read_bytes()
    assert b"example input" not in data and key.encode() not in data
    destination = 62 if outcome == "success" else 27
    assert tick(24, None, destination)[0] == destination


@pytest.mark.parametrize("bad", ['192.0.2.1"', "192.0.2.1\npage 8", "fe80::1", 1234])
def test_panel_network_rejects_invalid_display_value(replay, bad):
    tick, server, _ = replay
    from unofficial.handover import panel_files

    panel_files.publish(server.work, server.instance, server.library, network={"eth0": bad})
    assert tick(3, 1)[0] == 3


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["logs"], indirect=True)
def test_network_and_diagnostic_tabs_require_their_own_gestures(replay, monkeypatch):
    from unofficial.handover import dashboard

    tick, server, status = replay
    status["plus4_handover"]["panel"] = "connected"
    server.panel_network = True
    server.host = dashboard.Host(["eth0"])
    monkeypatch.setattr(dashboard, "ip_snapshot", lambda: "[]")
    server.refresh_panel()
    page, frames = tick(3, 1, 62)
    assert page == 62 and b"vis b6,0" in frames and b"vis b7,1" in frames
    assert tick(62, 6)[0] == 62 and not server.panel_response
    assert tick(62, 2, 29)[0] == 29
    assert tick(29, 1, 62)[0] == 62
    assert tick(62, 33, 3)[0] == 3
    assert not server.panel_response


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["updates"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "back",
        "expired",
        "changed",
        "rollback",
        "during-hold",
        "declined",
        "hot",
        "wrong-version",
        "disconnected",
        "busy",
        "immediate",
        "new-bridge",
        "timeout",
        "lost",
        "corrupt",
        "long",
        "current",
        "repeated",
    ],
)
def test_panel_update(replay, monkeypatch, case):
    tick, server, status = replay
    path = server.updates.path
    inventory = json.loads(path.read_text())
    row = inventory["system"]
    calls = []
    original = printctl.request

    def save():
        path.write_text(json.dumps(inventory))

    def endpoint(work, method, **kw):
        if method == "plus4/ownership":
            return {"profile": "0" * 64, "idle": case != "hot", "sealed": False}
        if method == "plus4/panel_hold":
            assert kw["instance"] == "a" * 32 and kw["panel"] == "c" * 32
            calls.append("hold")
            if case == "declined":
                raise RuntimeError("Changed panel")
            if case == "during-hold":
                row["remote_version"] = "1.2"
                save()
            return {"held": kw["ticket"]}
        if method == "plus4/reject_power":
            calls.append("release")
            return {"released": True}
        return original(work, method, **kw)

    def installer(*args, **kw):
        assert args[0] == "--user" and args[-1] == "plus4-update-system.service"
        if args[1] == "show":
            return "LoadState=loaded\nType=oneshot\nActiveState=inactive\nRemainAfterExit=no\n"
        assert args[1] == "start" and kw == {"timeout": 180}
        calls.append("install")
        if case == "timeout":
            raise subprocess.TimeoutExpired("installer", 180)
        row.update(version="1.7" if case == "wrong-version" else "1.1", rollback_version="1.0")
        save()

    monkeypatch.setattr(slicer, "systemctl", installer)
    monkeypatch.setattr(printctl, "request", endpoint)
    if case in ("corrupt", "long", "current"):
        row["remote_version"] = {"corrupt": 'a"b', "long": "x" * 40, "current": "1.0"}[case]
        save()
        server.refresh_panel()
    page, frames = tick(3, 37, 32)
    assert page == 32 and b"vis b7,0" in frames
    assert tick(32, 7)[0] == 32
    if case in ("corrupt", "long"):
        assert b"vis b6,0" in frames and tick(32, 6)[0] == 32
        assert not calls
        return
    assert b't6.txt="1.0"' in frames and b"vis b6,1" in frames
    page, frames = tick(32, 6, 66)
    assert page == 66 and b"vis b6,0" in frames
    if case == "immediate":
        assert b"vis b6,0" in tick(66, 6)[1] and not calls
        return
    assert tick(66, bytes([101, 32, 6, 0]) + END)[0] == 66
    page, frames = tick(66)
    if case == "current":
        assert b"vis b6,0" in frames and b't8.txt="Up to date"' in frames
        assert tick(66, 6)[0] == 66 and not calls
        return
    assert b't7.txt="Install 1.1?"' in frames and b"vis b6,1" in frames
    if case == "back":
        assert tick(66, 7, 32)[0] == 32 and not calls
        return
    if case == "expired":
        for _ in range(31):
            tick(66)
        assert b"vis b6,0" in tick(66, 6)[1] and not calls
        return
    if case == "disconnected":
        status["plus4_handover"]["panel"] = "disconnected"
        assert tick(66, 6, 3)[0] == 3 and not calls
        return
    if case == "busy":
        with server.updates.lock:
            server.refresh_panel()
        assert b"vis b6,0" in tick(66, 6)[1] and not calls
        return
    if case == "new-bridge":
        server.updates = slicer.updates.Manager(path, server.events)
        server.refresh_panel()
        assert b"vis b6,0" in tick(66, 6)[1] and not calls
        return
    if case in ("changed", "rollback"):
        row["rollback_version" if case == "rollback" else "remote_version"] = "1.3"
        save()
    if case == "lost":
        sent = []
        monkeypatch.setattr(accessories.panel_files, "send_box", lambda *a: sent.append(a[-1]))
    assert b"vis b6,0" in tick(66, 6)[1]
    if case == "lost":
        tick(66, 6)
        assert len(sent) == 1 and not calls
        return
    success = case in ("success", "repeated")
    assert reply(server) == ("accepted" if success else "declined")
    server.refresh_panel()
    page, frames = tick(66, 6)
    assert page == 66 and b"vis b6,0" in frames
    assert (b't8.txt="Installed"' if success else b't8.txt="Check host"') in frames
    if case == "repeated":
        tick(66, 6)
        assert b't6.txt="1.1"' in tick(66, 7, 32)[1]
    assert calls == {
        "hot": [],
        "changed": [],
        "rollback": [],
        "declined": ["hold"],
        "during-hold": ["hold", "release"],
        "timeout": ["hold", "install"],
    }.get(case, ["hold", "install", "release"])
    assert server.power_pending == (case == "timeout")


def test_panel_update_requires_independent_permission(tmp_path):
    with pytest.raises(ValueError, match="update"):
        slicer.Server(tmp_path, "a" * 64, port=0, panel_updates=True, control=True)


def test_read_only_settings_tabs_and_navigation(replay, monkeypatch):
    from unofficial.handover import control, dashboard

    tick, server, status = replay
    status["extruder"]["target"] = status["heater_bed"]["target"] = 0
    for fan in ("fan", "fan_generic auxiliary_cooling_fan", "fan_generic chamber_circulation_fan"):
        status[fan] = {"speed": 0}
    server.host = dashboard.Host(["eth0"])
    server.panel_network = True
    monkeypatch.setattr(dashboard, "ip_snapshot", lambda: "[]")
    server.refresh_panel()
    assert tick(3, 1, 62)[0] == 62
    page, frames = tick(62, 4, 32)
    assert page == 32 and f't6.txt="Base {control.VERSION}"'.encode() in frames
    assert b"vis b7,0" in frames and b"vis b6,0" in frames
    assert tick(32, bytes([101, 62, 4, 0]) + END)[0] == 32
    for widget in (2, 6, 7):
        assert tick(32, widget)[0] == 32
    assert tick(32, 3, 31)[0] == 31
    assert tick(31, 0, 21)[0] == 21
    assert tick(21, 1, 62)[0] == 62
    assert tick(62, 34, 35)[0] == 35
    assert tick(35, 33, 3)[0] == 3
    assert tick(3, 37, 32)[0] == 32
    page, frames = tick(32, 35, 4)
    assert page == 4 and b't0.txt="jobs"' in frames
    assert tick(4, 33, 3)[0] == 3
    assert not server.panel_response


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["logs"], indirect=True)
def test_settings_tab_changes_do_not_dispatch_or_abandon_export(replay, monkeypatch):
    tick, server, status = replay
    status["plus4_handover"]["panel"] = "connected"
    sent = []
    monkeypatch.setattr(accessories.panel_files, "send_box", lambda *args: sent.append(args[-1]))
    assert tick(3, 37, 29)[0] == 29
    assert tick(29, 4, 32)[0] == 32
    assert tick(32, 6)[0] == 32 and not sent
    assert tick(32, 2, 29)[0] == 29
    assert tick(29, 6)[0] == 29
    for widget in (0, 3, 4, 34, 35):
        assert tick(29, widget)[0] == 29
    assert len(sent) == 1
    server.panel_response = [sent[0][0], "accepted"]
    server.refresh_panel()
    assert tick(29, 4, 51)[0] == 51
    assert tick(51, 4)[0] == 51
    assert tick(51, 0, 3)[0] == 3


def test_settings_lost_permission_returns_home_instead_of_controls(replay, monkeypatch):
    from unofficial.handover import dashboard

    tick, server, _ = replay
    server.host = dashboard.Host(["eth0"])
    server.panel_network = True
    monkeypatch.setattr(dashboard, "ip_snapshot", lambda: "[]")
    server.refresh_panel()
    assert tick(3, 37, 32)[0] == 32
    server.panel_network = False
    server.refresh_panel()
    assert tick(32, 34, 3)[0] == 3


def controls_status(status):
    status["plus4_handover"]["panel"] = "connected"
    status["toolhead"] = {"print_time": 17.0}
    status["extruder"]["target"] = status["heater_bed"]["target"] = 0
    for name in ("fan", "fan_generic auxiliary_cooling_fan", "fan_generic chamber_circulation_fan"):
        status[name] = {"speed": 0.0}


def test_panel_manual_needs_control(tmp_path):
    with pytest.raises(ValueError, match="control"):
        slicer.Server(tmp_path, "a" * 64, port=0, panel_manual=True)


@pytest.mark.parametrize("replay", ["manual"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local panel datagrams")
def test_manual_panel_transmits_one_fresh_selection_without_raw_script(replay, monkeypatch):
    tick, server, status = replay
    assert not server.manual_controls and not server.panel_start
    status["print_stats"]["filename"] = ""
    controls_status(status)
    calls = []
    orig = printctl.request

    def request(work, method, **kwargs):
        if method != "plus4/panel_manual":
            return orig(work, method, **kwargs)
        calls.append(kwargs)
        return {"accepted": True}

    monkeypatch.setattr(printctl, "request", request)
    server.refresh_panel()
    page, frames = tick(3, 34, 35)
    assert page == 35 and b"b6.picc=114" in frames
    assert tick(35, 17)[0] == 35
    assert b"b7.picc=115" in tick(35, 7)[1]
    assert tick(35, bytes([101, 35, 7, 0]) + END)[0] == 35
    assert not calls

    def receive():
        for _ in range(100):
            if server.panel_response:
                break
            time.sleep(0.01)
        assert server.panel_response[1] == "accepted"
        server.refresh_panel()
        tick(35)
        server.panel_response = []

    tick(35, 17)
    receive()
    assert len(calls) == 1 and calls[0]["gesture"] == {"widget": 17, "value": 10, "target": 0}
    assert "command" not in calls[0] and calls[0]["panel"] == "c" * 32
    assert calls[0]["print_time"] == 17
    assert tick(35, bytes([113, 0x23, 0, 205, 0]) + END)[0] == 35
    receive()
    assert len(calls) == 2 and calls[1]["gesture"] == {"widget": 0, "value": 205, "target": 0}
    assert tick(35, bytes([113, 0x23, 2, 55, 0]) + END)[0] == 35
    status["toolhead"]["print_time"] = 18
    assert b"b7.picc=115" in tick(35, 17)[1]
    assert not server.panel_response
    tick(35, 17)
    receive()
    assert len(calls) == 3 and calls[-1]["print_time"] == 18
    assert calls[-1]["gesture"] == {"widget": 17, "value": 10, "target": 0}
    status["plus4_handover"]["panel"] = "fault"
    tick(35, 10)
    status["plus4_handover"]["panel"] = "connected"
    assert b"b7.picc=114" in tick(35)[1]
    tick(35, 17)
    assert len(calls) == 3 and not server.panel_response
    tick(35, bytes([113, 35, 0, 205, 0]) + END)
    for _ in range(100):
        if server.panel_response:
            break
        time.sleep(0.01)
    assert calls[-1]["gesture"]["value"] == 205
    server.panel_response = []
    status["extruder"]["target"] = 205
    tick(35, bytes([113, 35, 0, 0, 0]) + END)
    receive()
    assert len(calls) == 5 and calls[-1]["gesture"] == {"widget": 0, "value": 0, "target": 205}


def test_panel_manual_disabled_and_distance_buttons_safe_without_bridge(replay):
    tick, server, status = replay
    controls_status(status)
    assert tick(3, 34, 35)[0] == 35
    for widget in (6, 7, 8, 9, 10, 14, 16, 18, 20, 21, bytes([113, 35, 0, 205, 0]) + END):
        assert tick(35, widget)[0] == 35
    assert not server.panel_response


@pytest.mark.parametrize(
    "replay,widget,page", [(False, 35, 4), ("logs", 37, 29)], indirect=["replay"]
)
@pytest.mark.skipif(os.name != "posix", reason="local panel datagrams")
def test_open_tabs_from_controls(replay, widget, page):
    tick, _, status = replay
    controls_status(status)
    assert tick(3, 34, 35)[0] == 35
    assert tick(35, widget, page)[0] == page
    assert tick(page, bytes([101, 35, widget, 0]) + END)[0] == page


@pytest.mark.parametrize("replay", ["manual"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local panel datagrams")
@pytest.mark.parametrize("reply", ["accepted", "declined", "lost", "other", "different", "leave"])
def test_panel_heater_toggle_requires_confirmed_local_target(replay, monkeypatch, reply):
    tick, server, status = replay
    controls_status(status)
    packets = []
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda work, route, msg: packets.append(msg)
    )
    tick(3)
    tick(3, 2)
    assert packets.pop()[4] == {"widget": 11, "value": 0, "target": 0}
    tick(3, 34, 35)
    tick(35, 0)
    assert not packets
    tick(35, bytes([113, 35, 0, 205, 0]) + END)
    request = packets.pop()
    status["extruder"]["target"] = 206 if reply == "different" else 205
    if reply != "lost":
        server.panel_response = [
            "e" * 32 if reply == "other" else request[0],
            "declined" if reply == "declined" else "accepted",
        ]
        server.refresh_panel()
    tick(35)
    tick(35, 0)
    off = packets.pop()
    assert off[4] == {"widget": 0, "value": 0, "target": status["extruder"]["target"]}
    status["extruder"]["target"] = 0
    server.panel_response = [off[0], "accepted"]
    server.refresh_panel()
    tick(35)
    if reply == "leave":
        tick(35, 33, 3)
        tick(3, 34, 35)
    tick(35, 0)
    if reply == "accepted":
        assert packets.pop()[4] == {"widget": 0, "value": 205, "target": 0}
    assert not packets


@pytest.mark.parametrize("replay", ["manual"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local panel datagrams")
def test_fan_page_buttons_sliders_and_return(replay, monkeypatch):
    tick, server, status = replay
    controls_status(status)
    status["extruder"]["target"] = 200
    packets = []
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda work, route, msg: packets.append(msg[4])
    )
    tick(3, 34, 35)
    page, frames = tick(35, 22, 58)
    assert page == 58 and b"h0.val=0" in frames and b"b6.picc=131" in frames
    assert b"n3.val=200" in frames and b"n0.pco=63488" in frames
    tick(58, bytes([101, 35, 22, 0]) + END)
    for number, name in enumerate(
        ("fan", "fan_generic auxiliary_cooling_fan", "fan_generic chamber_circulation_fan")
    ):
        tick(58, 6 + number)
        assert packets.pop() == {"widget": 22 + number, "value": 100, "target": 0}
        status[name]["speed"] = 1.0
        _, frames = tick(58)
        assert (
            f"h{number}.val=100".encode() in frames and f"b{6 + number}.picc=134".encode() in frames
        )
        tick(58, 6 + number)
        assert packets.pop() == {"widget": 22 + number, "value": 0, "target": 1}
        status[name]["speed"] = 0.0
        tick(58)
        assert not any(f.startswith(b"h0.") for f in tick(58, 9)[1])
        tick(58, bytes([113, 35, 22 + number, 40, 0]) + END)
        assert packets.pop() == {"widget": 22 + number, "value": 40, "target": 0}
        tick(58)
    status["fan"]["speed"] = 0.25
    tick(58, 6)
    tick(58, bytes([101, 58, 6, 0]) + END)
    assert not packets
    tick(58, 9)
    status["fan"]["speed"] = 0.75
    tick(58)
    tick(58)
    tick(58, bytes([113, 35, 22, 30, 0]) + END)
    assert not packets
    assert tick(58, 22, 35)[0] == 35
    assert tick(35, bytes([101, 58, 22, 0]) + END)[0] == 35
    tick(35, 17)
    assert not packets
    assert tick(35, 22, 58)[0] == 58
    server.panel_manual = False
    server.refresh_panel()
    assert tick(58, 6, 3)[0] == 3
    assert not packets


@pytest.mark.parametrize("replay", ["manual"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local panel datagrams")
@pytest.mark.parametrize(
    "packet",
    [
        bytes([113, 35, 0, 210, 0]) + END,
        bytes([113, 58, 22, 40, 0]) + END,
        bytes([113, 35, 22, 50, 0]) + END + bytes([101, 58, 6, 1]) + END,
        bytes([101, 35, 7, 1]) + END,
        bytes([101, 58, 7, 2]) + END,
        bytes([101, 58, 7, 1]),
    ],
)
def test_wrong_fan_page_packets_never_dispatch(replay, monkeypatch, packet):
    tick, _, status = replay
    controls_status(status)
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda *args: pytest.fail("unexpected command")
    )
    tick(3, 34, 35)
    assert tick(35, 22, 58)[0] == 58
    with pytest.raises(ValueError, match="fan"):
        tick(58, packet)


@pytest.fixture
def tuning(replay, monkeypatch):
    tick, _, status = replay
    controls_status(status)
    status.update(
        {
            "plus4_panel": dict(status["plus4_panel"], job=71),
            "print_stats": {"state": "printing", "filename": "part.gcode"},
            "virtual_sdcard": {"is_active": True, "progress": 0.2},
            "plus4_job": {"checked": True, "ok": True},
            "gcode_macro M600": {"pending": False},
            "gcode_move": {"speed_factor": 1.0, "extrude_factor": 0.96},
        }
    )
    status["plus4_handover"]["quiet"] = False
    calls = []
    orig = printctl.request

    def capture(work, method, **args):
        if method == "objects/query":
            return orig(work, method, **args)
        if method == "plus4/panel":
            assert args["event"]["action"] in ("pause", "cancel")
        else:
            assert method == "plus4/panel_tune"
        calls.append(args["event"])
        return {"accepted": True}

    monkeypatch.setattr(printctl, "request", capture)
    assert tick(3, None, 17)[0] == 17
    return tick, status, calls


@pytest.mark.parametrize(
    "widget,value,field,factor", [(2, 93, "flow.percent", 0.96), (3, 72, "speed.percent", 1.0)]
)
def test_print_keypad_commits_only_the_open_field(tuning, widget, value, field, factor):
    tick, _, calls = tuning
    assert tick(17, widget, 18)[0] == 18
    assert tick(18, bytes([101, 17, widget, 0]) + END)[0] == 18
    assert tick(18)[1] == [b"sendme"]
    packet = bytes([113, 17, widget, value, 0]) + END
    assert tick(18, packet, 17, action=field)[0] == 17
    tick(17, packet)
    [event] = calls
    assert (event["action"], event["value"], event["job"], event["factor"]) == (
        field,
        value,
        71,
        factor,
    )


@pytest.mark.parametrize(
    "change",
    [
        "job",
        "factor",
        "pause",
        "warmup",
        "tool",
        "guard",
        "wrong",
        "limit",
        "cancel",
        "timeout",
        "ambiguous",
    ],
)
def test_print_keypad_discards_changed_or_ambiguous_gestures(tuning, change):
    tick, status, calls = tuning
    assert tick(17, 3, 18)[0] == 18
    packet = bytes([113, 17, 3, 97, 0]) + END
    if change == "job":
        status["plus4_panel"] = dict(status["plus4_panel"], job=72)
    elif change == "factor":
        status["gcode_move"]["speed_factor"] = 0.9
    elif change == "pause":
        status["pause_resume"]["is_paused"] = True
    elif change == "warmup":
        status["plus4_handover"]["thermal_wait"] = "extruder"
    elif change == "tool":
        status["plus4_handover"]["colour"] = {"phase": "cutting"}
    elif change == "guard":
        status["plus4_box_guard"] = {"latched": True}
    elif change == "wrong":
        packet = bytes([113, 17, 2, 97, 0]) + END
    elif change == "limit":
        packet = bytes([113, 17, 3, 101, 0]) + END
    elif change == "cancel":
        packet = 12
    elif change == "timeout":
        for _ in range(29):
            assert tick(18)[0] == 18
    elif change == "ambiguous":
        packet += packet
    assert tick(18, packet, 17)[0] == 17
    assert not calls


@pytest.mark.parametrize("replay", ["manual"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local panel datagrams")
@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "bed",
        "chamber",
        "motion",
        "newer",
        "warmup",
        "job",
        "timeout",
        "lost",
        "fan",
        "wrong",
        "cancel",
        "replay",
    ],
)
def test_heater_keypad_needs_same_stationary_controller(replay, monkeypatch, change):
    tick, server, status = replay
    controls_status(status)
    status["heater_generic chamber"] = {"temperature": 30, "target": 0}
    packets = []
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda work, route, msg: packets.append(msg[4])
    )
    tick(3, 34, 35)
    page, frames = tick(35, 3, 36)
    assert page == 36 and b"page 36" in frames
    assert tick(36, bytes([101, 35, 3, 0]) + END)[0] == 36
    widget, value = {"bed": (1, 55), "chamber": (2, 45)}.get(change, (0, 205))
    packet = bytes([113, 35, widget, value, 0]) + END
    target = 35
    if change == "motion":
        status["toolhead"]["print_time"] += 1
    elif change == "newer":
        status["extruder"]["target"] = 213
    elif change == "warmup":
        status["plus4_handover"]["thermal_wait"] = "heater_bed"
    elif change == "job":
        status["plus4_panel"] = dict(status["plus4_panel"], job=44)
        status["print_stats"] = {"state": "printing", "filename": "part.gcode"}
        status["virtual_sdcard"].update(is_active=True, progress=0.3)
        target = 17
    elif change == "timeout":
        for _ in range(28):
            assert tick(36)[0] == 36
    elif change == "lost":
        server.panel_manual = False
        server.refresh_panel()
        target = 3
    elif change == "wrong":
        packet = bytes([113, 17, 3, 80, 0]) + END
    elif change == "fan":
        packet = bytes([113, 35, 22, 80, 0]) + END
    elif change == "cancel":
        packet = 33
        target = 3
    assert tick(36, packet, target)[0] == target
    if change == "replay":
        tick(35)
        tick(35, packet)
    assert packets == (
        [{"widget": widget, "value": value, "target": 0}]
        if change in ("valid", "bed", "chamber", "replay")
        else []
    )


@pytest.mark.parametrize("page,widget", [(17, None), (17, 1), (53, 0), (18, None), (18, 1)])
def test_fault_display_terminal_error_consumes_old_print_gesture(tuning, page, widget):
    tick, status, calls = tuning
    if page != 17:
        assert tick(17, 0 if page == 53 else 2, page)[0] == page
    status["plus4_panel"] = dict(status["plus4_panel"], job=0)
    status["plus4_handover"]["panel"] = "connected"
    status["print_stats"].update(state="error", message='private " command')
    status["virtual_sdcard"]["is_active"] = False
    result, frames = tick(page, widget, 45)
    assert result == 45 and b't0.txt="Print stopped - Check printer"' in frames
    assert b"private" not in b"".join(frames)
    if widget is not None:
        assert tick(45, bytes([101, page, widget, 0]) + END)[0] == 45
    assert tick(45, 0, 3)[0] == 3
    assert tick(3)[0] == 3
    assert status["print_stats"]["state"] == "error" and not calls


def test_print_keypad_pause_and_confirmed_cancel(tuning):
    tick, _, calls = tuning
    assert tick(17, 2, 18)[0] == 18
    assert tick(18, 1, 17, action="pause")[0] == 17
    assert [e["action"] for e in calls] == ["pause"]
    tick(17, bytes([101, 18, 1, 0]) + END)
    assert tick(17, 3, 18)[0] == 18
    assert tick(18, 0, 53)[0] == 53
    assert len(calls) == 1
    tick(53, bytes([101, 18, 0, 0]) + END)
    tick(53, 0, action="cancel")
    assert [e["action"] for e in calls] == ["pause", "cancel"]


def test_print_keypad_requires_matching_navigation(tuning):
    tick, _, calls = tuning
    with pytest.raises(ValueError, match="Unconfirmed"):
        tick(17, 3, 19)
    assert not calls


SLEEP = b"\x86" + END
WAKE = b"\x87" + END


@pytest.mark.parametrize("replay", ["more"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("state", ["idle", "printing", "paused", "changed", "wrong-page"])
def test_preview_sleep_discards_start_and_follows_live_job(replay, state, monkeypatch):
    tick, server, status = replay
    tick(3, 35, 4)
    tick(4, 1, 5)
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda *args: pytest.fail("submitted an old gesture")
    )
    press = bytes([101, 5, 1, 1]) + END
    assert tick(5, press + SLEEP)[1] == []
    assert tick(5, press)[1] == []
    assert tick(5)[1] == []
    if state == "changed":
        status["plus4_panel"]["instance"] = "d" * 32
    if state in ("wrong-page", "changed"):
        with pytest.raises(ValueError, match="Unconfirmed|changed"):
            tick(4 if state == "wrong-page" else 5, WAKE, 3)
        return
    destination = 3
    if state != "idle":
        destination = 17
        status["plus4_panel"]["job"] = 3
        status["print_stats"].update(state=state, filename="part.gcode")
        status["plus4_job"] = {"checked": True, "ok": True}
        status["pause_resume"]["is_paused"] = state == "paused"
        status["virtual_sdcard"].update(is_active=state == "printing", progress=0.1)
        status["extruder"]["target"] = 205
        status["heater_bed"]["target"] = 50
    page, frames = tick(5, WAKE + press, destination)
    assert page == destination and frames[:3] == [b"sendme", f"page {page}".encode(), b"sendme"]
    assert tick(destination, bytes([101, 5, 1, 0]) + END)[0] == page
    assert tick(destination)[0] == page and not server.panel_response


@pytest.mark.parametrize("reply", [SLEEP, SLEEP + b"\x66\x05" + END, b"\x66\x05" + END + SLEEP])
@pytest.mark.parametrize("replay", [True], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
def test_sleep_racing_preview_query_cancels_gesture(replay, reply, monkeypatch):
    tick, _, _ = replay
    tick(3, 35, 4)
    tick(4, 1, 5)
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda *args: pytest.fail("unexpected submission")
    )
    assert tick(reply, bytes([101, 5, 1, 1]) + END)[1] == [b"sendme"]
    assert tick(5)[1] == []
    assert tick(5, WAKE, 3)[0] == 3


def test_sleep_during_print_refresh_does_not_pause(tuning):
    tick, status, calls = tuning
    assert tick(SLEEP, bytes([101, 17, 1, 1]) + END)[1] == [b"sendme"]
    status["print_stats"]["state"] = "complete"
    status["virtual_sdcard"]["is_active"] = False
    status["plus4_panel"]["job"] = 0
    assert tick(17, WAKE, 3)[0] == 3
    assert not calls


@pytest.mark.parametrize("replay", ["box"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
def test_box_selection_lost_on_sleep(box_requests):
    tick, server, _, requests = box_requests
    assert b't6.txt="Sel 2"' in tick(114, 12)[1]
    assert tick(114, SLEEP)[1] == []
    assert tick(114, WAKE + bytes([101, 114, 3, 1]) + END, 3)[0] == 3
    tick(3, 34, 35)
    tick(35, 13, 114)
    tick(114, 3)
    assert not requests and not server.panel_response


@pytest.mark.parametrize("replay", ["manual", "adjust", "more"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
def test_panel_sleep_discards_fan_mesh_and_preference_edits(replay, monkeypatch):
    tick, server, status = replay
    controls_status(status)
    if server.panel_manual:
        tick(3, 34, 35)
        tick(35, 22, 58)
        tick(58, 9)
        page, packet = 58, bytes([113, 35, 22, 90, 0]) + END
    elif server.panel_adjust:
        server.levelling_bed = 60
        server.refresh_panel()
        tick(3, 36, 95)
        tick(95, 1, 14)
        tick(14, 0, 16)
        page, packet = 16, bytes([113, 14, 4, 55, 0]) + END
    else:
        tick(3, 37, 33)
        page, packet = 33, bytes([101, 33, 7, 1]) + END
    monkeypatch.setattr(
        accessories.panel_files, "send_box", lambda *args: pytest.fail("submitted a stale edit")
    )
    assert tick(page, SLEEP)[1] == []
    assert tick(page, packet)[1] == []
    assert tick(page, WAKE, 3)[0] == 3
    assert tick(3)[0] == 3


@pytest.mark.parametrize("result", ["complete", "cancelled", "printing", "paused"])
def test_sleep_drops_cancel_confirmation_and_follows_job(tuning, result):
    tick, status, calls = tuning
    tick(17, 0, 53)
    assert tick(53, SLEEP)[1] == []
    status["print_stats"]["state"] = result
    status["virtual_sdcard"]["is_active"] = result == "printing"
    status["pause_resume"]["is_paused"] = result == "paused"
    if result in ("complete", "cancelled"):
        status["plus4_panel"]["job"] = 0
    target = 17 if status["plus4_panel"]["job"] else 3
    assert tick(53, WAKE + bytes([101, 53, 0, 1]) + END, target)[0] == target
    assert not calls


def test_finished_job_during_print_page_sleep(tuning):
    tick, status, calls = tuning
    assert tick(17, SLEEP)[1] == []
    status["print_stats"]["state"] = "complete"
    status["virtual_sdcard"]["is_active"] = False
    status["plus4_panel"]["job"] = 0
    assert tick(17, WAKE, 3)[0] == 3
    assert not calls


def test_panel_ready_after_sleep_reenters_idle_startup(replay):
    tick, _, _ = replay
    tick(3, 35, 4)
    assert tick(4, SLEEP)[1] == []
    page, frames = tick(3, b"\x88" + END)
    assert page == 3 and b"page 3" in frames
    assert tick(3, 35, 4)[0] == 4


def test_panel_wake_rejects_malformed_input(replay):
    tick, _, _ = replay
    tick(3, 35, 4)
    tick(4, SLEEP)
    with pytest.raises(ValueError, match="sleep"):
        tick(4, WAKE + b"\x65\x04")


def test_print_keypad_sleep_abandons_edit_until_reconfirmed(tuning):
    tick, _, calls = tuning
    assert tick(17, 3, 18)[0] == 18
    assert tick(18, bytes([134]) + END)[1] == []
    assert tick(18)[1] == []
    assert tick(18, bytes([135]) + END, 17)[0] == 17
    tick(17, bytes([113, 17, 3, 91, 0]) + END)
    assert not calls


def test_panel_adjust_is_a_separate_permission(tmp_path, replay):
    tick, _, _ = replay
    assert tick(3, 36)[0] == 3
    with pytest.raises(ValueError, match="control"):
        slicer.Server(tmp_path, "c" * 64, port=0, panel_adjust=True)


@pytest.mark.parametrize("replay", ["adjust"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local socket")
@pytest.mark.parametrize(
    "change",
    [
        "ok",
        "hot",
        "moved",
        "lost",
        "back",
        "wrong",
        "abort",
        "timeout",
        "denied",
        "stale",
        "missing",
        "replaced",
        "lost-running",
        "sleep",
    ],
)
def test_panel_adjust_standalone_mesh_without_start_permission(replay, monkeypatch, change):
    tick, server, status = replay
    controls_status(status)
    assert not server.panel_start and not server.panel_manual
    calls = []
    original = printctl.request

    def request(work, method, **kwargs):
        if method != "plus4/prepare":
            return original(work, method, **kwargs)
        calls.append(kwargs)
        if kwargs["action"] == "panel-abort":
            return {"phase": "stopping", "step": "mesh"}
        assert kwargs["action"] == "panel-prepare" and "filename" not in kwargs
        if change == "denied":
            raise RuntimeError("rejected")
        return {"phase": "complete", "step": None}

    monkeypatch.setattr(printctl, "request", request)
    assert tick(3, 36, 95)[0] == 95
    tick(95, bytes([101, 3, 36, 0]) + END)
    assert tick(95, 1, 14)[0] == 14
    if change == "back":
        assert tick(14, 6, 95)[0] == 95
        assert tick(95, 33, 3)[0] == 3
        assert not calls
        return
    if change == "lost":
        server.panel_adjust = False
        server.refresh_panel()
        assert tick(14, 3, 3)[0] == 3
        assert not calls
        return
    if change == "hot":
        status["heater_bed"]["target"] = 60
    if change == "moved":
        status["toolhead"]["print_time"] += 1
    if change in ("hot", "moved"):
        assert tick(14, 3, 95)[0] == 95
        assert not calls
        return
    if change == "wrong":
        with pytest.raises(ValueError, match="Unconfirmed"):
            tick(14, 3, 61)
        assert not calls
        return
    if change == "timeout":
        for _ in range(30):
            tick(14)
        assert tick(14, 3, 95)[0] == 95
        assert not calls
        return
    if change == "missing":
        monkeypatch.setattr(accessories.panel_files, "send_box", lambda *a: None)
    assert tick(14, 3, 15)[0] == 15
    if change == "missing":
        for _ in range(9):
            assert tick(15)[0] == 15
        assert tick(15, None, 95)[0] == 95 and not calls
        return
    for _ in range(100):
        if server.panel_response[1:] in (["accepted"], ["declined"]):
            break
        time.sleep(0.01)
    [fields] = calls
    assert fields["print_time"] == 17 and fields["panel"] == "c" * 32
    assert server.panel_response[0] == fields["ticket"]
    status["plus4_handover"]["panel_mesh"] = fields["ticket"]
    if change in ("abort", "lost-running", "sleep"):
        status["plus4_handover"]["preparation"] = {"phase": "running", "step": "mesh"}
        if change == "sleep":
            assert tick(15, SLEEP)[1] == []
            assert tick(15, WAKE + bytes([101, 15, 6, 1]) + END)[0] == 15
            assert len(calls) == 1
        if change == "lost-running":
            server.panel_adjust = False
            server.refresh_panel()
            assert tick(15, None, 3)[0] == 3
            assert calls[-1]["action"] == "panel-abort"
            return
        assert tick(15, 6)[0] == 15
        assert calls[-1]["action"] == "panel-abort" and calls[-1]["ticket"] == fields["ticket"]
        tick(15, 6)
        assert len(calls) == 2
        return
    server.refresh_panel()
    if change == "denied":
        assert tick(15, None, 95)[0] == 95
    else:
        status["plus4_handover"]["preparation"] = {"phase": "complete", "step": None}
        if change == "replaced":
            status["plus4_handover"]["panel_mesh"] = None
            assert tick(15, None, 95)[0] == 95
            return
        if change == "stale":
            accepted = server.panel_response
            server.panel_response = ["b" * 32, "accepted"]
            server.refresh_panel()
            assert tick(15)[0] == 15
            server.panel_response = accepted
            server.refresh_panel()
        assert tick(15, None, 61)[0] == 61
        assert tick(61, 3, 95)[0] == 95
    assert len(calls) == 1


@pytest.mark.parametrize("replay", ["adjust"], indirect=True)
@pytest.mark.skipif(os.name != "posix", reason="local socket")
@pytest.mark.parametrize(
    "case",
    [
        "start",
        "edit",
        "low",
        "high",
        "wrong",
        "duplicate",
        "changed",
        "moved",
        "cancel",
        "stale",
        "unconfirmed",
        "cold",
    ],
)
def test_heated_adjust(replay, monkeypatch, case):
    tick, server, status = replay
    controls_status(status)
    server.levelling_bed = 0 if case == "cold" else 60
    server.refresh_panel()
    calls = []
    original = printctl.request

    def native(work, method, **args):
        if method != "plus4/prepare":
            return original(work, method, **args)
        calls.append(args)
        return {"phase": "complete", "step": None}

    monkeypatch.setattr(printctl, "request", native)
    tick(3, 36, 95)
    page, frames = tick(95, 1, 14)
    assert page == 14
    if case == "cold":
        assert tick(14, 0)[0] == 14 and not calls
        return
    assert b"n0.val=60" in frames
    if case == "start":
        assert tick(14, 3, 15)[0] == 15
    else:
        assert tick(14, 0, 16)[0] == 16
        tick(16, bytes([101, 14, 0, 0]) + END)
        value = {"low": 34, "high": 61}.get(case, 55)
        packet = bytes([113, 14, 3 if case == "wrong" else 4, value, 0]) + END
        if case == "duplicate":
            packet *= 2
        if case == "changed":
            server.levelling_bed = 70
            server.refresh_panel()
        if case == "moved":
            status["toolhead"]["print_time"] += 1
        if case == "cancel":
            packet = bytes([101, 16, 6, 1]) + END
        if case == "stale":
            for _ in range(30):
                tick(16)
        if case == "unconfirmed":
            with pytest.raises(ValueError, match="Unconfirmed"):
                tick(16, packet, 14)
            assert not calls
            return
        if case != "edit":
            assert tick(16, packet, 95)[0] == 95 and not calls
            return
        assert tick(16, packet, 15)[0] == 15
    for _ in range(100):
        if calls:
            break
        time.sleep(0.01)
    [fields] = calls
    assert fields["bed_target"] == ("60" if case == "start" else "55")
    assert fields["action"] == "panel-prepare" and fields["timeout"] == 2110


def account_keypad(tick, page, field, value):
    assert tick(page, field, 92)[0] == 92
    data = bytes([112, page, field]) + value.encode() + END
    dest, frames = tick(92, data, page)
    assert dest == page
    if page == 91 or field == 9:
        assert all(value.encode() not in frame for frame in frames)
    return frames


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["accounts"], indirect=True)
def test_panel_accounts_create_reset_revoke_and_delete(replay):
    tick, server, _ = replay
    name = "user_1"
    first = "my synthetic account"
    changed = "another synthetic account"
    users = server.accounts
    assert b"vis b20,1" in tick(3, 1, 62)[1]
    assert tick(62, 20, 88)[0] == 88
    assert b"vis b0,0" in tick(88, 8, 89)[1]
    assert tick(89, 12, 90)[0] == 90
    assert b'b8.txt="user_1"' in account_keypad(tick, 90, 8, name)
    assert b"b7.picc=313" in account_keypad(tick, 90, 9, "short")
    assert tick(90, 7)[0] == 90 and not server.panel_response
    assert b"b7.picc=312" in account_keypad(tick, 90, 9, first)
    assert tick(90, 7)[0] == 90
    assert reply(server) == "accepted"
    assert not users.sessions
    server.refresh_panel()
    assert first not in (server.work / "panel-library.json").read_text()
    assert first.encode() not in users.library.path.read_bytes()
    for source in ("moonraker", "klippy"):
        assert first.encode() not in server.logs.read(source)
    assert b't0.txt="user_1"' in tick(90, None, 89)[1]

    def login(value):
        return users.request("POST", "/access/login", {"username": name, "password": value})[
            "token"
        ]

    token = login(first)
    server.panel_response = []
    assert tick(89, 0, 91)[0] == 91
    account_keypad(tick, 91, 8, changed)
    account_keypad(tick, 91, 9, first)
    assert tick(91, 10)[0] == 91 and not server.panel_response
    account_keypad(tick, 91, 9, changed)
    assert tick(91, 10)[0] == 91 and reply(server) == "accepted"
    server.refresh_panel()
    assert tick(91, None, 89)[0] == 89
    with pytest.raises(slicer.Failure):
        users.identify(token)
    with pytest.raises(slicer.Failure):
        login(first)
    token = login(changed)
    server.panel_response = []
    assert tick(89, 6, 93)[0] == 93
    assert tick(93, 1, 89)[0] == 89 and users.identify(token) == name
    assert tick(89, 6, 93)[0] == 93
    assert tick(93, 0)[0] == 93 and reply(server) == "accepted"
    server.refresh_panel()
    assert b"vis b0,0" in tick(93, None, 89)[1]
    with pytest.raises(slicer.Failure):
        users.identify(token)
    assert tick(89, 15, 62)[0] == 62


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["accounts"], indirect=True)
@pytest.mark.parametrize(
    "change", ["same_name", "reordered", "disconnect", "busy", "timeout", "rejected"]
)
def test_panel_accounts_bind_exact_page_and_revision(replay, change):
    tick, server, status = replay
    users = server.accounts

    def add(name):
        users.request(
            "POST", "/access/user", {"username": name, "password": "synthetic password"}, admin=True
        )

    for index in range(7):
        add("user" + str(index))
    server.refresh_panel()
    tick(3, 1, 62)
    tick(62, 20, 88)
    assert b't0.txt="user0"' in tick(88, 8, 89)[1]
    assert b't0.txt="user6"' in tick(89, 17)[1]
    assert tick(89, 6, 93)[0] == 93
    if change == "same_name":
        users.request("DELETE", "/access/user", {"username": "user6"}, admin=True)
        add("user6")
    elif change == "reordered":
        add("first")
        server.refresh_panel()
        assert tick(93, 0, 89)[0] == 89
    elif change == "disconnect":
        status["plus4_handover"]["panel"] = "offline"
        assert tick(93, 0, 3)[0] == 3
    elif change == "busy":
        status["print_stats"]["state"] = "printing"
        assert tick(93, 0, 3)[0] == 3
    elif change == "timeout":
        for _ in range(29):
            tick(93)
        assert tick(93, 0, 89)[0] == 89
    else:
        server.panel_accounts = False
    if change in ("same_name", "rejected"):
        assert tick(93, 0)[0] == 93 and reply(server) == "declined"
        server.refresh_panel()
        if change == "same_name":
            assert b't6.txt="Check users"' in tick(93, None, 88)[1]
        else:
            assert tick(93, None, 3)[0] == 3
    else:
        assert not server.panel_response
    assert len(users.request("GET", "/access/users/list", {}, admin=True)["users"]) == (
        8 if change == "reordered" else 7
    )


@pytest.mark.skipif(os.name != "posix", reason="Linux panel socket")
@pytest.mark.parametrize("replay", ["accounts"], indirect=True)
@pytest.mark.parametrize(
    "case", ["cancel", "masked", "wrong_field", "wrong_page", "stale", "sleep", "back", "duplicate"]
)
def test_panel_accounts_cancel_or_reject_keyboard(replay, case):
    tick, server, _ = replay
    tick(3, 1, 62)
    tick(62, 1, 88)
    tick(88, 8, 89)
    tick(89, 12, 90)
    if case == "masked":
        assert b'b8.txt=""' in account_keypad(tick, 90, 8, 'test";page 3')
        account_keypad(tick, 90, 9, "long-secret-name")
        assert tick(90, 7)[0] == 90
    elif case == "duplicate":
        account_keypad(tick, 90, 8, "test")
        account_keypad(tick, 90, 9, "long-secret-name")
        server.accounts.request(
            "POST",
            "/access/user",
            {"username": "test", "password": "another-test-secret"},
            admin=True,
        )
        server.refresh_panel()
        assert tick(90, 7, 89)[0] == 89
    elif case == "back":
        account_keypad(tick, 90, 9, "long-secret-name")
        assert tick(90, 6, 89)[0] == 89
        assert b'b9.txt=""' in tick(89, 12, 90)[1]
    elif case == "sleep":
        account_keypad(tick, 90, 9, "long-secret-name")
        assert tick(90, b"\x86" + END)[0] == 90
        assert tick(90, b"\x87" + END, 3)[0] == 3
    else:
        assert tick(90, 9, 92)[0] == 92
        if case == "cancel":
            assert b'b9.txt=""' in tick(92, 0, 90)[1]
        else:
            if case == "stale":
                server.accounts.request(
                    "POST",
                    "/access/user",
                    {"username": "else", "password": "another-test-secret"},
                    admin=True,
                )
                server.refresh_panel()
            origin = 91 if case == "wrong_page" else 90
            field = 8 if case == "wrong_field" else 9
            result, frames = tick(92, bytes([112, origin, field]) + b"long-secret-name" + END, 89)
            assert result == 89 and all(b"long-secret-name" not in line for line in frames)
    assert not server.panel_response


@pytest.mark.parametrize("missing", ["control", "panel_network", "library", "accounts"])
def test_panel_accounts_require_explicit_options(tmp_path, missing):
    options = {"control": True, "panel_network": True, "library": tmp_path, "accounts": True}
    del options[missing]
    with pytest.raises(ValueError, match="account"):
        slicer.Server(tmp_path, "a" * 64, port=0, panel_accounts=True, **options)
