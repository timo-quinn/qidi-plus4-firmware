"""Render an explicit, stable Box mapping. No scanning, installation or hot-plug rewriting."""

from __future__ import annotations

from collections.abc import Sequence

from .inventory import Inventory
from .plus4_box import DEVICE, INDICATOR_PINS
from .plus4_box_motion import validate_motion_distance

# Step, direction, active-low enable on the reference Box.
DRIVES = (
    ("PC14", "PC13", "PC15"),
    ("PB9", "PB8", "PC0"),
    ("PC12", "PC11", "PD2"),
    ("PC8", "PB2", "PC10"),
)


def mapping(tools, devices: Sequence[str]) -> dict[str, str]:
    """Return only the public T number and lane for each installed, independent Box."""
    if not 1 <= len(devices) <= 4 or len(set(devices)) != len(devices):
        raise ValueError("Supply one to four distinct Box devices in physical order")
    for device in devices:
        match = DEVICE.fullmatch(device)
        if not match or match[1] != "stm32f401xc":
            raise ValueError("Tool maps require independent Box firmware")
    inventory = Inventory(tools)
    if any(int(slot[4:]) >= 4 * len(devices) for slot in inventory.by_slot):
        raise ValueError("Tool map refers to a lane outside the installed Boxes")
    return {
        name: inventory.tools[name]["slot"]
        for name in sorted(inventory.tools, key=lambda tool: int(tool[1:]))
    }


def render_config(
    devices: Sequence[str],
    *,
    environment=False,
    lights=False,
    indicators=False,
    bench_drives=False,
    air_test=False,
    reader_probe=False,
    stationary_tags=False,
    retained_rfid=False,
    runout_guard=False,
    motion_distance=None,
    observe_motion=False,
    tools=None,
) -> str:
    """Render Klipper sections in operator-supplied Box order, one to four devices."""
    if not 1 <= len(devices) <= 4 or len(set(devices)) != len(devices):
        raise ValueError("Supply one to four distinct Box devices in physical order")
    if reader_probe and retained_rfid:
        raise ValueError("Choose either the SPI reader probe or the retained protocol")
    if type(stationary_tags) is not bool or (
        stationary_tags
        and (
            not reader_probe or retained_rfid or bench_drives or runout_guard or air_test or lights
        )
    ):
        raise ValueError("--stationary-tags requires isolated --reader-probe diagnostics")
    if air_test and (not environment or bench_drives or runout_guard or retained_rfid):
        raise ValueError("Cold fan tests require --environment and isolated diagnostics")
    if indicators and (lights or not runout_guard):
        raise ValueError("--indicators requires --runout-guard and excludes --lights")
    distance = validate_motion_distance(motion_distance)
    if type(observe_motion) is not bool or (
        observe_motion and (distance is not None or not runout_guard)
    ):
        raise ValueError("--observe-motion requires --runout-guard and excludes --motion-distance")
    if distance is not None and not runout_guard:
        raise ValueError("--motion-distance requires --runout-guard")
    sections = []
    for number, device in enumerate(devices, 1):
        match = DEVICE.fullmatch(device)
        if not match:
            raise ValueError("Expected a Plus4 Box /dev/serial/by-id device")
        if air_test and match[1] != "stm32f401xc":
            raise ValueError("Fan tests require independent Box firmware")
        if runout_guard and match[1] != "stm32f401xc":
            raise ValueError("Runout guard requires independent Box firmware")
        box = f"box{number}"
        mcu = f"mcu_{box}"
        sections.append(f"[mcu {mcu}]\nserial: {device}\nrestart_method: command")
        sections.append(f"[plus4_box {box}]")
        if air_test:
            sections.append(f"[plus4_box_air {box}]")
        if environment:
            sections.append(
                f"[temperature_sensor {box}]\nsensor_type: AHT2X\n"
                f"i2c_mcu: {mcu}\ni2c_bus: i2c3\ni2c_address: 56"
            )
            for name, pin in (("a", "PC1"), ("b", "PC2")):
                sections.append(
                    f"[temperature_sensor heater_temp_{name}_{box}]\n"
                    f"sensor_type: NTC 100K MGB18-104F39050L32\nsensor_pin: {mcu}:{pin}"
                )
        for lane, (step, direction, enable) in enumerate(DRIVES):
            idx = (number - 1) * 4 + lane
            if lights:
                white, red = INDICATOR_PINS[lane]
                for color, pin in (("white", white), ("red", red)):
                    sections.append(
                        f"[output_pin plus4_lane{idx}_{color}]\npin: {mcu}:{pin}\n"
                        "value: 0\nshutdown_value: 0"
                    )
            if bench_drives:
                sections.append(
                    f"[plus4_box_drive plus4_lane{idx}]\nstep_pin: {mcu}:{step}\n"
                    f"dir_pin: {mcu}:{direction}\nenable_pin: !{mcu}:{enable}\n"
                    "microsteps: 16\nrotation_distance: 13.6\nstep_pulse_duration: 0.000000100\n"
                    "position_min: -1\nposition_max: 1\nvelocity: 1\naccel: 5"
                )
        if reader_probe or retained_rfid:
            if stationary_tags and match[1] != "stm32f401xc":
                raise ValueError("Stationary tags require independent Box firmware")
            if retained_rfid and match[1] != "QIDI_BOX_V1_1.1.1":
                raise ValueError("FM17550 reader commands require a compatible retained Box MCU")
            for offset, pin in enumerate(("PC6", "PC7")):
                reader = 2 * number - 1 + offset
                sections.append(
                    f"[plus4_box_rfid reader{reader}]\ncs_pin: {mcu}:{pin}\nspi_bus: spi2"
                    + ("\nretained_protocol: True" if retained_rfid else "")
                    + ("\nstationary_tags: True" if stationary_tags else "")
                )
    if runout_guard:
        setting = "" if distance is None else f"\nmotion_distance: {distance}"
        if observe_motion:
            setting = "\nobserve_motion: True"
        sections.append("[plus4_box_guard]" + setting)
    if tools is not None:
        if not runout_guard:
            raise ValueError("Supervised tool changes require --runout-guard")
        entries = mapping(tools, devices)
        sections.append(
            "[plus4_tools]\n" + "\n".join(f"{k.lower()}: {v}" for k, v in entries.items())
        )
    if indicators:
        sections.append("[plus4_box_indicators]")
    return "\n\n".join(sections) + "\n"
