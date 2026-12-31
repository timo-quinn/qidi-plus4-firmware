"""Check initial virtual SD dispatch against synthetic spools and local files."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from unofficial import printer
from unofficial.printer import plus4_job

MAP = {"T0": "slot0", "T1": "slot15"}


@pytest.fixture
def status():
    return {
        "plus4_tools": {"mapping": MAP.copy(), "active_tool": "T0"},
        "plus4_box_guard": {"slot": "slot0", "state": "armed", "latched": False},
        "plus4_box box1": {"online": True, "present": [True, False, False, False]},
        "plus4_box box4": {"online": True, "present": [False, False, False, True]},
    }


def test_full_stream_defines_required_tools_even_beyond_preview(status):
    report = printer.inspect_job(["T0\n"] * 100 + ["T1\n"], MAP)
    status["plus4_box box4"]["present"][3] = False
    assert printer.check_supply(report, MAP, status) == {
        "ok": False,
        "required_tools": ["T0", "T1"],
        "missing_tools": ["T1"],
        "reasons": ["lane_unavailable"],
    }


@pytest.mark.parametrize(
    "name,update,reason",
    [
        ("plus4_tools", {"mapping": {}}, "mapping_mismatch"),
        ("plus4_tools", {"active_tool": []}, "guard_not_armed"),
        ("plus4_tools", {"pending_tool": "T1"}, "tool_pending"),
        ("plus4_box_guard", {"latched": True}, "guard_not_armed"),
        ("plus4_box_guard", {"latched": 0}, "guard_not_armed"),
        ("plus4_box_guard", {"slot": "slot15"}, "guard_not_armed"),
        ("plus4_box box4", {"online": False}, "lane_unavailable"),
        ("plus4_box box4", {"present": [False, False, False, 1]}, "lane_unavailable"),
        ("plus4_box box4", {"present": None}, "lane_unavailable"),
    ],
)
def test_unknown_or_conflicting_observations(status, name, update, reason):
    report = printer.inspect_job(["T0\n", "T1\n"], MAP)
    status[name].update(update)
    result = printer.check_supply(report, MAP, status)
    assert not result["ok"] and reason in result["reasons"]


@pytest.fixture
def bench(tmp_path, status, request):
    path = tmp_path / "private.gcode"
    path.write_bytes(b"T0\nT1\n")
    readers = []
    events = {}
    commands = {"M99024": Mock(), "SDCARD_PRINT_FILE_BASE": Mock(), "M25": Mock()}

    native_resume = commands["RESUME_BASE"] = Mock()
    # Model the operations macro calling its renamed native command.
    commands["RESUME"] = lambda gcmd: commands["RESUME_BASE"](gcmd)
    native_progress = commands["M73"] = Mock()

    def register(name, cb):
        if cb is None:
            return commands.pop(name, None)
        commands[name] = cb

    class Error(Exception):
        pass

    gcode = SimpleNamespace(error=Error, register_command=register, run_script_from_command=Mock())
    reactor = SimpleNamespace(pause=Mock(), NOW=0, monotonic=lambda: 1.0)
    sd = SimpleNamespace(
        current_file=None,
        file_size=0,
        file_position=0,
        must_pause_work=False,
        is_active=Mock(return_value=False),
        is_cmd_from_sd=Mock(return_value=False),
        print_stats=SimpleNamespace(print_start_time=None),
        do_resume=Mock(),
    )

    def select():
        sd.current_file = path.open("r", encoding="utf-8", newline="")
        readers.append(sd.current_file)
        sd.file_size = path.stat().st_size
        sd.file_position = 0

    sd._reset_file = lambda: events["virtual_sdcard:reset_file"]()
    sd._load_file = Mock(side_effect=lambda *_args, **_kwargs: select())
    objects = {
        key: SimpleNamespace(get_status=lambda _now, obj=obj: obj) for key, obj in status.items()
    }
    guard = objects["plus4_box_guard"]
    guard.check = Mock()
    tools = objects["plus4_tools"]
    tools.mapping = MAP.copy()
    tools.pending = None
    pause = SimpleNamespace(get_status=lambda _: {"is_paused": False}, pause_command_sent=False)
    objects.update(
        {
            "pause_resume": pause,
            "gcode": gcode,
            "virtual_sdcard": sd,
            "gcode_macro M600": SimpleNamespace(get_status=lambda _: {"pending": False}),
        }
    )
    profile = getattr(request, "param", False)
    if profile in ("single", "guarded"):
        del objects["plus4_tools"]
        if profile == "single":
            del objects["plus4_box_guard"]
    if profile is True:
        objects["heater_generic chamber"] = object()
    host = SimpleNamespace(
        lookup_object=objects.get,
        get_reactor=lambda: reactor,
        lookup_objects=lambda name: [
            (key, val) for key, val in objects.items() if key.startswith(name + " ")
        ],
        is_shutdown=Mock(return_value=False),
        config_error=Error,
        register_event_handler=events.__setitem__,
    )
    job = plus4_job.load_config(SimpleNamespace(get_printer=lambda: host))
    events["klippy:connect"]()

    def m73(line):
        commands["M73"](SimpleNamespace(get_commandline=lambda: line))

    def run(name="M99024"):
        gcmd = SimpleNamespace(
            get_command=lambda: name, get=lambda *_: "/folder/private.gcode", error=Error
        )
        commands[name](gcmd)

    try:
        yield SimpleNamespace(
            run=run,
            native_resume=native_resume,
            m73=m73,
            native_progress=native_progress,
            error=Error,
            path=path,
            select=select,
            sd=sd,
            gcode=gcode,
            guard=guard,
            pause=pause,
            tools=tools,
            host=host,
            reactor=reactor,
            events=events,
            result=lambda: job.get_status(0),
        )
    finally:
        for stream in readers:
            stream.close()


@pytest.mark.parametrize("bench", ["single", "guarded"], indirect=True)
@pytest.mark.parametrize("alias", ["M99024", "SDCARD_PRINT_FILE_BASE"])
def test_single_spool_starts_scan_before_playback(bench, alias):
    b = bench
    for line in (b"M106 P1", b"T0", b"M141 S10", b"BOX_LOAD", b"M104 S400"):
        b.path.write_bytes(b"G28\n" + line + b"\n")
        b.select()
        with pytest.raises(b.error, match="job_invalid"):
            b.run(alias)
        assert b.result()["issue_line"] == 2 and b.sd.current_file.tell() == 0
    b.sd.do_resume.assert_not_called()
    b.guard.check.assert_not_called()
    b.path.write_bytes(b"M106 P0 S0\nM600\n")
    b.select()
    if b.host.lookup_object("plus4_box_guard"):
        b.guard.check.side_effect = b.error("latch")
        with pytest.raises(b.error, match="guard_not_armed"):
            b.run(alias)
        b.sd.do_resume.assert_not_called()
        b.guard.check.side_effect = None
    b.run(alias)
    b.sd.do_resume.assert_called_once_with()
    assert b.result()["checked"] and b.result()["ok"]
    assert not b.result()["required_tools"] and b.result()["initial_slot"] is None


def test_start_uses_native_selection_and_rewinds_same_file(bench):
    b = bench
    assert not b.result()["checked"] and b.result()["ok"] is None
    b.run("SDCARD_PRINT_FILE_BASE")
    assert b.sd._load_file.call_args.args[1] == "folder/private.gcode"
    assert b.sd._load_file.call_args.kwargs == {"check_subdirs": True}
    assert b.sd.current_file.tell() == 0
    b.sd.do_resume.assert_called_once_with()
    result = b.result()
    assert result["checked"] and result["ok"] and result["initial_slot"] == "slot0"
    assert result["required_tools"] == ["T0", "T1"] and not result["missing_tools"]
    assert "private" not in json.dumps(result)
    assert "plus4_job" in printer.OBJECTS
    assert printer.assess({"plus4_job": result | {"private": "private"}})["job_preflight"] == result
    for key in ("reasons", "required_tools", "missing_tools"):
        invalid = result | {key: ["private"]}
        assert printer.assess({"plus4_job": invalid})["job_preflight"] is None
    b.events["virtual_sdcard:reset_file"]()
    assert not b.result()["checked"]


@pytest.mark.parametrize(
    "body,reason",
    [
        (b"T1\nT0\n", "initial_tool_mismatch"),
        (b"T0\nT3\n", "job_invalid"),
        (b"T0\nBOX_LOAD PRIVATE\n", "job_invalid"),
        (b"T0\nM104 S399\n", "job_invalid"),
        (b"T0\nM106 P1\n", "job_invalid"),
        (b"T0\nSET_HEATER_TEMPERATURE HEATER=private TARGET=1\n", "job_invalid"),
        (b"T0", "job_invalid"),
        (b"M600\xff\n", "read_failed"),
        (b";" + b"x" * 65536 + b"\n", "read_failed"),
    ],
)
def test_rejected_selection_cannot_start_via_either_alias(bench, body, reason):
    b = bench
    b.path.write_bytes(body)
    b.select()
    for alias in ("M99024", "SDCARD_PRINT_FILE_BASE", "M99024"):
        with pytest.raises(b.error, match=reason) as exc:
            b.run(alias)
        assert (
            "private" not in str(exc.value).lower()
            and "private" not in json.dumps(b.result()).lower()
        )
        assert b.result()["checked"] and not b.result()["ok"]
        if body.startswith(b"T0\n"):
            assert b.result()["issue_line"] == 2
        assert b.sd.current_file.tell() == 0
    b.sd.do_resume.assert_not_called()


@pytest.mark.parametrize("bench", [True, False], indirect=True)
def test_native_scan_uses_only_the_loaded_chamber_object(bench):
    b = bench
    b.path.write_bytes(b"T0\nM141 S50\n")
    b.select()
    if b.host.lookup_object("heater_generic chamber") is None:
        with pytest.raises(b.error, match="job_invalid at line 2"):
            b.run()
        b.sd.do_resume.assert_not_called()
    else:
        b.run()
        b.sd.do_resume.assert_called_once_with()
        b.path.write_bytes(b"T0\nSET_HEATER_TEMPERATURE HEATER=chamber TARGET=20\n")
        b.select()
        with pytest.raises(b.error, match="job_invalid at line 2"):
            b.run()
        b.sd.do_resume.assert_called_once_with()


def test_nonzero_seek_paused_or_busy_selection_is_rejected(bench):
    b = bench
    with pytest.raises(b.error, match="no_file"):
        b.run()
    b.select()
    b.sd.file_position = 1
    with pytest.raises(b.error, match="invalid_selection"):
        b.run()
    b.sd.file_position = 0
    for obj, attr, value in [
        (b.pause, "pause_command_sent", True),
        (b.tools, "pending", "T1"),
        (b.sd.print_stats, "print_start_time", 5.0),
        (b.host, "is_shutdown", lambda: True),
    ]:
        before = getattr(obj, attr)
        setattr(obj, attr, value)
        with pytest.raises(b.error, match="busy"):
            b.run()
        setattr(obj, attr, before)
    b.sd.do_resume.assert_not_called()


def test_mapped_m25_uses_pause_resume_instead_of_stranding_the_sd_reader(bench):
    b = bench
    b.select()
    with pytest.raises(b.error, match="active"):
        b.run("M25")
    b.gcode.run_script_from_command.assert_not_called()
    b.sd.is_active.return_value = True
    b.run("M25")
    b.gcode.run_script_from_command.assert_called_once_with("PAUSE")
    b.sd.do_resume.assert_not_called()


@pytest.mark.parametrize("change", ["file", "handle", "seek", "spool", "guard", "pause"])
def test_recheck_after_cooperative_yield(bench, status, change):
    b = bench
    b.path.write_bytes(b"T0\n" * 130 + b"T1\n")
    b.select()

    def interrupt(_when):
        if change == "file":
            with b.path.open("ab") as target:
                target.write(b"; changed\n")
        elif change == "handle":
            b.select()
        elif change == "seek":
            b.sd.file_position = 1
        elif change == "spool":
            status["plus4_box box4"]["present"][3] = False
        elif change == "guard":
            b.guard.check.side_effect = b.error("private")
        else:
            b.pause.pause_command_sent = True

    b.reactor.pause.side_effect = interrupt
    with pytest.raises(b.error, match="Plus4 job refused") as exc:
        b.run()
    assert "private" not in str(exc.value)
    b.reactor.pause.assert_called()
    assert not b.result()["ok"]
    b.sd.do_resume.assert_not_called()


def test_repeat_start_rescans_disk_and_supply_instead_of_using_old_approval(bench, status):
    b = bench
    b.select()
    b.run()
    status["plus4_box box4"]["online"] = False
    with pytest.raises(b.error, match="lane_unavailable"):
        b.run()
    status["plus4_box box4"]["online"] = True
    b.path.write_bytes(b"T0\nT2\n")
    with pytest.raises(b.error, match="job_invalid"):
        b.run()
    b.sd.do_resume.assert_called_once_with()


def test_scan_stops_at_original_file_size_if_a_writer_keeps_appending(bench):
    b = bench
    b.path.write_bytes(b"T0\n" * 128)
    b.select()

    def append_more(_when):
        if b.reactor.pause.call_count <= 3:
            with b.path.open("ab") as target:
                target.write(b"T1\n" * 128)

    b.reactor.pause.side_effect = append_more
    with pytest.raises(b.error, match="Plus4 job refused"):
        b.run()
    b.reactor.pause.assert_called_once()
    b.sd.do_resume.assert_not_called()


@pytest.mark.parametrize("change", ["write", "replace", "closed", "reset", "none"])
def test_resume_checks_original_open_file_before_native_restore(bench, change):
    b = bench
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.file_position = 3
    b.pause.is_paused = b.pause.sd_paused = b.pause.pause_command_sent = True
    if change == "none":
        b.run("RESUME")
        b.native_resume.assert_called_once()
        return
    if change == "write":
        with b.path.open("ab") as target:
            target.write(b"G28\n")
    elif change == "replace":
        b.select()
    elif change == "closed":
        b.sd.current_file.close()
    else:
        b.events["virtual_sdcard:reset_file"]()
    with pytest.raises(b.error, match="file_changed"):
        b.run("RESUME_BASE")
    b.native_resume.assert_not_called()
    assert b.result()["ok"] is False and b.pause.sd_paused


def test_rejected_second_start_preserves_paused_file_approval(bench):
    b = bench
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.file_position = 3
    b.pause.is_paused = b.pause.sd_paused = b.pause.pause_command_sent = True
    with pytest.raises(b.error, match="busy"):
        b.run()
    assert b.result()["ok"]
    b.run("RESUME")
    b.native_resume.assert_called_once()


def test_future_refills_follow_sd_byte_position_across_repeated_tools(bench, status):
    b = bench
    prefix = ("; café\r\n" + "T0\r\n" * 70 + "T1 ; change\r\n").encode("utf-8")
    last = b" t0 ; return\n"
    b.path.write_bytes(prefix + last + b"PRINT_END\n")
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.is_active.return_value = True
    b.sd.file_position = len(prefix)
    status["plus4_tools"]["active_tool"] = "T1"
    status["plus4_box_guard"]["slot"] = "slot15"
    status["plus4_box box1"]["present"][0] = False
    report = b.result()
    assert report["remaining_tools"] == ["T0"] and report["refill_tools"] == ["T0"]
    assert report["missing_tools"] == [] and report["ok"] is True
    assert printer.assess({"plus4_job": report})["job_preflight"] == report
    status["plus4_box box1"]["present"][0] = True
    assert b.result()["refill_tools"] == []
    status["plus4_box box1"]["present"][0] = False
    b.sd.file_position += len(last)
    assert b.result()["remaining_tools"] == [] and b.result()["refill_tools"] == []
    b.sd.print_stats.print_start_time = None
    assert "remaining_tools" not in b.result() and "refill_tools" not in b.result()


@pytest.mark.parametrize("bench", ["single"], indirect=True)
def test_slicer_minutes_follow_active_print_time_and_preserve_native_progress(bench):
    b = bench
    b.path.write_bytes(b"M73 P20 R65\nPRINT_END\n")
    b.run("SDCARD_PRINT_FILE_BASE")
    stats = {"print_duration": 45.0, "state": "printing"}
    b.sd.print_stats.get_status = lambda _: stats
    b.sd.print_stats.print_start_time = 1
    b.sd.is_active.return_value = True
    b.m73("M73 R10")  # console
    assert "slicer_remaining_minutes" not in b.result()
    b.sd.is_cmd_from_sd.return_value = True
    b.m73("m73p20r65 ; R1")
    b.native_progress.assert_called()
    assert b.result()["slicer_remaining_minutes"] == 65
    b.sd.is_cmd_from_sd.return_value = False
    b.m73("M73 R5")
    stats.update(print_duration=106.5, state="paused")
    b.sd.is_active.return_value = False
    assert b.result()["slicer_remaining_minutes"] == 64
    stats.update(state="printing")
    b.sd.is_active.return_value = b.sd.is_cmd_from_sd.return_value = True
    b.m73("M73 P25")
    assert b.result()["slicer_remaining_minutes"] == 64
    b.m73("M73 P26 R59 Q25 S90")
    assert b.result()["slicer_remaining_minutes"] == 59
    report = b.result()
    assert printer.assess({"plus4_job": report})["job_preflight"] == report
    b.sd.print_stats.print_start_time = None
    assert "slicer_remaining_minutes" not in b.result()
    assert b.native_progress.call_count == 5


@pytest.mark.parametrize("bad", ["R-2", "R65R66", "R600000", "R1.5", "R" + "9" * 5000, "Rnan"])
def test_invalid_slicer_estimate_drops_only_the_eta(bench, bad):
    b = bench
    b.run("SDCARD_PRINT_FILE_BASE")
    stats = {"state": "printing", "print_duration": 0}
    b.sd.print_stats.get_status = lambda _: stats
    b.sd.print_stats.print_start_time = 10
    b.sd.is_active.return_value = b.sd.is_cmd_from_sd.return_value = True
    b.m73("M73 R0")
    assert b.result()["slicer_remaining_minutes"] == 0
    stats["print_duration"] = 60
    assert "slicer_remaining_minutes" not in b.result()
    b.m73("M73 R20")
    assert b.result()["slicer_remaining_minutes"] == 20
    b.m73("M73 P20 " + bad)
    assert "slicer_remaining_minutes" not in b.result()
    assert b.native_progress.call_count == 3
    assert b.result()["ok"]


@pytest.mark.parametrize(
    "fault", ["latched", "pause", "pending", "offline", "bad", "active", "unmapped"]
)
def test_upcoming_refill_requires_live_supervision_and_real_empty_lane(bench, status, fault):
    b = bench
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.is_active.return_value = True
    b.sd.file_position = 3
    box = status["plus4_box box4"]
    box["present"][3] = False
    if fault == "latched":
        status["plus4_box_guard"]["latched"] = True
    if fault == "pause":
        b.pause.pause_command_sent = True
    if fault == "pending":
        b.tools.pending = "T1"
    if fault == "offline":
        box["online"] = False
    if fault == "bad":
        box["present"][3] = 0
    if fault == "active":
        status["plus4_box_guard"]["slot"] = "slot15"
    if fault == "unmapped":
        status["plus4_box_guard"]["slot"] = None
    assert b.result()["refill_tools"] == []


def test_forecast_ranks_two_empty_lanes_by_next_use_after_resume(bench, status):
    b = bench
    b.tools.mapping["T2"] = status["plus4_tools"]["mapping"]["T2"] = "slot1"
    box = status["plus4_box box1"]["present"]
    box[1] = True
    prefix = ("; café\r\n" + "T0\r\n" * 70 + "T1\r\n").encode()
    after = b"t1 ; repeat\nm600\r\n"
    b.path.write_bytes(prefix + after + b"T2\nT0\n")
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.is_active.return_value = True
    assert b.result()["next_change"] == {"command": "T1", "slot": "slot15", "line": 72}
    b.sd.file_position = len(prefix)
    status["plus4_box_guard"]["slot"] = "slot15"
    status["plus4_tools"]["active_tool"] = "T1"
    box[0] = box[1] = False
    report = b.result()
    assert report["required_tools"] == ["T0", "T1", "T2"]
    assert report["remaining_tools"] == ["T1", "T2", "T0"]
    assert report["refill_tools"] == ["T2", "T0"]
    assert report["next_change"] == {"command": "M600", "slot": None, "line": 74}
    b.sd.file_position += len(after)
    b.pause.pause_command_sent = True
    assert "next_change" not in b.result()
    b.pause.pause_command_sent = False
    report = b.result()
    assert report["next_change"] == {"command": "T2", "slot": "slot1", "line": 75}
    assert printer.assess({"plus4_job": report})["job_preflight"] == report
    for malformed in ({"line": True}, {"slot": "private"}, {"command": "private"}):
        invalid = dict(report, next_change={**report["next_change"], **malformed})
        assert "next_change" not in printer.assess({"plus4_job": invalid})["job_preflight"]
    b.sd.file_position += 3
    assert b.result()["refill_tools"] == ["T0"]
    assert b.result()["next_change"]["command"] == "T0"
    b.sd.file_position += 3
    assert "next_change" not in b.result()


@pytest.mark.parametrize("bench", ["single", "guarded"], indirect=True)
def test_forecast_manual_changes_without_a_tool_map(bench):
    b = bench
    b.path.write_bytes(b"; M600\nM600\nG90\nM600\n")
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.is_active.return_value = True
    assert b.result()["next_change"] == {"command": "M600", "slot": None, "line": 2}
    b.sd.file_position = len(b"; M600\nM600\n")
    assert b.result()["next_change"]["line"] == 4
    b.events["virtual_sdcard:reset_file"]()
    assert "next_change" not in b.result()


def test_oversized_schedule_preserves_full_preflight_and_last_use(bench, status, monkeypatch):
    from unofficial.printer import job

    monkeypatch.setattr(job, "SCHEDULE_LIMIT", 2)
    b = bench
    b.path.write_bytes(b"T0\nM600\nT1\n")
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.is_active.return_value = True
    status["plus4_box box4"]["present"][3] = False
    assert b.result()["refill_tools"] == ["T1"]
    assert "next_change" not in b.result()
    b.sd.file_position = b.sd.file_size
    assert b.result()["remaining_tools"] == []


def test_direct_resume_cannot_skip_operations_checks_before_position_restore(bench):
    b = bench
    b.run("SDCARD_PRINT_FILE_BASE")
    b.sd.print_stats.print_start_time = 1
    b.sd.file_position = 3
    b.pause.is_paused = b.pause.sd_paused = b.pause.pause_command_sent = True
    b.tools.pending = "T1"
    with pytest.raises(b.error, match="Use RESUME"):
        b.run("RESUME_BASE")
    b.native_resume.assert_not_called()
    assert b.result()["ok"] and b.pause.sd_paused
    b.tools.pending = None
    b.native_resume.side_effect = b.error("restore failed")
    with pytest.raises(b.error, match="restore failed"):
        b.run("RESUME")
    with pytest.raises(b.error, match="Use RESUME"):
        b.run("RESUME_BASE")
    b.native_resume.side_effect = None
    b.run("RESUME")
    assert b.native_resume.call_count == 2
