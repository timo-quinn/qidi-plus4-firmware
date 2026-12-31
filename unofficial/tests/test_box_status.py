"""Synthetic Moonraker replies and isolated Klipper configuration rendering."""

import configparser
import json
import sys

import pytest

from unofficial.box import OBJECTS, status_report
from unofficial.box.__main__ import main as cli
from unofficial.box.config import mapping, render_config, validate_motion_distance
from unofficial.box.inventory import read_tools

USB = "/dev/serial/by-id/usb-Klipper_stm32f401xc_"
RETAINED = "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_FAKE-if00"


def test_tool_config_exports_only_validated_installed_lanes(monkeypatch, tmp_path, capsys):
    devices = [USB + i + "-if00" for i in "ABCD"]
    tools = {
        "T15": {"slot": "slot0", "material": "PETG-CF"},
        "T2": {"slot": "slot15", "material": "PLA", "color": "#006644"},
    }
    path = tmp_path / "map.json"
    path.write_text(json.dumps(tools))
    assert mapping(read_tools(path), devices) == {"T2": "slot15", "T15": "slot0"}
    with pytest.raises(ValueError):
        render_config(devices, tools=tools)
    for invalid in ([], devices[:3], devices * 2, [RETAINED], [devices[0]] * 4):
        with pytest.raises(ValueError):
            mapping(tools, invalid)
    args = ["box", "--runout-guard", "--tools", str(path)]
    for device in devices:
        args.extend(["--device", device])
    monkeypatch.setattr(sys, "argv", args)
    cli()
    text = capsys.readouterr().out
    assert text.endswith("[plus4_tools]\nt2: slot15\nt15: slot0\n\n[plus4_job]\n")
    assert "PETG-CF" not in text and "#006644" not in text
    path.write_text('{"T0":{"slot":"slot0","material":"PLA","slot":"slot1"}}')
    with pytest.raises(ValueError, match="Duplicate"):
        read_tools(path)


@pytest.mark.parametrize("value", [False, True, -1, 0, 10**400, float("inf"), float("nan"), "5"])
def test_motion_limit_requires_positive_finite_numeric_calibration(value):
    with pytest.raises(ValueError, match="positive"):
        validate_motion_distance(value)
    with pytest.raises(ValueError, match="positive"):
        render_config([USB + "A-if00"], runout_guard=True, motion_distance=value)


def test_motion_limit_is_opt_in_and_requires_guard(monkeypatch, capsys):
    device = USB + "A-if00"
    assert validate_motion_distance(None) is None
    assert validate_motion_distance(5) == 5.0
    assert "motion_distance" not in render_config([device], runout_guard=True)
    with pytest.raises(ValueError, match="--runout-guard"):
        render_config([device], motion_distance=4.75)
    with pytest.raises(ValueError, match="independent"):
        render_config([RETAINED], motion_distance=4.75, runout_guard=True)
    args = ["box", "--device", device, "--runout-guard", "--motion-distance", "4.75"]
    monkeypatch.setattr(sys, "argv", args)
    cli()
    text = capsys.readouterr().out
    assert text.endswith("[plus4_box_guard]\nmotion_distance: 4.75\n")
    args[-1] = "nan"
    with pytest.raises(SystemExit, match="2"):
        cli()


def test_motion_telemetry_adapter_strips_invalid_values():
    guard = {
        "state": "runout",
        "lost_slot": "slot16",
        "reason": "motion_stall",
        "motion_distance": float("inf"),
        "motion_advance": "secret",
        "motion_active": "invalid",
    }
    result = status_report({"plus4_box_guard": guard})["guard"]
    assert result["reason"] == "motion_stall"
    for key in ("lost_slot", "motion_distance", "motion_advance", "motion_active"):
        assert result[key] is None


def test_indicators_cli_requires_exclusive_independent_guard(monkeypatch, capsys):
    device = USB + "A-if00"
    assert "indicators" not in render_config([device], runout_guard=True)
    for args in ({}, {"runout_guard": True, "lights": True}):
        with pytest.raises(ValueError, match="--indicators"):
            render_config([device], indicators=True, **args)
    with pytest.raises(ValueError, match="independent"):
        render_config([RETAINED], indicators=True, runout_guard=True)
    monkeypatch.setattr(sys, "argv", ["box", "--device", device, "--indicators", "--runout-guard"])
    cli()
    text = capsys.readouterr().out
    assert text.endswith("[plus4_box_guard]\n\n[plus4_box_indicators]\n")
    assert "output_pin" not in text and "plus4_job" not in text


def test_indicator_status_rejects_conflicting_colors_and_unknown_slots():
    name = "plus4_box_indicators"
    assert name in OBJECTS
    valid = {"state": "change", "white_slot": "slot1", "red_slot": "slot10"}
    assert status_report({name: {**valid, "private": "secret"}})["indicators"] == valid
    for update in (
        {"state": "armed"},
        {"state": "secret"},
        {"red_slot": "slot16"},
        {"red_slot": "slot1"},
        {"white_slot": None},
    ):
        assert status_report({name: {**valid, **update}})["indicators"] is None


def test_stock_preserves_operation_and_loaded_slot_and_only_counts_online_boxes():
    status = {
        "box_extras": {
            "loaded_slot": "slot1",
            "b_endstop_state": 0,
            "boxes": [
                {
                    "is_online": 1,
                    "aht20_humidity": 33,
                    "slots": [{"info_from_rfid": 1, "type": 3, "color_rgb": 0xF05617}],
                },
                {"is_online": 0},
                {"is_online": 0},
                {"is_online": 0},
            ],
        },
        "multi_color_controller": {
            "box_count": 1,
            "box": {"box0_is_online": 1, "box0_aht20_temp": 31.2},
            "operation": {"active_slot": "slot16", "box_button_state": 0},
            "extruder_limit_state": True,
        },
        **{f"box_stepper slot{i}": {"runout_button": int(i >= 2)} for i in range(4)},
    }
    report = status_report(status)
    assert report["backend"] == "stock"
    assert report["issues"] == []
    assert report["box_count"] == 1
    assert report["adapter"] == {
        "active_slot": "slot16",
        "loaded_slot": "slot1",
        "busy": False,
        "extruder_present": True,
    }
    assert report["boxes"][0]["humidity"] == 33
    assert report["boxes"][0]["temperature"] == 31.2
    assert report["boxes"][0]["path_occupied"] is True
    assert [lane["present"] for lane in report["slots"]] == [True, True, False, False]
    assert [lane["loaded"] for lane in report["slots"]] == [False, True, False, False]
    assert report["slots"][0]["material"] == 3
    assert report["slots"][0]["color_rgb"] == 0xF05617
    assert report["slots"][0]["rfid"] is True


def test_no_false_connection_or_personal_fields_on_partial_or_conflicting_data():
    assert status_report({})["backend"] == "none"
    sample = {
        "multi_color_controller": {
            "box_count": 0,
            "box": {},
            "operation": {"active_slot": "slot16", "box_button_state": 0},
            "extruder_limit_state": False,
        }
    }
    assert "Waiting" in status_report(sample)["issues"][0]
    assert all(value is None for value in status_report(sample)["adapter"].values())
    sample["multi_color_controller"].update(
        {
            "box_count": 1,
            "box": {"box3_is_online": 1, "box3_aht20_temp": float("nan")},
            "box_warning_info": ["private diagnostic text"],
        }
    )
    report = status_report(sample)
    assert report["box_count"] == 1
    assert report["slots"][-1]["label"] == "4D"
    assert all(lane["present"] is None and lane["loaded"] is None for lane in report["slots"])
    assert "private" not in json.dumps(report, allow_nan=False)
    sample["box_extras"] = {"boxes": [{}, {}, {}, {"is_online": 0}]}
    report = status_report(sample)
    assert report["box_count"] == 0
    assert any("disagree" in issue for issue in report["issues"])


def test_native_reader_and_environment_do_not_issue_a_loaded_slot_guess():
    sample = {
        "plus4_box box1": {"online": False},
        "plus4_box box2": {
            "online": True,
            "present": [True, False, True, False],
            "motion_edges": 12,
            "path_occupied": True,
        },
        "aht10 box2": {"humidity": 42, "temperature": 27.0},
        "temperature_sensor heater_temp_a_box2": {"temperature": 30},
        "plus4_box_rfid reader4": {"state": "verified", "material": 13, "color": 21},
    }
    assert set(sample) <= set(OBJECTS)
    report = status_report(sample)
    assert report["backend"] == "independent"
    assert report["box_count"] == 1
    assert report["issues"] == ["box1 offline"]
    assert [lane["slot"] for lane in report["slots"]] == ["slot4", "slot5", "slot6", "slot7"]
    assert all(lane["loaded"] is None and lane["material"] is None for lane in report["slots"])
    box = report["boxes"][0]
    assert box["readers"][1]["material"] == 13
    assert box["motion_edges"] == 12
    assert box["heater_probes"] == [30, None]
    assert box["humidity"] == 42
    sample["box_extras"] = {"loaded_slot": "slot7", "boxes": [{"is_online": 1}]}
    report = status_report(sample)
    assert report["adapter"]["loaded_slot"] is None
    assert "Multiple Box backends detected" in report["issues"]


def test_default_profile_is_sensor_only_keeps_device_order_and_never_scans():
    devices = [USB + f"{i}-if00" for i in "DCBA"]
    config = configparser.ConfigParser()
    config.read_string(render_config(devices))
    assert len(config.sections()) == 8
    for i, device in enumerate(devices, 1):
        assert config[f"mcu mcu_box{i}"]["serial"] == device
        assert dict(config[f"plus4_box box{i}"]) == {}


@pytest.mark.parametrize(
    "devices",
    [
        [],
        [USB + "X-if00"] * 2,
        [USB + f"{i}-if00" for i in range(5)],
        ["/dev/ttyACM0"],
        [USB + "x-if00\n[include secret.cfg]"],
        [USB + "*-if00"],
    ],
)
def test_config_rejects_unstable_duplicate_invalid_paths(devices):
    with pytest.raises(ValueError):
        render_config(devices)


def test_opt_in_peripherals_have_distinct_pins_and_no_heater_or_auto_insert():
    output = render_config(
        [RETAINED], environment=True, lights=True, bench_drives=True, retained_rfid=True
    )
    config = configparser.ConfigParser()
    config.read_string(output)
    assert config["temperature_sensor box1"]["sensor_type"] == "AHT2X"
    assert config["temperature_sensor heater_temp_b_box1"]["sensor_pin"] == "mcu_box1:PC2"
    assert config["plus4_box_drive plus4_lane3"]["enable_pin"] == "!mcu_box1:PC10"
    assert config["plus4_box_rfid reader1"]["spi_bus"] == "spi2"
    assert config["plus4_box_rfid reader2"]["cs_pin"] == "mcu_box1:PC7"
    pins = [
        value.lstrip("!")
        for section in config.values()
        for key, value in section.items()
        if key.endswith("_pin") or key == "pin"
    ]
    assert len(pins) == len(set(pins))
    assert all(f"mcu_box1:{pin}" not in pins for pin in ("PA3", "PA9", "PA10", "PB0", "PB1"))
    assert all(
        config[section]["shutdown_value"] == "0"
        for section in config
        if section.startswith("output_pin")
    )
    assert not any(verb in output for verb in ("RELOAD_ALL", "use_irq", "[heater_generic"))
    with pytest.raises(ValueError, match="retained"):
        render_config([USB + "X-if00"], retained_rfid=True)


def test_spi_probe_uses_upstream_klipper_without_retained_mcu_commands():
    output = render_config([USB + "X-if00", USB + "Y-if00"], reader_probe=True)
    config = configparser.ConfigParser()
    config.read_string(output)
    assert config["plus4_box_rfid reader3"]["cs_pin"] == "mcu_box2:PC6"
    assert config["plus4_box_rfid reader4"]["cs_pin"] == "mcu_box2:PC7"
    assert output.count("spi_bus: spi2") == 4
    assert "retained_protocol" not in output
    with pytest.raises(ValueError, match="either"):
        render_config([RETAINED], reader_probe=True, retained_rfid=True)
