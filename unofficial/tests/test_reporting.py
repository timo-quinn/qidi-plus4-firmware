"""Broker interactions use synthetic identifiers and a controllable acknowledgement."""

import json

import pytest

from unofficial.handover import reporting


class Broker:
    def __init__(self):
        self.sent = []
        self.ack = False

    def publish(self, topic, payload, *, qos, retain):
        self.sent.append((topic, json.loads(payload), qos, retain))
        return self

    def is_published(self):
        return self.ack


@pytest.fixture
def session():
    broker = Broker()
    s = reporting.Session(broker, serial="EXAMPLE", version="test", ver="alpha", clock=lambda: 1234)
    s.connect(shard="a1", user="abc")
    assert broker.sent.pop() == ("up/a1", {"server": "online"}, 0, True)
    return s, broker


def test_debounce_retry_without_missing_uid_and_bound_only_summary(session):
    s, broker = session
    s.changed(0, "summary", "standby", bound=False)
    s.changed(0.25, "jobState", "printing", bound=True)
    s.poll(1)
    assert not broker.sent
    s.poll(1.25)
    topic, envelope, qos, retain = broker.sent.pop()
    assert (topic, qos, retain) == ("up/a1", 1, False)
    assert envelope == {
        "v": 1,
        "serialNumber": "EXAMPLE",
        "ver": "alpha",
        "version": "test",
        "ts": 1234000,
        "event": "jobState",
        "data": {
            "online": True,
            "workState": "printing",
            "job": {"uid": "native", "failCause": ""},
        },
    }
    s.poll(6.25)
    s.poll(11.24)
    assert not broker.sent
    s.poll(11.25)
    assert broker.sent.pop()[1] == envelope
    broker.ack = True
    s.poll(12)
    s.changed(13, "jobState", "printing", bound=False)
    s.poll(14)
    assert not broker.sent
    s.changed(15, "summary", "standby", bound=False)
    s.poll(16)
    assert broker.sent.pop()[1]["data"]["bind"] is False
    s.poll(16.1)
    s.changed(17, "summary", "standby", bound=True)
    s.poll(18)
    assert broker.sent.pop()[1]["data"]["bind"] is True


def test_new_trigger_during_ack_wait_wins_and_old_route_is_cleared(session):
    s, broker = session
    s.changed(0, "jobState", "printing", uid="abc1")
    s.poll(1)
    s.changed(1.1, "klipper", "shutdown")
    s.poll(6)
    s.poll(6.1)
    assert [x[1]["event"] for x in broker.sent] == ["jobState", "klipper"]
    s.close()
    assert broker.sent[-1] == ("up/a1", {"server": "offline"}, 0, True)
    s.connect(shard="", user="")
    s.changed(7, "jobState", "printing")
    s.poll(8)
    assert len(broker.sent) == 3


def test_retry_expires_after_five_minutes(session):
    s, broker = session
    s.changed(0, "summary", "standby")
    for t in range(1, 401):
        s.poll(t)
    assert len(broker.sent) == 31
    s.changed(410, "summary", "standby")
    s.poll(411)
    assert len(broker.sent) == 32


def sample(temp):
    return {
        "eventtime": 42,
        "status": {
            "extruder": {"temperature": temp, "target": 200},
            "print_stats": {"state": "printing", "filename": "private.gcode"},
            "virtual_sdcard": {"file_path": "/private/path", "progress": 0.5},
            "plus4_handover": {"instance": "secret"},
        },
    }


def test_focus_initial_incremental_full_expiry_and_replacement(session):
    s, broker = session
    options = {"expireAt": 1239000, "intervalMs": 1000, "fullSyncIntervalSec": 3}
    stale = s.focus("focus.start", dict(options, objects={"print_stats": ["state"]}))
    token = s.focus(
        "focus.start", dict(options, objects={"extruder": [], "virtual_sdcard": ["progress"]})
    )
    assert not s.report(stale, 0, sample(100))
    assert not s.report(None, 0, sample(100))
    assert s.report(token, 0, sample(100))
    first = broker.sent.pop()
    assert first[0] == "u/abc" and first[1]["event"] == "printer_subscribe_status"
    assert first[1]["data"] == {
        "eventtime": 42,
        "status": {
            "extruder": {"temperature": 100, "target": 200},
            "virtual_sdcard": {"progress": 0.5},
        },
    }
    assert not s.report(token, 0.1, sample(110))
    assert s.report(token, 1, sample(111))
    assert broker.sent.pop()[1]["data"]["status"] == {"extruder": {"temperature": 111}}
    assert not s.report(token, 2, sample(111))
    assert s.report(token, 3, sample(111))
    assert "virtual_sdcard" in broker.sent.pop()[1]["data"]["status"]
    s.focus("focus.full", {})
    assert s.report(token, 3.1, sample(111))
    s.clock = lambda: 1239
    assert not s.report(token, 6, sample(150))


def test_focus_refuses_private_objects_and_unsafe_topic_names(session):
    s, broker = session
    with pytest.raises(ValueError):
        s.focus("focus.start", {"expireAt": 1235000, "objects": {"plus4_handover": []}})
    with pytest.raises(ValueError):
        s.connect(shard="a/#", user="user")
    assert not broker.sent


def test_revoke_user_on_reconnect_and_renew_without_losing_cache(session):
    s, broker = session
    token = s.focus("focus.start", {"expireAt": 1235000, "objects": {"print_stats": ["state"]}})
    assert s.report(token, 0, sample(100))
    s.focus("focus.renew", {"expireAt": 1238000})
    s.clock = lambda: 1236
    assert not s.report(token, 2, sample(101))
    s.focus("focus.full", {})
    assert s.report(token, 3, sample(101))
    s.connect(shard="a1", user=None)
    assert not s.report(token, 4, sample(102))
    new = s.focus("focus.start", {"expireAt": 1238000, "objects": {"print_stats": []}})
    assert not s.report(new, 5, sample(103))
    assert len(broker.sent) == 3


def test_observe_live_status_once_per_transition(session):
    s, broker = session
    state = sample(100)
    state["status"]["webhooks"] = {"state": "ready"}
    state["status"]["plus4_handover"]["instance"] = "example"
    options = {"expireAt": 1239000, "objects": {"display_status": ["progress"], "print_stats": []}}
    s.focus("focus.start", options)
    mapping = {"printing": ("jobState", "printing"), "shutdown": ("klipper", "shutdown")}
    for t in (0, 0.5, 1):
        s.observe(t, state, mapping, bound=True)
    assert [row[0] for row in broker.sent] == ["u/abc", "up/a1"]
    fields = broker.sent[0][1]["data"]["status"]
    assert fields == {"print_stats": {"state": "printing"}, "display_status": {"progress": 0.5}}
    assert broker.sent[1][1]["data"]["job"]["uid"] == "native"
    broker.ack = True
    state["status"]["webhooks"]["state"] = "shutdown"
    s.observe(2, state, mapping, bound=True)
    s.observe(3, state, mapping, bound=True)
    assert broker.sent[-1][1]["event"] == "klipper"
    state["status"]["plus4_handover"]["instance"] = "replacement"
    with pytest.raises(ValueError):
        s.observe(4, state, mapping, bound=True)
    assert not s.up and not s.user


def test_publish_failure_can_be_superseded_and_new_session_resends(session, monkeypatch):
    s, broker = session
    s.changed(0, "summary", "standby")

    def failed(*args, **kwargs):
        raise OSError

    with monkeypatch.context() as scoped:
        scoped.setattr(broker, "publish", failed)
        s.poll(1)
    s.poll(5.9)
    assert not broker.sent
    s.changed(5.9, "jobState", "paused", uid="abc", fail_cause="blocked")
    s.poll(6)
    assert not broker.sent
    s.poll(7)
    assert broker.sent[-1][1]["data"]["job"] == {"uid": "abc", "failCause": "blocked"}
    broker.ack = True
    s.poll(7.1)
    s.connect(shard="b2", user="")
    s.changed(8, "jobState", "paused", uid="abc", fail_cause="blocked")
    s.poll(9)
    assert broker.sent[-1][0] == "up/b2" and broker.sent[-1][1]["event"] == "jobState"


@pytest.mark.parametrize(
    ("value", "expected"), [(None, "native"), ("", "native"), ("batch-173", "batch-173")]
)
def test_job_identity_and_focused_hardware_status(session, value, expected):
    s, broker = session
    report = sample(100)
    report["status"].update(
        {
            "plus4_handover": {"instance": "example"},
            "webhooks": {"state": "ready"},
            "display_status": {"progress": 0.75, "message": "private"},
            "temperature_sensor chamber_guard": {"temperature": 38.2, "private": 23},
            "temperature_fan adaptive_board_fan": {"temperature": 43, "target": 40, "speed": 0.4},
            "fan": {"speed": 0.7},
            "gcode_move": {"speed_factor": 0.8, "extrude_factor": 1.1, "position": [123]},
        }
    )
    report["status"]["print_stats"]["uid"] = value
    wanted = {
        "display_status": {"progress": 0.75},
        "temperature_sensor chamber_guard": {"temperature": 38.2},
        "temperature_fan adaptive_board_fan": {"temperature": 43, "target": 40, "speed": 0.4},
        "fan": {"speed": 0.7},
        "gcode_move": {"speed_factor": 0.8, "extrude_factor": 1.1},
    }
    s.focus("focus.start", {"expireAt": 1239000, "objects": {key: [] for key in wanted}})
    for tick in (0, 1):
        s.observe(tick, report, {"printing": ("jobState", "busy")}, bound=True)
    assert broker.sent[0][1]["data"]["status"] == wanted
    assert broker.sent[1][1]["data"]["job"]["uid"] == expected
    assert "private" not in str(broker.sent)


def test_renew_adjusts_cadence_without_replacing_fields_or_corrupting_expiry(session):
    s, broker = session
    token = s.focus("focus.start", {"expireAt": 1239000, "objects": {"extruder": []}})
    assert s.report(token, 0, sample(100))
    assert s.focus("focus.renew", {"intervalMs": 500, "fullSyncIntervalSec": 2}) is token
    assert not s.report(token, 0.4, sample(110))
    assert s.report(token, 0.5, sample(111))
    assert broker.sent[-1][1]["data"]["status"] == {"extruder": {"temperature": 111}}
    with pytest.raises(ValueError):
        s.focus("focus.renew", {"expireAt": 0, "intervalMs": 0, "fullSyncIntervalSec": -1})
    assert not s.report(token, 0.7, sample(112))
    assert s.report(token, 2, sample(111))
    assert broker.sent[-1][1]["data"]["status"]["extruder"]["target"] == 200


def test_box_focus_projects_only_public_hardware_with_reload_deltas(session):
    client, broker = session
    token = client.focus(
        "focus.start",
        {
            "expireAt": 1235000,
            "objects": {
                "multi_color_controller": [],
                "box_extras": ["loaded_slot", "e_endstop_state"],
                "box_stepper slot2": [],
                "aht10 box1": ["humidity"],
            },
        },
    )
    colour = {"phase": "printing", "automatic": True, "auto_reload": True, "operation_slot": None}
    state = {
        "webhooks": {"state": "ready"},
        "plus4_handover": {
            "instance": "private",
            "slot": "slot2",
            "box_activity": {"colour": colour},
            "job_uid": "private",
        },
        "plus4_box box1": {
            "online": True,
            "path_occupied": True,
            "present": [False, False, True, True],
            "motion_edges": 3,
            "lane_changes": [0] * 4,
        },
        "plus4_box_guard": {"slot": "slot2", "state": "armed", "latched": False},
        "filament_switch_sensor filament": {"filament_detected": True, "enabled": True},
        "aht10 box1": {"humidity": 38.6, "temperature": 27},
        "multi_color_controller": {"box": {"path": "private"}, "task": {"filename": "private"}},
        "box_extras": {"loaded_slot": "private"},
    }
    data = {"status": state, "eventtime": 1}
    assert client.report(token, 0, data)
    first = broker.sent[-1][1]["data"]["status"]
    assert "private" not in json.dumps(first)
    assert first["box_extras"] == {"loaded_slot": "slot2", "e_endstop_state": 1}
    assert first["box_stepper slot2"] == {"runout_button": 0}
    assert first["aht10 box1"] == {"humidity": 38.6}
    controller = first["multi_color_controller"]
    assert controller["auto_reload_detect"] == 1
    assert controller["box"]["box0_aht20_humidity"] == 38
    assert len(controller["box"]) == 441
    assert not client.report(token, 1, data)
    activity = state["plus4_handover"]["box_activity"]
    activity["reading"] = {"lane": 2, "counter": 0, "raw": "private"}
    # A loaded path cannot represent a stationary read.
    assert not client.report(token, 1.1, data)
    activity["reading"] = None
    colour["auto_reload"] = False
    assert client.report(token, 2, data)
    assert broker.sent[-1][1]["data"]["status"] == {
        "multi_color_controller": {"auto_reload_detect": 0}
    }
    state["plus4_box box1"]["online"] = False
    assert client.report(token, 3, data)
    delta = broker.sent[-1][1]["data"]["status"]
    assert delta["box_extras"]["loaded_slot"] is None
    assert delta["multi_color_controller"]["box_count"] == 0
    assert delta["box_stepper slot2"]["runout_button"] is None
    state["plus4_box box1"].update(online=True, path_occupied=False)
    state["filament_switch_sensor filament"]["filament_detected"] = False
    state["plus4_box_guard"].update(state="disarmed", slot=None)
    activity["colour"] = None
    activity["reading"] = {"lane": 2, "counter": 0, "raw": "private"}
    assert client.report(token, 4, data)
    flat = broker.sent[-1][1]["data"]["status"]["multi_color_controller"]["box"]
    assert len(flat) == 441 and flat["box0_filament_info_2_read_rfid_state"] == 1
    activity["reading"] = None
    assert client.report(token, 5, data)
    flat = broker.sent[-1][1]["data"]["status"]["multi_color_controller"]["box"]
    assert flat["box0_filament_info_2_read_rfid_state"] == 0
    assert "private" not in json.dumps(broker.sent)


@pytest.mark.parametrize("loss", ["absent", "offline", "shutdown", "invalid", "partial"])
def test_box_focus_clears_lost_readings_and_republishes_identical_recovery(session, loss):
    client, broker = session
    air, probe = "aht10 box1", "temperature_sensor heater_temp_a_box1"
    alias = "temperature_sensor box1"
    objects = {air: ["humidity"], probe: [], alias: []}
    token = client.focus("focus.start", {"expireAt": 1235000, "objects": objects})
    good = {
        "webhooks": {"state": "ready"},
        "plus4_box box1": {
            "online": True,
            "path_occupied": False,
            "present": [False] * 4,
            "motion_edges": 0,
            "lane_changes": [0] * 4,
        },
        air: {"temperature": 25, "humidity": 49.2},
        alias: {"temperature": 25},
        probe: {"temperature": 26},
    }
    absent = {k: v for k, v in good.items() if k not in objects}

    def send(t, status):
        if client.report(token, t, {"eventtime": t, "status": status}):
            return broker.sent.pop()[1]["data"]["status"]

    assert send(0, absent) is None
    live = {air: {"humidity": 49.2}, alias: {"temperature": 25}, probe: {"temperature": 26}}
    assert send(1, good) == live
    bad = good.copy()
    if loss == "absent":
        bad = absent
    elif loss == "offline":
        bad["plus4_box box1"] = dict(good["plus4_box box1"], online=False)
    elif loss == "shutdown":
        bad["webhooks"] = {"state": "shutdown"}
    elif loss == "invalid":
        bad[air] = {"temperature": 0, "humidity": 0}
        bad[probe] = {"temperature": "private"}
    else:
        bad[air] = {"humidity": 49.2}
        bad[probe] = {}
    cleared = {name: dict.fromkeys(fields) for name, fields in live.items()}
    assert send(2, bad) == cleared
    assert send(3, bad) is None
    one_off = client.snapshot({"status": bad}, reporting.selection(objects))
    assert one_off == ({} if loss == "absent" else cleared)
    client.focus("focus.full", {})
    assert send(4, bad) == cleared
    assert send(5, good) == live


def test_box_focus_never_forwards_an_unverified_client_object(session):
    client, broker = session
    token = client.focus(
        "focus.start", {"expireAt": 1235000, "objects": {"multi_color_controller": []}}
    )
    assert not client.report(
        token, 0, {"status": {"multi_color_controller": {"box": {"private": 1}}}, "eventtime": 4}
    )
    assert not broker.sent


@pytest.mark.parametrize("fields", [None, [], ["state"]])
def test_stock_focus_objects_wrapper_filters_even_all_fields(session, fields):
    s, broker = session
    token = s.focus(
        "focus.start",
        {
            "objects": {"objects": {"print_stats": fields, "virtual_sdcard": None}},
            "expireAt": 1239000,
        },
    )
    state = sample(200)
    state["status"]["print_stats"].update(uid="private", message="private", filament_used=28)
    assert s.report(token, 0, state)
    _, packet, _, _ = broker.sent.pop()
    stats = {"state": "printing"}
    if not fields:
        stats["filament_used"] = 28
    assert packet["data"]["status"] == {"print_stats": stats, "virtual_sdcard": {"progress": 0.5}}
    assert "private" not in str(packet)


@pytest.mark.parametrize(
    "objects",
    [
        {"objects": {}},
        {"objects": None},
        {"objects": {"objects": {"extruder": []}}},
        {"objects": {"print_stats": ["uid"]}},
        {"objects": {"plus4_handover": None}},
        {"objects": {"virtual_sdcard": ["file_path"]}},
        {"objects": {"extruder": False}},
        {"objects": {"extruder": []}, "print_stats": []},
    ],
)
def test_invalid_stock_focus_does_not_replace_selection(session, objects):
    s, broker = session
    before = s.focus("focus.start", {"objects": {"extruder": ["temperature"]}, "expireAt": 1239000})
    with pytest.raises(ValueError):
        s.focus("focus.start", {"expireAt": 1239000, "objects": objects})
    assert s.report(before, 0, sample(201))
    assert broker.sent.pop()[1]["data"]["status"] == {"extruder": {"temperature": 201}}
