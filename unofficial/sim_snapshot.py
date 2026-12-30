"""Temporary Klippy test extra. Never installed into the packaged host."""

import json
from pathlib import Path


def load_config(config):
    printer = config.get_printer()
    start = printer.get_start_args()
    if not start.get("debuginput") or not start.get("debugoutput"):
        raise config.error("Synthetic snapshots require file input and file output")
    gcode = printer.lookup_object("gcode")

    def capture(gcmd):
        now = printer.get_reactor().monotonic()
        # Supply one simulated spool in the last Box. Exercise the actual
        # input callback instead of manufacturing its Moonraker response.
        for name, box in printer.lookup_objects("plus4_box"):
            box.on_sample(now, 0x37 if name == "plus4_box box4" else 0x3F)
        for name, drive in printer.lookup_objects("plus4_box_drive"):
            for command in ("STEPPER_BUZZ", "SET_STEPPER_ENABLE", "FORCE_MOVE"):
                if name in gcode.mux_commands.get(command, (None, {}))[1]:
                    raise gcmd.error("Unexpected generic lane handler")
            lane = name.split()[1]
            if gcode.mux_commands["MANUAL_STEPPER"][1][lane] != drive.cmd_MANUAL_STEPPER:
                raise gcmd.error("Missing guarded lane handler")
        status = {}
        for name in json.loads(Path("objects.json").read_bytes()):
            obj = printer.lookup_object(name, None)
            if hasattr(obj, "get_status"):
                status[name] = obj.get_status(now)
        Path("snapshot.json").write_text(json.dumps(status, allow_nan=False))

    gcode.register_command("CHECK_STACK", capture)
    return capture
