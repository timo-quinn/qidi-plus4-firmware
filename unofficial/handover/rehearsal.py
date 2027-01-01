"""Exercise the commissioned stack in an isolated native Klippy file-output process."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import candidate, printctl, printing
from .printctl import request as api

BOX = "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SIMULATED-if00"
SHA = "a" * 64


def load_config(config):
    """Guest-only replacement for hardware inputs and live transport checks."""
    printer = config.get_printer()
    if not printer.get_start_args().get("debugoutput"):
        raise config.error("Simulation requires file output")
    printing.register(printer, config.get("profile"))

    def ready():
        # File transports report an estimated MCU time of zero forever.
        # Give all three simulated boards the same advancing clock.
        epoch = printer.get_reactor().monotonic()
        for _, board in printer.lookup_objects("mcu"):
            board.estimated_print_time = lambda eventtime: eventtime - epoch
        tool = printer.lookup_object("toolhead")
        tool.set_position([10, 10, 1, 0], homing_axes="xyz")

        def status(name, **extra):
            obj = printer.lookup_object(name)
            original = obj.get_status
            obj.get_status = lambda t: dict(original(t), **extra)

        status("z_tilt", applied=True)
        status("bed_mesh", mesh_matrix=[[0.0, 0.0], [0.0, 0.0]])
        status("filament_switch_sensor filament", enabled=True, filament_detected=True)
        for name in ("heater_bed", "extruder"):
            status(name, temperature=22.0)

    printer.register_event_handler("klippy:ready", ready)
    return ready


def exercise(work, process):
    def wait(predicate):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Klippy exited")
            if predicate():
                return
            time.sleep(0.1)
        raise RuntimeError("Klippy transition timed out")

    def status():
        return printctl.operate(work, "status")

    wait(lambda: (work / "klippy.sock").exists() and api(work, "info")["state"] == "ready")
    wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
    assert api(work, "plus4/ownership", action="inspect") == {
        "profile": SHA,
        "idle": True,
        "sealed": False,
    }
    for end in ("resume", "cancel"):
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        printctl.operate(work, "start", work / "test.gcode")
        wait(lambda: status()["print_stats"]["state"] == "paused")
        paused = status()
        assert paused["plus4_job"]["ok"] and paused["pause_resume"]["is_paused"]
        assert paused["extruder"]["target"] == 205 and paused["heater_bed"]["target"] == 50
        assert api(work, "plus4/ownership", action="seal")["sealed"] is False
        printctl.operate(work, "resume-filament" if end == "resume" else "cancel")
        expected = "complete" if end == "resume" else "cancelled"
        wait(lambda expected=expected: status()["print_stats"]["state"] == expected)
        state = status()
        assert not state["virtual_sdcard"]["is_active"] and not state["pause_resume"]["is_paused"]
        assert state["extruder"]["target"] == state["heater_bed"]["target"] == 0
        if end == "resume":
            assert state["toolhead"]["position"][0] == 24
        print("SD preflight, start, extrusion, manual pause and", expected, flush=True)

    wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
    assert api(work, "plus4/ownership", action="seal") == {
        "profile": SHA,
        "idle": True,
        "sealed": True,
    }
    print("Verified final idle seal", flush=True)


def simulate(payload, work):
    profile = {
        "stage": "commission",
        "probe": "stock",
        "part_fan": "stock",
        "x_offset": 0,
        "y_offset": 0,
        "z_offset": 1,
        "calibration": {
            "extruder": {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20},
            "heater_bed": {"pid_kp": 30, "pid_ki": 2, "pid_kd": 40},
        },
    }
    config = candidate.print_config(work, profile, BOX, SHA)
    job = work / "test.gcode"
    job.write_text(
        "PRINT_START BED=50 HOTEND=205\nG90\nM83\nG1 X20 Y20 E0.1 F600\nM600\nG1 X24 E0.2 F600\nPRINT_END\n"
    )
    host = work / "klippy"
    shutil.copytree(
        payload / "host/klipper/klippy", host, ignore=shutil.ignore_patterns("*.so", "*.pyc")
    )
    (host / "extras/plus4_handover.py").write_text(
        "from unofficial.handover.rehearsal import load_config\n"
    )
    args = [
        sys.executable,
        "-B",
        str(host / "klippy.py"),
        "-a",
        str(work / "klippy.sock"),
        "-I",
        str(work / "tty"),
        "-o",
        "packets",
    ]
    for prefix, board in (("", "toolhead"), ("U_1=", "mainboard"), ("mcu_box1=", "box")):
        args += ["-d", prefix + str(payload / "replay" / f"plus4-{board}-klipper.dict")]
    with subprocess.Popen(
        [*args, str(config)],
        cwd=work,
        env=dict(os.environ, HOME=str(work), PYTHONPATH=str(Path(__file__).resolve().parents[2])),
    ) as proc:
        try:
            exercise(work, proc)
        finally:
            proc.terminate()
    for suffix in ("", "-U_1", "-mcu_box1"):
        assert (work / ("packets" + suffix)).stat().st_size > 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        simulate(Path(sys.argv[1]).resolve(), Path(tmp))
