"""Synthetic stock settings only. Never query a real printer."""

import configparser
import json
import sys

import pytest

from unofficial.printer import render, verify
from unofficial.printer.__main__ import main
from unofficial.printer.capture import capture
from unofficial.stack import prepare

SERIAL = "/dev/serial/by-id/usb-Beacon_DEMO-if00"
MODEL = "beacon model default"


@pytest.fixture
def stock(tmp_path):
    source = tmp_path / "source"
    render(
        source,
        stage="commission",
        probe="beacon",
        beacon_serial=SERIAL,
        x_offset=12,
        y_offset=-8,
        part_fan="pb4",
        chamber=True,
        adxl345=True,
        hall_raw=[1000, 3000],
    )
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(source / "printer.cfg")
    config = {key: dict(parser[key]) for key in parser.sections()}
    for key, old in [
        ("fan", "fan_generic cooling_fan"),
        ("heater_fan chamber_heater_fan", "chamber_fan chamber_fan"),
        ("temperature_fan adaptive_board_fan", "temperature_fan cpu_fan"),
        (
            "temperature_sensor chamber_guard",
            "temperature_sensor Chamber_Thermal_Protection_Sensor",
        ),
        ("filament_switch_sensor filament", "filament_switch_sensor fila"),
    ]:
        config[old] = config.pop(key)
    for name in ("extruder", "heater_generic chamber", "heater_bed"):
        config[name].update(
            control="pid",
            pid_kp="13.24",
            pid_ki="1",
            pid_kd="0" if name == "heater_generic chamber" else "30",
        )
    config["temperature_sensor chamber_probe"] = {"sensor_pin": "U_1: PA1"}
    config["heater_bed"]["sensor_pin"] = "U_1: PA0"
    config["input_shaper"] = {"shaper_type_x": "mzv", "shaper_freq_x": "45.2"}
    config["gcode_macro PRIVATE"] = {"gcode": "secret never copied"}
    config[MODEL] = {
        "model_coef": "2.6, 2.4,\n0,0,0,0,0,0,0,0",
        "model_domain": "1e-7,2e-7",
        "model_range": "0.2,5",
        "model_temp": "30",
        "model_offset": "0",
    }
    return {"webhooks": {"state": "ready"}, "configfile": {"config": config}}


def test_private_beacon_profile_is_reproducible_and_opt_in(stock, tmp_path, monkeypatch, capsys):
    stock["configfile"]["config"]["output_pin caselight"]["value"] = "1"
    raw = tmp_path / "query.json"
    raw.write_text(json.dumps({"result": {"status": stock}}))
    out = tmp_path / "captured"
    args = ["printer", "capture", "--snapshot", str(raw)]
    monkeypatch.setattr(sys, "argv", args)
    main()
    result = json.loads(capsys.readouterr().out)
    assert (
        not result["chamber"]
        and MODEL not in result["calibration"]
        and not result["profile_written"]
    )
    args.extend(["--chamber", "--include-model", "--out", str(out)])
    main()
    public = capsys.readouterr().out
    assert (
        SERIAL not in public
        and "secret" not in public
        and MODEL in json.loads(public)["calibration"]
    )
    verify(out)
    cfg = (out / "printer.cfg").read_text()
    assert cfg.count("[beacon model default]") == 1 and "pid_kd: 0.0" in cfg
    assert "[output_pin caselight]\npin: U_1:PC7\npwm: false\nshutdown_value: 1\nvalue: 1" in cfg
    assert "[adxl345]" not in cfg and "[resonance_tester]" not in cfg
    assert json.loads(public)["adxl345"] is False
    assert "secret" not in cfg and "shaper_freq_x: 45.2" in cfg and "raw_dia2: 3000" in cfg
    prepare(tmp_path / "ops", commission_from=out, operations=True, panel_controls=True)
    data = json.loads((out / "profile.json").read_bytes())["settings"]
    data["beacon_serial"] = SERIAL.replace("DEMO", "OTHER")
    with pytest.raises(ValueError, match="this Beacon"):
        render(tmp_path / "wrong", **data)


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("mcu", "serial", "/dev/ttyS1"),
        ("stepper_x", "dir_pin", "U_1:PB3"),
        ("heater_bed", "sensor_pin", "U_1:PA1"),
        ("adxl345", "axes_map", "x,y,z"),
        ("hall_filament_width_sensor", "adc1", "PB2"),
        ("extruder", "pid_kd", "0"),
        ("heater_generic chamber", "pid_ki", "0"),
        ("extruder", "pid_kp", "NaN"),
        ("beacon", "home_method", "contact"),
        ("beacon", "serial", SERIAL + "\n[include other.cfg]"),
        (MODEL, "model_coef", "0,1"),
        (MODEL, "model_coef", "5,-3,0,0,0,0,0,0,0,0"),
        (MODEL, "model_temp", "inf"),
        (MODEL, "model_range", "2.1,4"),
        (MODEL, "model_domain", "1e-7,1e-7"),
        ("input_shaper", "shaper_type_x", "zv\n[include other.cfg]"),
    ],
)
def test_mismatch_fails_before_output(stock, tmp_path, section, key, value):
    stock["configfile"]["config"][section][key] = value
    out = tmp_path / "bad"
    with pytest.raises(ValueError):
        capture(stock, chamber=True, include_model=True, out=out)
    assert not out.exists()


def test_checked_box_devices_are_never_copied(stock, tmp_path):
    c = stock["configfile"]["config"]
    base = "mcu_box1:"
    c["mcu mcu_box1"] = {"serial": "private"}
    c["box_extras"] = {"b_button_pin": "^mcu_box1:PB1"}
    c["filament_motion_sensor box_motion_sensor"] = {"switch_pin": "^mcu_box1:PB0"}
    c["controller_fan board_fan_box1"] = {"pin": base + "PA6"}
    c["heater_generic heater_box1"] = {
        "heater_pin": base + "PA3",
        "i2c_mcu": "mcu_box1",
        "i2c_bus": "i2c3",
        "i2c_address": "56",
    }
    for i, side in enumerate("ab", 1):
        c[f"temperature_sensor heater_temp_{side}_box1"] = {
            "sensor_pin": base + f"PC{i}",
            "sensor_type": "NTC 100K MGB18-104F39050L32",
        }
        c[f"box_heater_fan heater_fan_{side}_box1"] = {"pin": base + f"PA{3 + i}"}
        c[f"box_rfid card_reader_{i}"] = {"cs_pin": base + f"PC{i + 5}"}
    for lane, ports in enumerate(
        (
            "PC14 PC13 PC15 PA0 PA1 PA2",
            "PB9 PB8 PC0 PB3 PB4 PB5",
            "PC12 PC11 PD2 PA13 PA14 PA15",
            "PC8 PB2 PC10 PA7 PC4 PC5",
        )
    ):
        c[f"box_stepper slot{lane}"] = {
            f"{key}_pin": ("!" if key == "enable" else "") + base + pin
            for key, pin in zip(
                ["step", "dir", "enable", "runout", "white", "red"], ports.split(), strict=True
            )
        }
    out = tmp_path / "printer"
    result = capture(stock, out=out)
    assert result["stock_boxes"] == 1
    assert "private" not in json.dumps(result) + (out / "profile.json").read_text()
    c["box_heater_fan heater_fan_a_box1"]["pin"] = base + "PA3"
    with pytest.raises(ValueError, match="heater_fan_a"):
        capture(stock)


def test_optional_hardware_profiles_are_exclusive(tmp_path):
    out = tmp_path / "cold"
    device = "/dev/serial/by-id/usb-Klipper_stm32f401xc_TEST-if00"
    with pytest.raises(ValueError, match="operations"):
        prepare(out, panel_controls=True)
    with pytest.raises(ValueError, match="environment"):
        prepare(out, devices=[device], air_test=True)
    prepare(out, devices=[device], air_test=True, environment=True)
    assert "[plus4_box_air box1]" in (out / "box.cfg").read_text()
    assert "PA3" not in (out / "box.cfg").read_text()


def test_effective_stock_driver_settings_survive_capture(stock, tmp_path):
    raw = stock["configfile"]
    drivers = ("tmc2209 stepper_z", "tmc2209 stepper_z1", "tmc2209 extruder")
    for name in drivers:
        raw["config"][name].pop("sense_resistor")
    raw["settings"] = {name: {"sense_resistor": 0.110} for name in drivers}
    dest = tmp_path / "measured"
    capture(stock, out=dest)
    verify(dest)
    assert (dest / "printer.cfg").read_text().count("sense_resistor: 0.110") == 3
    raw["settings"][drivers[0]]["sense_resistor"] = 0.075
    with pytest.raises(ValueError, match="sense resistor"):
        capture(stock)
    raw.pop("settings")
    with pytest.raises(ValueError, match="sense resistor"):
        capture(stock)
