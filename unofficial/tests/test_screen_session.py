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


CLIMATE = b"\x66\x87" + END
BOX1 = b"\x65\x87\x00\x01" + END
BOX2 = b"\x65\x87\x01\x01" + END


def climate(now, events=b"", reply=CLIMATE):
    item = record(now, events, reply)
    item["result"]["status"] = {
        **STATUS,
        "plus4_box box1": {"online": True},
        "plus4_box box2": {"online": True},
        "aht10 box1": {"temperature": 27, "humidity": 49},
        "aht10 box2": {"temperature": 32, "humidity": 41},
    }
    return item


def replay213(*records):
    return list(session.replay(records, "2.1.3", host_ui="2.1.3"))


@pytest.mark.parametrize("page", [99, 100, 135])
def test_extended_pages_require_an_event_aware_213_session(page):
    sample = climate(1, reply=bytes([0x66, page]) + END)
    with pytest.raises(ValueError, match="Unsupported"):
        list(session.replay([sample], "2.1.1", host_ui="2.1.1"))
    for panel in ("2.1.1", "2.1.3"):
        with pytest.raises(ValueError, match="Unsupported"):
            bench._refresh(session._Transcript(sample), panel, sample["result"]["status"])


@pytest.mark.parametrize("page", [99, 100])
def test_bed_and_chamber_pages_require_both_readings(page):
    item = record(1, reply=bytes([0x66, page]) + END)
    status = item["result"]["status"] = {
        "webhooks": {"state": "ready"},
        "temperature_sensor bed_probe": {"temperature": 30.5},
        "temperature_sensor chamber_probe": {"temperature": 21.1},
    }
    assert replay213(item)[0]["properties"] == 2
    del status["temperature_sensor chamber_probe"]
    with pytest.raises(ValueError, match="Incomplete"):
        replay213(item)


def test_climate_waits_for_an_explicit_selection_and_drops_it_on_transition():
    results = replay213(
        climate(1),
        climate(2, BOX2),
        climate(3),
        climate(4, BOX1 + BOX1),
        climate(5, READY),
        climate(6, BOX1),
        {"events_hex": "86 ff ff ff"},
        climate(8, b"\x87" + END),
        climate(9, BOX2),
        record(10),
        climate(11),
        climate(12, BOX1, HOME),
        climate(13),
    )
    assert [r["box"] for r in results] == [
        None,
        2,
        2,
        1,
        None,
        1,
        None,
        None,
        2,
        None,
        None,
        None,
        None,
    ]
    assert [r["properties"] for r in results] == [0, 2, 2, 2, 0, 2, 0, 0, 2, 3, 0, 3, 0]


@pytest.mark.parametrize(
    "bad", ["missing", "offline", "sparse", "mixed", "overflow", "changed", "reset"]
)
def test_climate_rejects_ambiguous_or_incomplete_telemetry(bad):
    item = climate(2, BOX2)
    status = item["result"]["status"]
    if bad == "missing":
        del status["aht10 box2"]["temperature"]
    elif bad == "offline":
        status["plus4_box box2"]["online"] = False
    elif bad == "sparse":
        del status["plus4_box box1"]
    elif bad == "mixed":
        status["box_extras"] = {"boxes": []}
    elif bad == "overflow":
        status["aht10 box2"]["humidity"] = 101
    elif bad == "reset":
        status["aht10 box2"] = {"temperature": 0.0, "humidity": 0.0}
    else:
        status["plus4_box box3"] = {"online": True}
    with pytest.raises(ValueError):
        replay213(climate(1), item)


def test_no_inferred_or_conflicting_box_identity():
    with pytest.raises(ValueError):
        replay213(climate(1, BOX1))
    with pytest.raises(ValueError):
        replay213(climate(1), climate(2, BOX1 + BOX2))
    with pytest.raises(ValueError):
        replay213(climate(1), climate(2, b"\x65\x87\x02\x01" + END))
    single = climate(1)
    del single["result"]["status"]["plus4_box box2"]
    del single["result"]["status"]["aht10 box2"]
    assert replay213(single)[0]["properties"] == 0


def test_panel_uses_only_confirmed_native_box_readings_and_discards_interrupted_pairs(monkeypatch):
    class Port:
        def __init__(self):
            self.buffer = b""
            self.sent = []

        def fileno(self):
            return 9

        @property
        def in_waiting(self):
            return len(self.buffer)

        def read(self, size):
            data, self.buffer = self.buffer[:size], self.buffer[size:]
            return data

        def write(self, frame):
            self.sent.append(frame)
            if frame == PAGE_QUERY:
                self.buffer = CLIMATE
            elif clock.now == 12 and frame.startswith(b"t0."):
                self.buffer = BOX2
            return len(frame)

    class Clock(Event):
        now = 10

        def wait(self, interval):
            self.now += interval
            port.buffer = {11: BOX2, 12: BOX1, 14: BOX2}.get(self.now, b"")
            return self.now == 15

    def query(objects, timeout):
        assert all(
            f"plus4_box box{i}" in objects and f"aht10 box{i}" in objects for i in range(1, 5)
        )
        return clock.now, climate(clock.now)["result"]["status"]

    port, clock = Port(), Clock()
    monkeypatch.setattr(bench, "_exclusive_port", lambda *args: nullcontext(port))
    monkeypatch.setattr(bench, "monotonic", lambda: clock.now)
    monkeypatch.setattr(bench, "_check_owner", lambda fd: None)
    monkeypatch.setattr(bench.moonraker, "query_timed", query)
    assert session.watch("2.1.3", host_ui="2.1.3", write_status=True, stop=clock) == 2
    assert port.sent == [
        PAGE_QUERY,
        PAGE_QUERY,
        b't0.txt="41"' + END,
        b't1.txt="32"' + END,
        PAGE_QUERY,
        b't0.txt="49"' + END,
        PAGE_QUERY,
        PAGE_QUERY,
        b't0.txt="41"' + END,
        b't1.txt="32"' + END,
    ]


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


def boot_record(now, event=READY, reply=HOME):
    item = record(now, event, reply)
    item["result"]["status"] = {
        **STATUS,
        "print_stats": {"state": "standby"},
        "pause_resume": {"is_paused": False},
        "virtual_sdcard": {"is_active": False},
    }
    return item


def test_global_startup_needs_explicit_fresh_ready_and_home_confirmation():
    state = session._Session("2.1.3", "2.1.3", initialize=True)
    for when, event in enumerate((b"", READY, b"\x87" + END, b"", READY), 1):
        port = session._Transcript(boot_record(when, event))
        orig = port.write
        frames = []

        def write(frame, orig=orig, frames=frames):
            frames.append(frame)
            return orig(frame)

        port.write = write
        result = state.cycle(port, port.sample)
        assert result["initialized"] is (event == READY)
        prefix = (
            [b"logo.version.val=0020103" + END, b"logo.region.val=1" + END, b"page 3" + END]
            if event == READY
            else []
        )
        assert frames == prefix + [PAGE_QUERY, *render(STATUS, 3, panel="2.1.3")]
    with pytest.raises(ValueError, match="home page"):
        list(
            session.replay(
                [boot_record(1, reply=CLIMATE)], "2.1.3", host_ui="2.1.3", initialize=True
            )
        )
    with pytest.raises(ValueError):
        list(
            session.replay(
                [boot_record(1, READY + READY)], "2.1.3", host_ui="2.1.3", initialize=True
            )
        )
    with pytest.raises(ValueError):
        list(session.replay([], "2.1.1", host_ui="2.1.1", initialize=True))


@pytest.mark.parametrize(
    "name,change",
    [
        ("print_stats", {"state": "printing"}),
        ("webhooks", {}),
        ("pause_resume", {"is_paused": True}),
        ("virtual_sdcard", {}),
        ("extruder", {}),
    ],
)
def test_no_boot_writes_with_incomplete_or_busy_status(name, change):
    item = boot_record(1)
    item["result"]["status"][name] = change
    port = session._Transcript(item)
    port.write = lambda frame: pytest.fail("unexpected panel command")
    with pytest.raises(ValueError):
        session._Session("2.1.3", "2.1.3", initialize=True).cycle(port, port.sample)
