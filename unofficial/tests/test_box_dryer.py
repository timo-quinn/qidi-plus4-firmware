"""Synthetic climate, switch, fan feedback and clock tests. No heating interface."""

import io
import json
import sys

import pytest

from unofficial.box.dryer import Dryer, main
from unofficial.tests.test_box_transport import snapshot


def reading(temp=23):
    return {
        **snapshot(),
        "virtual_sdcard": {"is_active": False},
        "aht10 box1": {"temperature": temp, "humidity": 45},
        "temperature_sensor heater_temp_a_box1": {"temperature": temp},
        "temperature_sensor heater_temp_b_box1": {"temperature": temp},
    }


def tick(model, t, temp=23, action="observe", airflow=True, update=None):
    return model.step(
        reading(temp) | (update or {}), sampled_at=t, now=t, action=action, airflow=airflow
    )


@pytest.fixture
def warming():
    model = Dryer(1, 40, 5)
    state = tick(model, 0, action="start", airflow=False)
    assert state["fans"] and not state["heat"]
    assert not tick(model, 1)["heat"]
    assert tick(model, 2)["heat"]
    return model


def test_hold_starts_at_target_then_thermostat_and_cooldown(warming):
    assert tick(warming, 4, 40)["phase"] == "holding"
    assert not tick(warming, 5, 39.9)["heat"]
    assert tick(warming, 6, 39)["heat"]
    assert tick(warming, 8, 38)["heat"]
    assert not warming.check(9)["heat"]
    for t in range(9, 15):
        state = tick(warming, t, 29 if t != 11 else 31)
        assert state["fans"] and not state["heat"]
    tick(warming, 16)
    assert tick(warming, 17)["phase"] == "complete"
    assert not tick(warming, 18, action="start")["fans"]


@pytest.mark.parametrize(
    "update,reason",
    [
        ({"temperature_sensor heater_temp_b_box1": {"temperature": 35}}, "thermal_limit"),
        ({"temperature_sensor heater_temp_a_box1": {"temperature": None}}, "sensor_range"),
        ({"aht10 box1": {"temperature": float("nan"), "humidity": 20}}, "sensor_range"),
        ({"aht10 box1": {"temperature": 50, "humidity": 0}}, "thermal_limit"),
        ({"print_stats": {"state": "printing"}}, "printer_busy"),
        ({"pause_resume": {"is_paused": True}}, "printer_busy"),
        ({"virtual_sdcard": {"is_active": True}}, "printer_busy"),
        ({"plus4_box box1": {"online": False}}, "box_unavailable"),
    ],
)
def test_faults_latch_and_remove_heat(warming, update, reason):
    report = tick(warming, 3, update=update)
    assert report["reason"] == reason and not report["heat"] and report["fans"]
    assert tick(warming, 4, action="start") == report


@pytest.mark.parametrize("airflow", [False, 1, None])
def test_no_heating_without_positive_airflow(warming, airflow):
    assert tick(warming, 3, airflow=airflow)["reason"] == "airflow"
    assert not warming.report()["heat"]


@pytest.mark.parametrize("t", [1, 2, 5, float("inf")])
def test_replayed_or_missing_sensor_update(warming, t):
    assert tick(warming, t)["reason"] == "stale"


def test_unresponsive_air_and_shutdown(warming):
    for t in range(3, 63):
        report = tick(warming, t)
    assert not report["heat"] and report["reason"] == "no_rise"
    assert not warming.power_lost()["fans"]


def test_start_just_below_target_enters_hold_only_after_crossing():
    model = Dryer(1, 40, 5)
    tick(model, 0, 39.9, action="start")
    assert tick(model, 2, 39.9)["heat"]
    assert tick(model, 4, 40)["phase"] == "holding"


def test_slow_rise_cannot_extend_warmup_forever(warming):
    for t in range(3, 903):
        state = tick(warming, t, 23 + t / 100)
    assert state["reason"] == "warmup_timeout" and not state["heat"]


def test_stop_and_power_loss(warming):
    status = tick(warming, 3, action="stop")
    assert status["phase"] == "cooling" and not status["heat"]
    lost = warming.power_lost()
    assert not lost["fans"] and not lost["heat"] and lost["reason"] == "power_lost"
    assert tick(warming, 4, action="start") == lost


def test_cli_never_echoes_private_snapshot(monkeypatch, capsys):
    start = {
        "status": reading() | {"private": "private"},
        "now": 0,
        "sampled_at": 0,
        "airflow": False,
        "action": "start",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(start) + '\n{"now":3}\n'))
    main(["--box", "1", "--target", "40", "--seconds", "120"])
    result = capsys.readouterr().out
    assert "private" not in result
    assert [json.loads(line)["phase"] for line in result.splitlines()] == ["airflow", "fault"]
