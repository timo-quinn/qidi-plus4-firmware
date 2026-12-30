"""Run packaged upstream Klippy in file-output mode with synthetic devices only."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import printer
from .__main__ import OBJECTS, summary
from .box.config import render_config
from .box.transport import Transport
from .screen.session import replay
from .stack import prepare, verify

BOX = "/dev/serial/by-id/usb-Klipper_stm32f401xc_SYNTHETIC-if00"


def check_snapshot(base, layout, scenario):
    errors = json.loads((base / "errors.json").read_bytes())
    if errors:
        raise RuntimeError(f"{scenario} Klipper command failed: {errors[0]}")
    status = json.loads((base / "snapshot.json").read_bytes())
    report = summary(status, layout=layout)
    if layout:
        for key in ("missing", "unexpected", "controller_mismatch"):
            if report["stack"][key]:
                raise RuntimeError(f"{scenario} {key}: {report['stack'][key]}")

    # Exercise the packaged screen session using the actual host status
    # and simulated ready, sleep and wake notifications.
    def cycle(t, event, page):
        return {
            "events_hex": event + " ff ff ff" if event else "",
            "reply_hex": f"66 {page:02x} ff ff ff",
            "now": t,
            "result": {"eventtime": t, "status": status},
        }

    calibrated = scenario == "calibrated"
    records = [
        cycle(1, "88", 3),
        {"events_hex": "86 ff ff ff"},
        cycle(3, "87", 35 if calibrated else 3),
    ]
    counts = [item["properties"] for item in replay(records, "2.1.3", host_ui="2.1.3")]
    if counts != [3, 0, 9 if calibrated else 3]:
        raise RuntimeError(f"Unexpected panel updates for {scenario}: {counts}")
    if calibrated:
        climate = [
            cycle(4, "", 99),
            cycle(5, "", 100),
            cycle(6, "", 135),
            cycle(7, "65 87 03 01", 135),
        ]
        pages = list(replay(climate, "2.1.3", host_ui="2.1.3"))
        if [p["properties"] for p in pages] != [2, 2, 0, 2] or pages[-1]["box"] != 4:
            raise RuntimeError("Expected a confirmed Box 4 climate preview")
        if report["box"]["guard"]["state"] != "disarmed":
            raise RuntimeError("Runout monitor armed without a manual request")
        plan = Transport(
            max_age=2,
            stall_timeout=3,
            operation_timeout=6,
            tools={"T1": {"slot": "slot15", "material": "PLA"}},
        )
        result = plan.step(status, sampled_at=1, now=1, action="select", tool="T1")
        if result["selected_slot"] != "slot15" or result["loaded_slot"] is not None:
            raise RuntimeError(f"Failed selection in fourth Box: {result['reason']}")
        print("Passed panel reconnect, climate and T1 selection on Box 4 lane D", flush=True)
    if calibrated or scenario == "runout":
        final = json.loads((base / "final.json").read_bytes())
        sd = final["virtual_sdcard"]
        if (
            final["gcode_macro M600"]["pending"] is not calibrated
            or not final["pause_resume"]["is_paused"]
            or final["print_stats"]["state"] != "paused"
            or sd["is_active"]
            or sd["file_position"] != len(b"M600\n" if calibrated else b"SIM_RUNOUT\n")
        ):
            raise RuntimeError(f"{scenario} did not pause the simulated print: {sd}")
        guard = final["plus4_box_guard"]
        runout = scenario == "runout"
        if guard["latched"] is not runout or guard["pause_requested"] is not runout:
            raise RuntimeError(f"Unexpected Box guard status after {scenario}: {guard}")
        cause = "M600" if calibrated else "Box runout"
        print(f"Passed native {cause} pause before the next virtual SD command", flush=True)
    if scenario == "operations":
        before = json.loads((base / "fans.json").read_bytes())
        for fan in (
            "fan",
            "fan_generic auxiliary_cooling_fan",
            "fan_generic chamber_circulation_fan",
        ):
            if before[fan]["speed"] != 1 or status[fan]["speed"] != 0:
                raise RuntimeError(
                    f"Expected {fan} speed 1 then 0, got {before[fan]} then {status[fan]}"
                )
        print("Passed PRINT_END fan shutdown through PLUS_FOUR_STOP", flush=True)


def exercise(payload: Path, work: Path, scenario: str) -> None:
    base = work / scenario
    box_count = {"box": 1, "operations": 1, "four_boxes": 4, "calibrated": 4, "runout": 1}.get(
        scenario, 0
    )
    devices = [BOX.replace("SYNTHETIC", f"SYNTHETIC{i}") for i in range(box_count)]
    profile = None
    if scenario in ("calibrated", "runout"):
        profile = work / f"{scenario}-measurements"
        # Parser fixtures only. No heating commands are sent.
        printer.render(
            profile,
            stage="commission",
            part_fan="pb4",
            chamber=True,
            adxl345=True,
            x_offset=0,
            y_offset=0,
            z_offset=1,
            hall_raw=[1000, 2000],
            calibration={
                "extruder": {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20},
                "heater_bed": {"pid_kp": 30, "pid_ki": 2, "pid_kd": 40},
                "heater_generic chamber": {"pid_kp": 50, "pid_ki": 3, "pid_kd": 60},
                "input_shaper": {
                    "shaper_type_x": "mzv",
                    "shaper_freq_x": 42.5,
                    "shaper_type_y": "ei",
                    "shaper_freq_y": 48.5,
                },
            },
        )
    layout = None
    if scenario == "diagnostics":
        prepare(base)
        layout = verify(base)
    elif scenario in ("box", "four_boxes", "calibrated", "runout"):
        prepare(
            base,
            devices=devices,
            environment=True,
            reader_probe=True,
            commission_from=profile,
            operations=profile is not None,
            runout_guard=profile is not None,
        )
        layout = verify(base)
        # Exercise the same host-state prerequisites as the reader without issuing SPI requests.
        with (base / "printer.cfg").open("a") as f:
            f.write("""
[gcode_macro CHECK_READER_STATE]
gcode:
    {% if printer.print_stats.state != 'standby' or printer.idle_timeout.state not in ['Ready', 'Idle'] %}
        { action_raise_error('Reader idle prerequisites missing') }
    {% endif %}
""")
    else:
        target = work / "stock-profile" if scenario == "stock" else base
        printer.render(
            target,
            stage="commission",
            probe="stock",
            x_offset=0,
            y_offset=0,
            z_offset=1.0,
            part_fan="stock" if scenario == "stock" else "pb4",
            chamber=True,
            adxl345=True,
        )
        if scenario == "stock":
            prepare(base, commission_from=target)
            layout = verify(base)
        else:
            with (base / "printer.cfg").open("a") as f:
                f.write("\n[include operations.cfg]\n")
                f.write(
                    render_config(
                        devices, lights=True, environment=True, reader_probe=True, bench_drives=True
                    )
                )
    commands = ["M115", "STATUS"]
    if scenario in ("box", "four_boxes", "calibrated", "runout"):
        commands.append("CHECK_READER_STATE")
    commands.extend(f"PLUS_FOUR_BOX_STATUS BOX=box{i + 1}" for i in range(box_count))
    if scenario == "operations":
        commands.extend(
            (
                "M106 P0 S255",
                "M106 P2 S255",
                "M106 P3 S255",
                "G4 P2000",
                "M400",
                "CHECK_FANS",
                "M141 S0",
                "PRINT_END",
                "G4 P2000",
                "M400",
            )
        )
    if scenario == "calibrated":
        commands.extend(("PLUS_FOUR_BOX_GUARD_STATUS", "PLUS_FOUR_BOX_GUARD_CHECK"))
    with (base / "printer.cfg").open("a") as f:
        f.write("\n[plus4_snapshot]\n")
    (base / "objects.json").write_text(json.dumps(OBJECTS))
    commands.append("CHECK_STACK")
    if scenario == "calibrated":
        (work / "printer_data/gcodes/change.gcode").write_bytes(b"M600\nPRINT_END\n")
        commands.append("SDCARD_PRINT_FILE FILENAME=change.gcode")
    if scenario == "runout":
        (work / "printer_data/gcodes/runout.gcode").write_bytes(b"SIM_RUNOUT\nPRINT_END\n")
        commands.extend(
            (
                "SIM_LOADED",
                "PLUS_FOUR_BOX_ARM SLOT=slot0 CONFIRM=LOADED",
                "SDCARD_PRINT_FILE FILENAME=runout.gcode",
            )
        )
    (base / "input.gcode").write_text("\n".join(commands) + "\n")
    dictionaries = payload / "firmware"
    args = [
        sys.executable,
        "-B",
        str(work / "klippy/klippy.py"),
        "-i",
        "input.gcode",
        "-o",
        "output",
        "-d",
        str(dictionaries / "plus4-toolhead-klipper.dict"),
        "-d",
        f"U_1={dictionaries}/plus4-mainboard-klipper.dict",
    ]
    outputs = ["output", "output-U_1"]
    for i in range(1, box_count + 1):
        args += ["-d", f"mcu_box{i}={dictionaries}/plus4-box-klipper.dict"]
        outputs.append(f"output-mcu_box{i}")
    # Use debug input and debug output together. The MCU transport is always a file.
    run = subprocess.run(
        [*args, "printer.cfg"],
        check=False,
        cwd=base,
        env=dict(os.environ, HOME=str(work)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=45,
    )
    if run.returncode or not all(
        (base / name).is_file() and (base / name).stat().st_size for name in outputs
    ):
        raise RuntimeError(f"Klippy file-output check failed for {scenario}:\n{run.stdout[-2000:]}")
    check_snapshot(base, layout, scenario)
    print(f"Passed {scenario} ({len(outputs)} simulated controllers)", flush=True)


def simulate(payload: Path) -> None:
    payload = payload.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "printer_data/gcodes").mkdir(parents=True)
        # Recompile Klipper's helper for the build machine in a throwaway host tree.
        shutil.copytree(
            payload / "host/klipper/klippy",
            work / "klippy",
            ignore=shutil.ignore_patterns("*.so", "*.pyc", "__pycache__"),
        )
        subprocess.run(
            [sys.executable, "-B", "-c", "import extras.beacon"],
            cwd=work / "klippy",
            check=True,
            timeout=30,
        )
        print("Imported the Beacon host extension", flush=True)
        shutil.copyfile(
            Path(__file__).with_name("sim_snapshot.py"), work / "klippy/extras/plus4_snapshot.py"
        )
        for name in (
            "diagnostics",
            "box",
            "four_boxes",
            "stock",
            "operations",
            "calibrated",
            "runout",
        ):
            exercise(payload, work, name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path, help="Extracted usr/share/plus4-unofficial")
    simulate(parser.parse_args().payload)
