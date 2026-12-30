"""No devices, service lookup or network in panel session tests."""

import json
from contextlib import nullcontext
from threading import Event

import pytest

from unofficial.screen import bench, render, session
from unofficial.screen.__main__ import main
from unofficial.screen.protocol import END, PAGE_QUERY

READY = b"\x88" + END
HOME = b"\x66\x03" + END
TOUCH = b"\x65\x03\x02\x01" + END  # Motor-off widget, never dispatched
STATUS = {
    "webhooks": {"state": "ready"},
    "extruder": {"temperature": 23},
    "heater_bed": {"temperature": 22},
    "heater_generic chamber": {"temperature": 21},
}


def record(now, events=b"", reply=HOME):
    return {
        "events_hex": events.hex(),
        "now": now,
        "result": {"eventtime": now, "status": STATUS},
        "reply_hex": reply.hex(),
    }


def test_reconnect_replay_reuses_only_confirmed_pages(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(bench, "_exclusive_port", lambda *a: pytest.fail("UART opened"))
    monkeypatch.setattr(bench, "_sample", lambda *a: pytest.fail("live query"))
    records = [
        record(1, READY),
        record(2, TOUCH),
        {"events_hex": "86 ff ff ff"},
        {},
        record(5, b"\x87" + END),
        record(6, reply=READY),
        record(7),
    ]
    trace = tmp_path / "cycles.jsonl"
    trace.write_text("".join(json.dumps(item) + "\n" for item in records))
    main(["session", "--panel", "2.1.3", "--host-ui", "2.1.3", "--trace", str(trace)])
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [item["page"] for item in output] == [3, 3, None, None, 3, None, 3]
    assert [item["properties"] for item in output] == [3, 3, 0, 0, 3, 0, 3]
    assert [item["events"] for item in output] == [
        ["ready"],
        ["touch"],
        ["sleep"],
        [],
        ["wake"],
        ["ready"],
        [],
    ]


@pytest.mark.parametrize(
    "raw",
    [
        HOME,
        b"\x91" + END,
        b"\x70secret" + END,
        b"\x01" + END,
        b"\x65\x03\x03\x01" + END,
        b"\x65\x03\x02\x07" + END,
        b"\x65\x11\x01\x01" + END,
        b"\x71\x23\x01\x00\x00" + END,
        TOUCH[:-1],
        READY * 9,
        READY + TOUCH,
    ],
)
def test_uncertain_inbound_traffic_stops_the_session(raw):
    with pytest.raises(ValueError):
        list(session.replay([record(1), record(2, raw)], "2.1.1", host_ui="2.1.1"))


def test_only_a_new_query_can_confirm_the_page_after_a_touch():
    snapshots = [
        record(1),
        record(2, reply=TOUCH),
        record(3, reply=HOME + TOUCH),
        record(4, reply=READY + b"\x86" + END),
        record(5, b"\x87" + END),
    ]
    result = list(session.replay(snapshots, "2.1.3", host_ui="2.1.3"))
    assert [item["page"] for item in result] == [3, None, None, None, 3]
    assert result[3]["sleeping"] is True
    with pytest.raises(ValueError):
        list(session.replay([record(1), record(2, reply=TOUCH + HOME)], "2.1.3", host_ui="2.1.3"))


def test_reconnect_uses_the_newly_confirmed_page_for_widgets_and_touches():
    control = record(2, b"\x65\x03\x22\x01" + END, b"\x66\x23" + END)
    control["result"]["status"] = {
        **{name: {**obj, "target": 0} for name, obj in STATUS.items() if "temperature" in obj},
        **{f"output_pin fan{n}": {"value": 0} for n in (0, 2, 3)},
        "webhooks": {"state": "ready"},
    }
    records = [record(1), control, record(3, b"\x65\x23\x21\x00" + END)]
    result = list(session.replay(records, "2.1.3", host_ui="2.1.3"))
    assert [item["properties"] for item in result] == [3, 9, 3]
    records[-1] = record(3, TOUCH)
    with pytest.raises(ValueError, match="Touch"):
        list(session.replay(records, "2.1.3", host_ui="2.1.3"))


@pytest.mark.parametrize("bad", ["stale", "repeated", "invalid", "unready", "unsafe", "old_ui"])
def test_reconnect_cannot_reuse_stale_data_or_enter_an_unknown_page(bad):
    second = record(2, READY)
    if bad == "stale":
        second["now"] = 4
    elif bad == "repeated":
        second["result"]["eventtime"] = 1
    elif bad == "invalid":
        second["result"]["eventtime"] = True
    elif bad == "unready":
        second["result"]["status"] = {"webhooks": {"state": "shutdown"}}
    else:
        second["reply_hex"] = "66 2e ff ff ff" if bad == "unsafe" else "66 23 ff ff ff"
    with pytest.raises(ValueError):
        list(session.replay([record(1), second], "2.1.1", host_ui="2.1.1"))


def test_session_requires_independent_identities_and_explicit_mode():
    with pytest.raises(ValueError, match="versions differ"):
        session.watch("2.1.3", host_ui="2.1.1", write_status=True)
    with pytest.raises(ValueError, match="write-status"):
        session.watch("2.1.3", host_ui="2.1.3")
    args = ["session", "--panel", "2.1.3", "--host-ui", "2.1.3"]
    for flags in [[], ["--trace", "no-such-file", "--write-status"]]:
        with pytest.raises(SystemExit):
            main([*args, *flags])


def test_interrupted_property_batch_requires_new_status_and_confirmation(monkeypatch):
    class Clock(Event):
        now = 10

        def wait(self, interval):
            self.now += interval
            return self.now == 13

    class Port:
        def __init__(self):
            self.buffer = READY
            self.written = []

        @property
        def in_waiting(self):
            return min(len(self.buffer), 1)  # Exercise interrupted frames byte by byte.

        def write(self, frame):
            self.written.append(frame)
            if frame == PAGE_QUERY:
                self.buffer = HOME
            elif frame.startswith(b"n0") and clock.now == 10:
                self.buffer = TOUCH
            elif frame.startswith(b"n0") and clock.now == 11:
                self.buffer = READY
            return len(frame)

        def read(self, size):
            data, self.buffer = self.buffer[:size], self.buffer[size:]
            return data

    clock, port = Clock(), Port()

    def sample():
        return {**STATUS, "extruder": {"temperature": clock.now}}

    monkeypatch.setattr(bench, "_exclusive_port", lambda *args: nullcontext(port))
    monkeypatch.setattr(bench, "monotonic", lambda: clock.now)
    monkeypatch.setattr(bench, "_sample", lambda *a: (clock.now, sample()))
    assert session.watch("2.1.3", host_ui="2.1.3", write_status=True, stop=clock) == 1
    assert port.written == [
        PAGE_QUERY,
        b"n0.val=10" + END,
        PAGE_QUERY,
        b"n0.val=11" + END,
        PAGE_QUERY,
        *render({**STATUS, "extruder": {"temperature": 12}}),
    ]
