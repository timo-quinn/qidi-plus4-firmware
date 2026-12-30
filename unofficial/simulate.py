"""Run packaged upstream Klippy in file-output mode with synthetic devices only."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import printer
from .__main__ import prepare
from .box.config import render_config

BOX = "/dev/serial/by-id/usb-Klipper_stm32f401xc_SYNTHETIC-if00"


def exercise(payload: Path, work: Path, scenario: str) -> None:
    base = work / scenario
    box_count = {"box": 1, "operations": 1, "four_boxes": 4}.get(scenario, 0)
    devices = [BOX.replace("SYNTHETIC", f"SYNTHETIC{i}") for i in range(box_count)]
    if scenario == "diagnostics":
        prepare(base)
    elif scenario in ("box", "four_boxes"):
        prepare(base, devices=devices, environment=True, reader_probe=True)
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
        printer.render(
            base,
            stage="commission",
            probe="stock",
            x_offset=0,
            y_offset=0,
            z_offset=1.0,
            part_fan="stock" if scenario == "stock" else "pb4",
            chamber=True,
            adxl345=True,
        )
        if scenario == "operations":
            with (base / "printer.cfg").open("a") as f:
                f.write("\n[include operations.cfg]\n")
                f.write(
                    render_config(
                        devices, lights=True, environment=True, reader_probe=True, bench_drives=True
                    )
                )
    commands = ["M115", "STATUS"]
    if scenario in ("box", "four_boxes"):
        commands.append("CHECK_READER_STATE")
    commands.extend(f"PLUS4_BOX_STATUS BOX=box{i + 1}" for i in range(box_count))
    if scenario == "operations":
        commands.extend(("M107 P0", "M107 P2", "M107 P3", "M141 S0", "PRINT_END"))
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
        for name in ("diagnostics", "box", "four_boxes", "stock", "operations"):
            exercise(payload, work, name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path, help="Extracted usr/share/plus4-unofficial")
    simulate(parser.parse_args().payload)
