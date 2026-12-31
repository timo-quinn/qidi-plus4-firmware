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
    filament_loss = False
    panel_thread = None

    def finish():
        nonlocal resumed
        # Klipper repeats this event until virtual SD work has stopped.
        sd = printer.lookup_object("virtual_sdcard", None)
        if sd and sd.is_active():
            return False
        reactor = printer.get_reactor()
        if panel_thread and panel_thread.is_alive():
            return False
        if filament_loss:
            # Native switch handling stops SD first, then saves the pause
            # position and emits the configured warning after pause_delay.
            reactor.pause(reactor.monotonic() + 0.8)
        snapshot("second.json" if resumed else "final.json")
        guard = printer.lookup_object("plus4_box_guard", None)
        if resumed:
            # Cancel the reverse change without re-arming the original lane.
            gcode.run_script("CANCEL_PRINT")
            snapshot("cancelled.json")
        elif guard and guard.reason == "motion_stall":
            # A fresh edge on the same lane must follow the settled pause.
            deadline = reactor.monotonic() + 5.0
            while guard.motion.recovery_edges is None:
                now = reactor.monotonic()
                if now >= deadline:
                    raise RuntimeError("Guard did not observe a settled native pause")
                reactor.pause(now + 0.1)
            printer.lookup_object("plus4_box box1").on_sample(reactor.monotonic(), 0x2E)
            reactor.pause(reactor.monotonic() + 2.6)
            gcode.run_script("PLUS_FOUR_BOX_ARM SLOT=slot0 CONFIRM=LOADED")
            snapshot("recovered.json")
            gcode.run_script("CANCEL_PRINT")
        elif (
            printer.lookup_object("plus4_tools", None) is not None
            and printer.lookup_object("pause_resume").is_paused
        ):
            # Rehearse a manual transfer after the native SD worker has stopped.
            # Switch callbacks and the guard timer must establish the new path.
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

    def cold_box(gcmd):
        reactor = printer.get_reactor()
        now = reactor.monotonic()
        for side in ("a", "b"):
            sensor = printer.lookup_object(f"temperature_sensor heater_temp_{side}_box1")
            sensor.temperature_callback(now, 24.0)
        reactor.pause(now + 2.2)

    gcode.register_command("SIM_COLD_BOX", cold_box)

    # Klippy disables its API server for debug input. Attach one connection
    # inside the private simulator directory and close the listener immediately.
    def panel_event(gcmd):
        nonlocal panel_thread
        import socket
        import threading

        import webhooks

        from unofficial.screen import actions
        from unofficial.screen.protocol import decode

        reactor = printer.get_reactor()
        now = reactor.monotonic()
        previous = json.loads(Path("active.json").read_bytes())["plus4_panel"]
        status = {
            name: printer.lookup_object(name).get_status(now)
            for name in ("print_stats", "virtual_sdcard", "pause_resume", "plus4_panel")
        }
        event = actions.proposal([decode(b"\x65\x11\x01\x01")], 17, previous, status, now)
        if not event:
            raise gcmd.error("Expected a pause from the simulated panel")

        def submit():
            actions.send("panel.sock", event)
            Path("panel.json").write_text(json.dumps({"accepted": True}))

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(2.0)
            listener.bind("panel.sock")
            listener.listen(1)
            panel_thread = threading.Thread(target=submit)
            panel_thread.start()
            sock, _ = listener.accept()
        sock.setblocking(False)
        server = printer.lookup_object("webhooks").get_connection()
        client = webhooks.ClientConnection(server, sock)
        server.clients[client.uid] = client
        reactor.pause(now + 0.15)

    gcode.register_command("SIM_PANEL", panel_event)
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

    def advance_clock(gcmd):
        mcu = printer.lookup_object("mcu")
        if not mcu.is_fileoutput():
            raise gcmd.error("Synthetic clock requires file output")
        toolhead = printer.lookup_object("toolhead")
        # File mode normally reports print time zero forever. Advance only
        # this test clock past each flushed move, retaining Klipper's real
        # kinematics, step generation and extruder position history.
        toolhead.flush_step_generation()
        stamp = toolhead.print_time + 1.0
        mcu.estimated_print_time = lambda _now: stamp

    def filament(gcmd):
        nonlocal filament_loss
        reactor = printer.get_reactor()
        now = reactor.monotonic()
        filament_loss = gcmd.get_command() == "SIM_FILAMENT_LOSS"
        if not filament_loss:
            # The next G4 must synchronize print time for idle_timeout.
            advance_clock(gcmd)
        elif printer.lookup_object("idle_timeout").get_status(now)["state"] != "Printing":
            raise gcmd.error("No active motion at the simulated switch loss")
        switch = printer.lookup_object("filament_switch_sensor filament")
        switch._button_handler(now, not filament_loss)
        # Allow switch startup suppression to expire before testing a loss.
        reactor.pause(now + (0.15 if filament_loss else 2.2))

    gcode.register_command("SIM_FILAMENT", filament)
    gcode.register_command("SIM_FILAMENT_LOSS", filament)

    sample_count = 0

    def sample_motion(gcmd):
        nonlocal sample_count
        advance_clock(gcmd)
        if gcmd.get_command() == "SIM_EDGE":
            now = printer.get_reactor().monotonic()
            printer.lookup_object("plus4_box box1").on_sample(now, 0x0E)
        snapshot(f"motion-{sample_count}.json")
        sample_count += 1

    gcode.register_command("SIM_EDGE", sample_motion)
    gcode.register_command("SIM_SAMPLE", sample_motion)
    return capture
