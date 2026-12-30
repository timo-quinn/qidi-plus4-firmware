"""Optional empty-drive commissioning on a separated Plus4 Box bench."""

from __future__ import annotations

import re

from .plus4_box import require_idle


def bench_move(drive, gcmd):
    """Allow a single one-millimetre move within a two-millimetre absolute window."""
    if set(gcmd.get_command_parameters()) != {"STEPPER", "MOVE", "CONFIRM"}:
        raise gcmd.error("Expected only STEPPER, MOVE and CONFIRM")
    if gcmd.get("CONFIRM") != "EMPTY_BOX":
        raise gcmd.error("Empty and isolate the bench Box first")
    target = gcmd.get_int("MOVE", minval=-1, maxval=1)
    if abs(target - drive.commanded_pos) != 1:
        raise gcmd.error("Only a one-millimetre change is permitted")
    state = require_idle(drive.printer, drive.box, gcmd)
    if any(item is not False for item in state["present"]):
        raise gcmd.error("All four lanes must be empty")
    try:
        drive.do_enable(True)
        drive.do_move(target, speed=1.0, accel=5.0, sync=True)
        drive.printer.lookup_object("toolhead").wait_moves()
    finally:
        drive.do_enable(False)


def load_config_prefix(config):
    from . import manual_stepper

    name = config.get_name().split()[-1]
    if not re.fullmatch("plus4_lane(?:[0-9]|1[0-5])", name):
        raise config.error("Expected plus4_lane0 through plus4_lane15")

    class BenchDrive(manual_stepper.ManualStepper):
        # ManualStepper binds this method to our mux entry during construction.
        # Never pass through the general MOVE, ENABLE, SET_POSITION or AXIS path.
        cmd_MANUAL_STEPPER = bench_move
        cmd_MANUAL_STEPPER_help = "Test a disconnected, empty Box drive"
        box = f"box{int(name.removeprefix('plus4_lane')) // 4 + 1}"

    return BenchDrive(config)
