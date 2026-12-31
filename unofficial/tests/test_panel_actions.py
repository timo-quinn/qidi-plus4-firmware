"""Panel actions require fresh page and Klippy confirmation at both ends."""

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from unofficial.screen import actions, session
from unofficial.screen.plus4_panel import Panel
from unofficial.screen.protocol import END

PRESS = b"\x65\x03\x00\x01" + END
RELEASE = b"\x65\x03\x00\x00" + END
INSTANCE = "a" * 32


def frame(t, event=b"", page=3, identity=INSTANCE, job=0):
    status = {
        "webhooks": {"state": "ready"},
        "plus4_panel": {"profile": "2.1.3", "job": job, "instance": identity},
        "output_pin caselight": {"value": 0},
        "pause_resume": {"is_paused": False},
        "print_stats": {"state": "standby"},
        "virtual_sdcard": {"is_active": False},
        **{
            k: {"temperature": 25, "target": 0}
            for k in ("extruder", "heater_bed", "heater_generic chamber")
        },
        **{
            k: {"speed": 0}
            for k in (
                "fan",
                "fan_generic auxiliary_cooling_fan",
                "fan_generic chamber_circulation_fan",
            )
        },
    }
    return {
        "events_hex": event.hex(),
        "reply_hex": (bytes([102, page]) + END).hex(),
        "result": {"eventtime": t, "status": status},
        "now": t,
    }


def replay(*samples):
    return [r["action"] for r in session.replay(samples, "2.1.3", host_ui="2.1.3", controls=True)]


def test_debounce_edges_and_require_unchanged_page_and_process(monkeypatch):
    monkeypatch.setattr(actions, "send", lambda *_: pytest.fail("socket"))
    assert replay(frame(1), frame(2, PRESS + RELEASE), frame(3, PRESS), frame(4, RELEASE)) == [
        None,
        "light",
        None,
        None,
    ]
    for sample in (
        frame(2, PRESS, identity="b" * 32),
        frame(2, PRESS, job=2),
        frame(2, PRESS, page=35),
        frame(2, PRESS + PRESS),
        frame(2, RELEASE),
        frame(4, PRESS),
    ):
        assert replay(frame(1), sample) == [None, None]
    normal = list(session.replay([frame(1), frame(2, PRESS)], "2.1.3", host_ui="2.1.3"))
    assert all("action" not in item for item in normal)
    with pytest.raises(ValueError):
        list(session.replay([], "2.1.1", host_ui="2.1.1", controls=True))


@pytest.mark.parametrize(
    "widget,value,expected",
    [
        (22, 100, "fan0.percent"),
        (23, 55, "fan2.percent"),
        (24, 0, "fan3.percent"),
        (24, 101, None),
        (0, 200, None),
        (2, 30, None),
    ],
)
def test_settings_can_only_adjust_idle_cooling(widget, value, expected):
    event = bytes([113, 35, widget, value, 0]) + END
    second = frame(2, event, page=35)
    assert replay(frame(1, page=35), second) == [None, expected]
    second["result"]["status"]["heater_bed"]["target"] = 1
    assert replay(frame(1, page=35), second) == [None, None]


def test_passive_control_page_clears_old_target_and_only_allows_cold_fans():
    from unofficial.screen import render

    event = bytes([113, 35, 23, 50, 0]) + END
    first, second = frame(1, page=35), frame(2, event, page=35)
    for f in (first, second):
        status = f["result"]["status"]
        del status["heater_generic chamber"]
        status["temperature_sensor chamber_probe"] = {"temperature": 23.8}
        fields = render(status, 35, panel="2.1.3")
        assert b"n2.val=24" + END in fields and b"n5.val=0" + END in fields
    assert replay(first, second) == [None, "fan2.percent"]
    status["heater_bed"]["target"] = 1
    assert replay(first, second) == [None, None]
    status["heater_bed"]["target"] = 0
    for broken in ({}, {"target": None}, {"target": 10}):
        status["heater_generic chamber"] = broken
        assert (
            actions.proposal(
                [{"kind": "setting", "page": 35, "intent": "fan2.percent", "value": 50}],
                35,
                status["plus4_panel"],
                status,
                2,
            )
            is None
        )
        assert b"n5.val=0" + END not in render(status, 35, panel="2.1.3")
    del status["heater_generic chamber"]
    status["temperature_sensor chamber_probe"]["temperature"] = None
    assert b"n5.val=0" + END not in render(status, 35, panel="2.1.3")


@pytest.fixture
def host():
    objects = {
        name: Mock()
        for name in (
            "print_stats",
            "gcode",
            "webhooks",
            "pause_resume",
            "virtual_sdcard",
            "output_pin caselight",
            "extruder",
            "heater_bed",
            "heater_generic chamber",
            "idle_timeout",
        )
    }
    printer = Mock()
    printer.lookup_object.side_effect = objects.get
    printer.get_reactor.return_value.monotonic.return_value = 100
    printer.get_state_message.return_value = ("ready", "ready")
    objects["gcode"].get_mutex.side_effect = nullcontext
    objects["print_stats"].print_start_time = None
    objects["print_stats"].get_status.return_value = {"state": "standby"}
    objects["idle_timeout"].get_status.return_value = {"state": "Ready"}
    objects["virtual_sdcard"].must_pause_work = False
    objects["virtual_sdcard"].is_active.return_value = False
    objects["pause_resume"].is_paused = objects["pause_resume"].pause_command_sent = False
    objects["output_pin caselight"].get_status.return_value = {"value": 0}
    for key in ("extruder", "heater_bed", "heater_generic chamber"):
        objects[key].get_status.return_value = {"target": 0}
    panel = Panel(SimpleNamespace(get_printer=lambda: printer))

    def send(**fields):
        req = Mock(error=ValueError)
        req.get_dict.return_value = {
            "instance": panel.instance,
            "action": "light",
            "value": 1,
            "job": 0,
            "sample": 99.9,
        } | fields
        panel.handle(req)
        req.send.assert_called_once_with({"accepted": True})

    return objects, send


@pytest.mark.parametrize(
    "fields,command",
    [
        ({}, "SET_PIN PIN=caselight VALUE=1"),
        ({"action": "fan0.percent", "value": 50}, "M106 P0 S128"),
        ({"action": "fan2.percent", "value": 100}, "M106 P2 S255"),
        ({"action": "fan3.percent", "value": 0}, "M106 P3 S0"),
    ],
)
def test_endpoint_uses_fixed_output_forms_and_deduplicates(host, fields, command):
    objects, send = host
    send(**fields)
    with pytest.raises(ValueError):
        send(**fields)
    objects["gcode"].run_script_from_command.assert_called_once_with(command)


@pytest.mark.parametrize(
    "changes",
    [
        {"sample": 98},
        {"sample": 101},
        {"sample": float("nan")},
        {"instance": "old"},
        {"job": 1},
        {"script": "G28"},
        {"value": True},
        {"value": 0},
        {"action": "fan0.percent", "value": 101},
        {"action": "pause"},
        {"action": "resume"},
        {"action": "fan0.percent\nG28"},
        {"action": "light", "value": "1\nG28"},
    ],
)
def test_endpoint_refuses_raw_or_stale_input(host, changes):
    objects, send = host
    with pytest.raises(ValueError):
        send(**changes)
    objects["gcode"].run_script_from_command.assert_not_called()
    objects["pause_resume"].cmd_PAUSE.assert_not_called()


@pytest.mark.parametrize("reading", [None, False, float("nan"), 24.0])
def test_endpoint_rechecks_passive_chamber_before_fan_action(host, reading):
    objects, send = host
    del objects["heater_generic chamber"]
    if reading is not None:
        probe = objects["temperature_sensor chamber_probe"] = Mock()
        probe.get_status.return_value = {"temperature": reading}
    if reading == 24.0:
        send(action="fan2.percent", value=50)
        objects["gcode"].run_script_from_command.assert_called_once_with("M106 P2 S128")
    else:
        with pytest.raises(ValueError, match="telemetry"):
            send(action="fan2.percent", value=50)
        objects["gcode"].run_script_from_command.assert_not_called()


def test_check_heaters_again_after_refresh(host):
    objects, send = host
    objects["heater_generic chamber"].get_status.return_value = {"target": 10}
    with pytest.raises(ValueError, match="heaters"):
        send(action="fan2.percent")
    objects["gcode"].run_script_from_command.assert_not_called()


@pytest.mark.parametrize(
    "reply", [b'{"id":1,"result":{"accepted":true}}\x03', b"", b"{}\x03", b"x" * 4097]
)
def test_one_local_request_no_retry(monkeypatch, tmp_path, reply):
    sock = MagicMock()
    sock.return_value.__enter__.return_value = sock
    sock.recv.side_effect = [reply[:4], reply[4:]]
    monkeypatch.setattr(actions.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(actions.socket, "socket", sock)
    event = {"action": "light", "value": 1, "job": 0, "sample": 100, "instance": INSTANCE}
    with nullcontext() if reply.startswith(b'{"id"') else pytest.raises(ValueError):
        actions.send(tmp_path / "klippy.sock", event)
    sock.connect.assert_called_once_with(str(tmp_path / "klippy.sock"))
    sock.sendall.assert_called_once()
    raw = sock.sendall.call_args.args[0]
    assert raw.endswith(b"\x03") and json.loads(raw[:-1]) == {
        "id": 1,
        "method": "plus4/panel",
        "params": {"event": event},
    }


@pytest.mark.parametrize(
    "widget,value,expected",
    [
        (2, 89, None),
        (2, 90, "flow.percent"),
        (3, 50, "speed.percent"),
        (2, 101, None),
        (3, 49, None),
        (3, 100, "speed.percent"),
    ],
)
def test_print_factor_requires_same_checked_job_and_pause_stays_available(widget, value, expected):
    def printing(t, event):
        sample = frame(t, event, page=17, job=42)
        sample["result"]["status"].update(
            {
                "print_stats": {"state": "printing", "filename": "job.gcode"},
                "virtual_sdcard": {"is_active": True, "progress": 0.5},
                "plus4_job": {"checked": True, "ok": True},
                "gcode_macro M600": {"pending": False},
            }
        )
        return sample

    first = printing(1, b"")
    second = printing(2, bytes([113, 17, widget, value, 0]) + END)
    third = printing(3, b"\x65\x11\x01\x01" + END)
    assert replay(first, second, third) == [None, expected, "pause"]
    second["result"]["status"]["plus4_box_guard"] = {"latched": True}
    assert replay(first, second) == [None, None]


@pytest.mark.parametrize(
    "action,value,command",
    [
        ("speed.percent", 75, "M220 S75"),
        ("flow.percent", 95, "M221 S95"),
        ("speed.percent", 101, None),
        ("flow.percent", 89, None),
    ],
)
def test_endpoint_revalidates_print_adjustments(host, action, value, command):
    objects, send = host
    stats = objects["print_stats"]
    stats.print_start_time = 1.0
    stats.get_status.return_value = {"state": "printing"}
    objects["virtual_sdcard"].is_active.return_value = True
    objects["plus4_job"] = Mock()
    objects["plus4_job"].get_status.return_value = {"checked": True, "ok": True}
    objects["gcode_macro M600"] = Mock()
    objects["gcode_macro M600"].get_status.return_value = {"pending": False}
    if command:
        send(action=action, value=value, job=1000000)
        objects["gcode"].run_script_from_command.assert_called_once_with(command)
    else:
        with pytest.raises(ValueError):
            send(action=action, value=value, job=1000000)
        objects["gcode"].run_script_from_command.assert_not_called()


OPEN_CANCEL = b"\x65\x11\x00\x01" + END
CONFIRM_CANCEL = b"\x65\x35\x00\x01" + END


def dialog(t, event=b"", *, page=53, job=42, paused=True):
    sample = frame(t, event, page=page, job=job)
    sample["result"]["status"].update(
        {
            "print_stats": {"state": "paused" if paused else "printing", "filename": "job.gcode"},
            "virtual_sdcard": {"is_active": not paused, "progress": 0.5},
            "pause_resume": {"is_paused": paused},
        }
    )
    return sample


@pytest.mark.parametrize("paused", [False, True])
def test_cancel_needs_print_page_then_confirmed_dialog_for_same_job(paused):
    start = dialog(1, page=17, paused=paused)
    opened = dialog(2, OPEN_CANCEL, paused=paused)
    confirm = dialog(4, CONFIRM_CANCEL, paused=paused)
    assert replay(start, opened, dialog(3, paused=paused), confirm) == [None, None, None, "cancel"]
    assert replay(start, opened, confirm, dialog(5, CONFIRM_CANCEL))[-1] is None
    for frames in (
        [dialog(3), confirm],
        [start, opened, dialog(4, CONFIRM_CANCEL, job=43)],
        [start, opened, dialog(4, CONFIRM_CANCEL + CONFIRM_CANCEL)],
        [start, opened, dialog(3, b"\x65\x35\x01\x01" + END, page=17), dialog(3.5), confirm],
        [start, opened, dialog(3, page=17), dialog(3.5), confirm],
        [start, opened, dialog(5, CONFIRM_CANCEL)],
        [start, opened, *(dialog(t) for t in range(3, 14)), dialog(14, CONFIRM_CANCEL)],
    ):
        assert not any(replay(*frames))
    normal = list(session.replay([start, opened, confirm], "2.1.3", host_ui="2.1.3"))
    assert normal[-1]["properties"] == 0 and "action" not in normal[-1]


@pytest.mark.parametrize("paused", [True, False])
@pytest.mark.parametrize("fault", [None, "other_job", "transition", "sd", "wrong_value", "ended"])
def test_cancel_uses_existing_cleanup_only_for_exact_sd_job(host, paused, fault):
    objects, send = host
    stats = objects["print_stats"]
    stats.print_start_time = 1.0
    stats.get_status.return_value = {"state": "paused" if paused else "printing"}
    sd = objects["virtual_sdcard"]
    sd.is_active.return_value = not paused
    pause = objects["pause_resume"]
    pause.is_paused = pause.pause_command_sent = pause.sd_paused = paused
    fields = {"action": "cancel", "value": 1, "job": 1000000}
    if fault == "other_job":
        fields["job"] += 1
    if fault == "transition":
        pause.pause_command_sent = not paused
    if fault == "sd":
        sd.is_active.return_value = paused
    if fault == "wrong_value":
        fields["value"] = 0
    if fault == "ended":
        stats.get_status.return_value = {"state": "complete"}
    command = objects["gcode"].run_script_from_command
    if fault:
        with pytest.raises(ValueError):
            send(**fields)
        command.assert_not_called()
    else:
        send(**fields)
        with pytest.raises(ValueError):
            send(**fields)
        command.assert_called_once_with("CANCEL_PRINT")


def test_paired_host_opens_dialog_and_waits_for_the_destination_page():
    start = dialog(1, page=17)
    opened = dialog(2, OPEN_CANCEL, page=17)
    opened["navigation_hex"] = "66 35 ff ff ff"
    confirm = dialog(3, CONFIRM_CANCEL)
    assert replay(start, opened, confirm) == [None, None, "cancel"]
    for reply in ("", "66 11 ff ff ff", "66 03 ff ff ff"):
        with pytest.raises(ValueError):
            replay(start, opened | {"navigation_hex": reply}, confirm)


def test_dialog_back_returns_to_print_without_cancellation_and_forgets_confirmation():
    back = dialog(3, b"\x65\x35\x01\x01" + END)
    back["navigation_hex"] = "66 11 ff ff ff"
    records = [
        dialog(1, page=17),
        dialog(2, OPEN_CANCEL),
        back,
        dialog(4),
        dialog(5, CONFIRM_CANCEL),
    ]
    reports = list(session.replay(records, "2.1.3", host_ui="2.1.3", controls=True))
    assert reports[2]["page"] == 17 and reports[2]["properties"] > 0
    assert not any(r["action"] for r in reports)


def test_paired_idle_control_navigation_only_writes_the_confirmed_destination():
    samples = [
        frame(1),
        frame(2, b"\x65\x03\x22\x01" + END) | {"navigation_hex": "66 23 ff ff ff"},
        frame(3, b"\x65\x23\x21\x01" + END, page=35) | {"navigation_hex": "66 03 ff ff ff"},
    ]
    reports = list(session.replay(samples, "2.1.3", host_ui="2.1.3", controls=True))
    assert [(r["page"], r["properties"]) for r in reports] == [(3, 3), (35, 9), (3, 3)]
    assert not any(r["action"] for r in reports)
    samples[1]["navigation_hex"] = "66 03 ff ff ff"
    with pytest.raises(ValueError, match="destination"):
        replay(*samples)


@pytest.mark.parametrize(
    "widget,heater,action",
    [
        (0, "extruder", "extruder.target"),
        (1, "heater_bed", "bed.target"),
        (2, "heater_generic chamber", "chamber.target"),
    ],
)
def test_idle_control_can_turn_off_only_an_installed_active_heater(widget, heater, action):
    first = frame(1, page=35)
    off = frame(2, bytes([113, 35, widget, 0, 0]) + END, page=35)
    sample = off["result"]["status"]
    assert replay(first, off) == [None, None]
    sample[heater]["target"] = 40
    assert replay(first, off) == [None, action]
    for bad in (1, 39, 40, 255):
        more = off | {"events_hex": (bytes([113, 35, widget, bad, 0]) + END).hex()}
        assert replay(first, more) == [None, None]
    sample["pause_resume"]["is_paused"] = True
    assert replay(first, off) == [None, None]
    sample["pause_resume"]["is_paused"] = False
    sample["virtual_sdcard"]["is_active"] = True
    assert replay(first, off) == [None, None]
    if widget == 2:
        sample["virtual_sdcard"]["is_active"] = False
        del sample[heater]
        sample["temperature_sensor chamber_probe"] = {"temperature": 21}
        assert replay(first, off) == [None, None]


@pytest.mark.parametrize(
    "heater,action,command",
    [
        ("extruder", "extruder.target", "M104 S0"),
        ("heater_bed", "bed.target", "M140 S0"),
        ("heater_generic chamber", "chamber.target", "M141 S0"),
    ],
)
@pytest.mark.parametrize("fault", [None, "active", "pause", "positive", "missing", "cold", "busy"])
def test_endpoint_limits_heater_events_to_idle_shutdown(host, heater, action, command, fault):
    objects, send = host
    objects[heater].get_status.return_value = {"target": 0 if fault == "cold" else 40}
    if fault == "missing":
        del objects[heater]
    objects["pause_resume"].is_paused = fault == "pause"
    objects["virtual_sdcard"].is_active.return_value = fault == "active"
    if fault == "busy":
        objects["idle_timeout"].get_status.return_value = {"state": "Printing"}
    run = objects["gcode"].run_script_from_command
    if fault:
        with pytest.raises(ValueError):
            send(action=action, value=int(fault == "positive"))
        run.assert_not_called()
    else:
        send(action=action, value=0)
        run.assert_called_once_with(command)


@pytest.mark.parametrize("terminal,page", [("complete", 17), ("cancelled", 53)])
def test_paired_session_follows_checked_job_start_and_finish(terminal, page):
    start = dialog(2, page=3, paused=False)
    start["result"]["status"]["plus4_job"] = {"checked": True, "ok": True}
    start["navigation_hex"] = "66 11 ff ff ff"
    last = frame(4, page=page)
    last["result"]["status"]["print_stats"]["state"] = terminal
    last["navigation_hex"] = "66 03 ff ff ff"
    records = [frame(1), start, dialog(3, OPEN_CANCEL if page == 53 else b"", page=page), last]
    reports = list(session.replay(records, "2.1.3", host_ui="2.1.3", controls=True))
    assert [r["page"] for r in reports] == [3, 17, page, 3]
    assert reports[1]["properties"] >= 7 and reports[-1]["properties"] == 3
    assert not any(r["action"] for r in reports)
    # Status-only sessions and unmatched or interrupted transitions must not steer the UI.
    del start["navigation_hex"]
    normal = list(session.replay([frame(1), start], "2.1.3", host_ui="2.1.3"))
    assert normal[-1]["page"] == 3
    assert replay(frame(1, identity="c" * 32), start) == [None, None]
    assert replay(frame(1), start | {"events_hex": PRESS.hex()}) == [None, None]
    start["result"]["status"]["plus4_job"]["ok"] = False
    assert replay(frame(1), start) == [None, None]
