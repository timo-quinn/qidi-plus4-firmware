"""2.1.3 display and QIDIStudio requests against the independent dryer model."""

import io
import json
import sys

import pytest

from unofficial.handover import drying, reporting
from unofficial.tests.test_box_dryer import reading

STUDIO = (
    "SAVE_VARIABLE VARIABLE=BOX_DRYING_ROLL_ENABLE VALUE=0\nBOX_START_DRYING BOX=1 TIME=2 TEMP=40"
)
PANEL = "ENABLE_BOX_DRY BOX=1 END_TIME=2 TEMP=40"


def sample(t, script=None, temp=22, airflow=True):
    status = reading(temp)
    status["plus4_box box1"]["lane_changes"] = [0] * 4
    status["plus4_handover"] = {"slot": "slot0", "instance": "private"}
    return {"now": t, "sampled_at": t, "airflow": airflow, "status": status, "script": script}


@pytest.mark.parametrize(
    ("start", "stop"), [(STUDIO, "BOX_STOP_DRYING BOX=1"), (PANEL, "DISABLE_BOX_DRY BOX=1")]
)
def test_client_cycle_has_one_timer_and_stops_on_either_interface(start, stop):
    cycle = drying.Session()
    row = sample(0, start)
    response = cycle.update(**row)
    assert response["phase"] == "airflow" and response["fans"] and not response["heat"]
    assert "private" not in json.dumps(response)
    assert "box_activity" not in row["status"]["plus4_handover"]
    assert cycle.update(**sample(2))["heat"]
    for t in range(3, 62):
        response = cycle.update(**sample(t, temp=40))
    assert response["phase"] == "holding"
    assert response["box"] == {"dry_state": 1, "box_target_temp": 40, "end_time": 119}
    data = cycle.decorate(sample(61)["status"])
    s = reporting.Session(None, serial="test", version="1", ver="1")
    result = s.snapshot(
        {"eventtime": 61, "status": data},
        {"multi_color_controller": ["box"], "box_extras": ["boxes"]},
    )
    for field, val in response["box"].items():
        assert result["multi_color_controller"]["box"]["box0_" + field] == val
        assert result["box_extras"]["boxes"][0][field] == val
        assert result["box_extras"]["boxes"][1][field] is None
    response = cycle.update(**sample(62, stop, temp=38))
    assert response["phase"] == "cooling" and response["fans"] and not response["heat"]
    assert response["box"] == {"dry_state": 0, "box_target_temp": 0, "end_time": 0}
    for t in range(63, 69):
        response = cycle.update(**sample(t))
    assert response["phase"] == "complete" and not response["fans"]


@pytest.mark.parametrize(
    "script",
    [
        STUDIO.replace("VALUE=0", "VALUE=1"),
        PANEL + "\nG28",
        STUDIO.replace("BOX=1", "BOX=2"),
        PANEL.replace("END_TIME=2", "END_TIME=0"),
        PANEL.replace("40", "51"),
        PANEL.replace("=2 ", "=25 "),
        "SAVE_VARIABLE VARIABLE=BOX_DRYING_ROLL_ENABLE VALUE=0",
        STUDIO + "\n",
        PANEL + " END_TIME=1",
        "BOX_START_DRYING BOX=1 TIME=2 TEMP=40",
        "DISABLE_BOX_DRY BOX=1",
    ],
)
def test_invalid_drying_input_never_starts(script):
    cycle = drying.Session()
    with pytest.raises(ValueError):
        cycle.update(**sample(0, script))
    assert cycle.model is None


def test_client_duration_includes_warmup_and_cannot_be_extended():
    cycle = drying.Session()
    cycle.update(**sample(0, PANEL.replace("=2 ", "=1 ")))
    cycle.update(**sample(2))
    for t in range(4, 3601, 2):
        row = cycle.update(**sample(t, temp=40))
    assert row["phase"] == "cooling" and not row["heat"] and row["box"]["end_time"] == 0


@pytest.mark.parametrize("cause", ["replay", "stale", "airflow", "power_lost"])
def test_failure_never_resumes(cause):
    cycle = drying.Session()
    cycle.update(**sample(0, STUDIO))
    assert cycle.update(**sample(2))["heat"]
    if cause == "power_lost":
        row = cycle.power_lost()
    elif cause == "stale":
        row = cycle.check(5)
    elif cause == "replay":
        row = cycle.update(**sample(3, STUDIO))
    else:
        row = cycle.update(**sample(3, airflow=False))
    assert row["phase"] == "fault" and not row["heat"] and not row["box"]["dry_state"]
    assert row["fans"] == (cause != "power_lost")
    assert cycle.update(**sample(6, PANEL)) == row


def test_jsonl_two_line_request_and_clock(monkeypatch, capsys):
    data = [sample(0, STUDIO), sample(2), {"now": 5}]
    monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(d) + "\n" for d in data)))
    drying.main([])
    results = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["phase"] for r in results] == ["airflow", "warming", "fault"]
    assert all(r["dry_run"] for r in results)


@pytest.mark.parametrize(
    "data",
    [
        {"dry_state": True, "box_target_temp": 40, "end_time": 60},
        {"dry_state": 1, "box_target_temp": 51, "end_time": 60},
        {"dry_state": 1, "box_target_temp": 40, "end_time": 1441},
        {"dry_state": 0, "box_target_temp": 40, "end_time": 0},
        {"dry_state": 1, "box_target_temp": 40, "end_time": 0},
        {"private": "hidden"},
        "hidden",
    ],
)
def test_bad_dryer_projection_cannot_leak_or_publish_a_false_target(data):
    message = sample(0)["status"]
    message["plus4_handover"]["box_activity"] = {"drying": data}
    client = reporting.Session(None, serial="test", version="1", ver="1")
    result = client.snapshot(
        {"eventtime": 1, "status": message}, {"multi_color_controller": ["box"]}
    )
    projected = result["multi_color_controller"]["box"]
    assert "hidden" not in str(projected)
    assert all(
        projected["box0_" + name] is None for name in ("box_target_temp", "end_time", "dry_state")
    )


@pytest.mark.parametrize(
    "fault", ["replacement", "lane", "motion", "probe", "automatic", "selected"]
)
def test_session_rejects_unexpected_activity_and_telemetry_loss(fault):
    cycle = drying.Session()
    cycle.update(**sample(0, STUDIO))
    assert cycle.update(**sample(2))["heat"]
    row = sample(3)
    data = row["status"]
    box = data["plus4_box box1"]
    if fault == "lane":
        box["lane_changes"][1] += 2
    if fault == "motion":
        box["motion_edges"] += 1
    if fault == "probe":
        data["temperature_sensor heater_temp_a_box1"]["temperature"] = None
    if fault == "replacement":
        data["plus4_handover"]["instance"] = "another"
    if fault == "automatic":
        data["plus4_handover"]["colour"] = {"phase": "box_feed"}
    if fault == "selected":
        data["virtual_sdcard"]["file_path"] = "private"
    result = cycle.update(**row)
    assert result["phase"] == "fault" and not result["heat"] and result["box"]["dry_state"] == 0
