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
