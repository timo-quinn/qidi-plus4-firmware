"""Temporary Klippy test extra. Never installed into the packaged host."""

import json
from pathlib import Path


def load_config(config):
    printer = config.get_printer()
    start = printer.get_start_args()
    if not start.get("debuginput") or not start.get("debugoutput"):
        raise config.error("Synthetic snapshots require file input and file output")
    gcode = printer.lookup_object("gcode")
    errors = []

    def check_response(message):
        # A skipped command can be an informational response and a zero exit.
        if message.startswith(("// Unknown command:", "!! ")):
            errors.append(message)
        if message.startswith("!! Plus4 job refused:"):
            # Klipper exits on any command error in file mode. Record the
            # refusal immediately, before teardown resets SD and job state.
            now = printer.get_reactor().monotonic()
            status = {
                name: printer.lookup_object(name).get_status(now)
                for name in ("plus4_job", "print_stats", "virtual_sdcard")
            }
            Path("refused.json").write_text(json.dumps(status, allow_nan=False))

    gcode.register_output_handler(check_response)

    def snapshot(filename):
        # In Klipper file-output mode M400 returns without waiting for the
        # reactor's PWM queue. Give pending output callbacks a chance to run.
        reactor = printer.get_reactor()
        wait = 0.35 if printer.lookup_object("plus4_box_indicators", None) else 0.05
        now = reactor.pause(reactor.monotonic() + wait)
        status = {}
        for name in json.loads(Path("objects.json").read_bytes()):
            obj = printer.lookup_object(name, None)
            if hasattr(obj, "get_status"):
                status[name] = obj.get_status(now)
        Path(filename).write_text(json.dumps(status, allow_nan=False))

    resumed = False

    def finish():
        nonlocal resumed
        # Klipper repeats this event until virtual SD work has stopped.
        sd = printer.lookup_object("virtual_sdcard", None)
        if sd and sd.is_active():
            return False
        snapshot("second.json" if resumed else "final.json")
        if resumed:
            # Cancel the reverse change without re-arming the original lane.
            gcode.run_script("CANCEL_PRINT")
            snapshot("cancelled.json")
        elif (
            printer.lookup_object("plus4_tools", None) is not None
            and printer.lookup_object("pause_resume").is_paused
        ):
            # Rehearse a manual transfer after the native SD worker has stopped.
            # Switch callbacks and the guard timer must establish the new path.
            reactor = printer.get_reactor()
            now = reactor.monotonic()
            printer.lookup_object("plus4_box box1").on_sample(now, 0x3E)  # A parked
            printer.lookup_object("plus4_box box4").on_sample(now, 0x27)  # D loaded
            reactor.pause(now + 2.6)
            snapshot("changed.json")
            gcode.run_script("PLUS_FOUR_BOX_ARM SLOT=slot15 CONFIRM=LOADED")
            snapshot("armed.json")
            # File-output Klipper supplies can_extrude. Model a homed printer
            # at the saved coordinates and a target without issuing any move,
            # homing or heating G-code. No temperature callback or PWM is sent.
            toolhead = printer.lookup_object("toolhead")
            toolhead.set_position(toolhead.get_position(), homing_axes="xyz")
            heater = printer.lookup_object("extruder").get_heater()
            heater.set_temp(heater.min_extrude_temp)
            gcode.run_script("RESUME CONFIRM=FILAMENT_CHANGED")
            resumed = True
            return False  # wait for the next native pause
        Path("errors.json").write_text(json.dumps(errors))
        return True

    printer.register_event_handler("gcode:debuginput_exit", finish)

    def capture(gcmd):
        now = printer.get_reactor().monotonic()
        # Registration accepts names the dispatcher cannot parse. Use the
        # actual pinned tokenizer, including for optional commands we never send.
        for command in gcode.get_status(now)["commands"]:
            if command.startswith("PLUS") and "".join(gcode.args_r.split(command)[:3]) != command:
                raise gcmd.error(f"Unreachable registered command {command}")
        # Supply one simulated spool in the last Box. Exercise the actual
        # input callback instead of manufacturing its Moonraker response.
        for name, box in printer.lookup_objects("plus4_box"):
            box.on_sample(now, 0x37 if name == "plus4_box box4" else 0x3F)
        for index in range(1, 5):
            sensor = printer.lookup_object(f"aht10 box{index}", None)
            if sensor is not None:
                sensor.temp, sensor.humidity = 20 + index, 39 + index
        for name, drive in printer.lookup_objects("plus4_box_drive"):
            for command in ("STEPPER_BUZZ", "SET_STEPPER_ENABLE", "FORCE_MOVE"):
                if name in gcode.mux_commands.get(command, (None, {}))[1]:
                    raise gcmd.error("Unexpected generic lane handler")
            lane = name.split()[1]
            if gcode.mux_commands["MANUAL_STEPPER"][1][lane] != drive.cmd_MANUAL_STEPPER:
                raise gcmd.error("Missing guarded lane handler")
        snapshot("snapshot.json")

    gcode.register_command("CHECK_STACK", capture)
    gcode.register_command("CHECK_FANS", lambda gcmd: snapshot("fans.json"))
    gcode.register_command("SIM_ARMED", lambda gcmd: snapshot("loaded.json"))
    gcode.register_command(
        "SIM_PROGRESS", lambda gcmd: snapshot("continued.json" if resumed else "active.json")
    )

    def inject(gcmd):
        # Use the real button callbacks, guard timer and G-code mutex. No
        # physical input, movement or extrusion is involved in either event.
        reactor = printer.get_reactor()
        now = reactor.monotonic()
        box = printer.lookup_object("plus4_box box1")
        if gcmd.get_command() in ("SIM_LOADED", "SIM_TWO_SPOOLS"):
            # A and shared path occupied. Optionally park a second spool in D.
            box.on_sample(now, 0x26 if gcmd.get_command() == "SIM_TWO_SPOOLS" else 0x2E)
            switch = printer.lookup_object("filament_switch_sensor filament")
            switch._button_handler(now, True)
            reactor.pause(now + 2.6)  # wait for stable observations
        else:
            box.on_sample(now, 0x2F)  # lane A lost, path still occupied
            reactor.pause(now + 0.5)  # let the monitor schedule a native pause

    gcode.register_command("SIM_LOADED", inject)
    gcode.register_command("SIM_TWO_SPOOLS", inject)
    gcode.register_command("SIM_RUNOUT", inject)
    return capture
