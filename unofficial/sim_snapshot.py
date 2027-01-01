"""Temporary Klippy test extra. Never installed into the packaged host."""

import json
from pathlib import Path


def snapshot_time(reactor, wait, tools=None):
    # SD stops before queued moves drain. Wait only for that transition,
    # never for a particular sensor state or the prompt under test.
    now = reactor.monotonic()
    deadline = now + 5.0
    while tools and tools.pending and tools._pause_mode(now) == "settling":
        if now >= deadline:
            raise RuntimeError("Native tool pause did not settle")
        reactor.pause(min(now + 0.1, deadline))
        now = reactor.monotonic()
    # The indicator poll runs every 200 ms and remains off until paused.
    reactor.pause(now + wait)
    return reactor.monotonic()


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
        tools = None
        if filename in ("final.json", "second.json"):
            tools = printer.lookup_object("plus4_tools", None)
        now = snapshot_time(reactor, wait, tools)
        status = {}
        for name in json.loads(Path("objects.json").read_bytes()):
            obj = printer.lookup_object(name, None)
            if hasattr(obj, "get_status"):
                status[name] = obj.get_status(now)
        Path(filename).write_text(json.dumps(status, allow_nan=False))

    resumed = False
    filament_loss = False
    panel_thread = None

    def expect_resume_refusal(message):
        # File-mode dispatch exits on a command error. Use the registered
        # handler under the same mutex to inspect the state after refusal.
        with gcode.get_mutex():
            try:
                gcode.ready_gcode_handlers["RESUME_BASE"](
                    gcode.create_gcode_command("RESUME_BASE", "RESUME_BASE", {})
                )
            except gcode.error as exc:
                if str(exc) != message:
                    raise
            else:
                raise RuntimeError("Unexpected direct resume of a paused job")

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
            cancel_from_panel(reactor)
            snapshot("cancelled.json")
        elif guard and guard.slot is None and not guard.reason and sd and sd.current_file:
            # Only the calibrated synthetic M600 fixture has a disarmed
            # guard and a paused open file. Modify that private fixture.
            fixture = Path("../printer_data/gcodes/calibrated.gcode")
            if (
                not printer.lookup_object("pause_resume").sd_paused
                or not fixture.samefile(sd.current_file.name)
                or fixture.read_bytes() != b"M600\nPRINT_END\n"
            ):
                raise RuntimeError("Unexpected paused file fixture")
            with fixture.open("ab") as stream:
                stream.write(b"; changed during pause\n")
            expect_resume_refusal("Plus4 job refused: file_changed")
            snapshot("edited.json")
            gcode.run_script("CANCEL_PRINT")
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
            expect_resume_refusal("Use RESUME so printer and filament checks run before restore")
            printer.lookup_object("plus4_box box1").on_sample(reactor.monotonic(), 0x3F)
            snapshot("released.json")
            now = reactor.monotonic()
            printer.lookup_object("plus4_box box4").on_sample(now, 0x27)
            snapshot("settling.json")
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
        from unofficial.screen import actions
        from unofficial.screen.protocol import decode

        reactor = printer.get_reactor()
        now = reactor.monotonic()
        previous = json.loads(Path("active.json").read_bytes())["plus4_panel"]
        status = {
            name: printer.lookup_object(name).get_status(now)
            for name in (
                "print_stats",
                "virtual_sdcard",
                "pause_resume",
                "plus4_panel",
                "plus4_job",
                "gcode_macro M600",
            )
        }
        adjust = gcmd.get_command() == "SIM_SPEED"
        frame = b"\x71\x11\x03\x4b\x00" if adjust else b"\x65\x11\x01\x01"
        event = actions.proposal([decode(frame)], 17, previous, status, now)
        if not event or event["action"] != ("speed.percent" if adjust else "pause"):
            raise gcmd.error("Unexpected simulated panel action")
        exchange("speed" if adjust else "panel", event)

    def cancel_from_panel(reactor):
        from unofficial.screen.session import _Session, _Transcript

        bridge = _Session("2.1.3", "2.1.3", controls=True)
        status = json.loads(Path("second.json").read_bytes())
        now = reactor.monotonic()
        proposals = []
        for delay, page, event in (
            (2, 17, ""),
            (1, 17, "65 11 00 01 ff ff ff"),
            (0, 53, "65 35 00 01 ff ff ff"),
        ):
            port = _Transcript(
                {
                    "events_hex": event,
                    "navigation_hex": "66 35 ff ff ff" if delay == 1 else "",
                    "reply_hex": f"66 {page:02x} ff ff ff",
                    "now": now - delay,
                    "result": {"eventtime": now - delay, "status": status},
                }
            )
            bridge.cycle(port, port.sample, dispatch=proposals.append)
        if [e["action"] for e in proposals] != ["cancel"]:
            raise RuntimeError("Expected exactly one panel cancellation")
        exchange("cancel", proposals[0])
        while panel_thread.is_alive() and reactor.monotonic() < now + 2:
            reactor.pause(reactor.monotonic() + 0.05)

    def exchange(name, event):
        nonlocal panel_thread
        import socket
        import threading

        import webhooks

        from unofficial.screen import actions

        reactor = printer.get_reactor()
        now = reactor.monotonic()

        def submit():
            actions.send(name + ".sock", event)
            Path(name + ".json").write_text(json.dumps({"accepted": True}))

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(2.0)
            listener.bind(name + ".sock")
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
    gcode.register_command("SIM_SPEED", panel_event)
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
        # A and shared path occupied. Park D for the wrong-first job,
        # or B alongside the fourth Box's D for the three-tool job.
        samples = {"SIM_LOADED": 0x2E, "SIM_TWO_SPOOLS": 0x26, "SIM_THREE_SPOOLS": 0x2C}
        if gcmd.get_command() in samples:
            box.on_sample(now, samples[gcmd.get_command()])
            switch = printer.lookup_object("filament_switch_sensor filament")
            switch._button_handler(now, True)
            reactor.pause(now + 2.6)  # wait for stable observations
        else:
            box.on_sample(now, 0x2F)  # lane A lost, path still occupied
            reactor.pause(now + 0.5)  # let the monitor schedule a native pause

    gcode.register_command("SIM_LOADED", inject)
    gcode.register_command("SIM_TWO_SPOOLS", inject)
    gcode.register_command("SIM_THREE_SPOOLS", inject)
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
    if config.getboolean("cycle", False) is True:
        _register_cycle(printer, gcode, config)
    return capture


def _register_cycle(printer, gcode, config):
    """File-output fixture only. Never configure a real heating or feeding path."""
    from unofficial.box.dryer import Dryer
    from unofficial.box.transport import Transport
    from unofficial.printer.service import ServicePath

    pins = printer.lookup_object("pins")
    outputs = []
    for pin in ("PA3", "PA4", "PA5", "PA6"):
        obj = pins.setup_pin("digital_out", "mcu_box1:" + pin)
        obj.setup_start_value(0, 0)
        obj.setup_max_duration(2)
        outputs.append(obj)

    def cycle(gcmd):
        if not all(mcu.is_fileoutput() for _, mcu in printer.lookup_objects("mcu")):
            raise gcmd.error("Expected only file transports")
        # Fictional fixture geometry. Klipper still plans the CoreXY and
        # extrusion moves and emits them through the two MCU dictionaries.
        path = ServicePath(
            {
                "entry": [10, 10],
                "approach": [12, 10],
                "cut": [13, 10],
                "chute": [10, 15],
                "brush_start": [11, 15],
                "brush_end": [14, 15],
                "z": 10,
                "purge_mm": 1.0,
                "wipes": 2,
                "clearance": [9, 9, 16, 16],
            }
        )
        toolhead = printer.lookup_object("toolhead")
        toolhead.set_position([*path.points["entry"], path.z, 0], homing_axes="xyz")

        def service(stage):
            for (x, y), amount in path.route(stage):
                toolhead.manual_move(
                    [x, y, path.z, toolhead.get_position()[3] + amount], 1 if amount else 5
                )
            toolhead.wait_moves()

        status = json.loads(Path("snapshot.json").read_bytes())
        box = printer.lookup_object("plus4_box box1")
        switch = status["filament_switch_sensor filament"]
        switch.update(enabled=True, filament_detected=False)
        transport = Transport(
            max_age=2,
            stall_timeout=3,
            operation_timeout=8,
            tools={
                "T0": {"slot": "slot0", "material": "PLA"},
                "T1": {"slot": "slot1", "material": "PLA"},
            },
        )
        # Two synthetic tags parked. Four distinct switch transitions per
        # round trip. Only the feedback state machine can choose a drive.
        actions = [
            ("observe", None),
            ("select", "T0"),
            ("load", None),
            ("observe", None),
            ("observe", None),
            ("change", "T1"),
            ("observe", None),
            ("observe", None),
            ("load", None),
            ("observe", None),
            ("observe", None),
            ("unload", None),
            ("observe", None),
            ("observe", None),
        ]
        requests = []
        for t, (action, tool) in enumerate(actions):
            bits = 0x3C
            if t in (3, 4, 5, 6, 9, 10, 11, 12):
                bits ^= 16
            if t in (3, 6, 9, 12):
                bits ^= 32
            box.on_sample(t, bits)
            status["plus4_box box1"] = box.get_status(t)
            switch["filament_detected"] = t in (4, 5, 10, 11)
            result = transport.step(status, sampled_at=t, now=t, action=action, tool=tool)
            if result["reason"]:
                raise gcmd.error(f"Feed rehearsal failed at {t}: {result}")
            if action == "change":
                service("cut")
            if result["loaded_tool"] == "T1" and result["phase"] == "loaded":
                service("purge")
            request = transport.feed_request()
            if request is None:
                continue
            slot, direction = request
            requests.append((slot, direction))
            drive = printer.lookup_object("plus4_box_drive plus4_lane" + slot[4:])
            try:
                drive.do_enable(True)
                drive.do_move(
                    drive.commanded_pos + 0.25 * direction, speed=1.0, accel=5.0, sync=True
                )
                printer.lookup_object("toolhead").wait_moves()
            finally:
                drive.do_enable(False)
        if result["phase"] != "empty" or requests != [
            (slot, d) for slot in ("slot0", "slot1") for d in (1, 1, -1, -1)
        ]:
            raise gcmd.error("Unexpected simulated feed sequence")

        if list(toolhead.get_position()) != [*path.points["entry"], path.z, path.purge]:
            raise gcmd.error("Service path did not return to entry with expected extrusion")
        # Exercise output scheduling with synthetic temperatures and airflow.
        # Refresh the watchdog on every simulated second with an active output.
        dryer = Dryer(1, 35, 3)
        start = printer.lookup_object("toolhead").get_last_move_time() + 1
        for tick, temp in enumerate((22, 22, 22, 33, 35, 34, 35, 35, 29, 29, 29, 29, 29, 29)):
            status["aht10 box1"] = {"temperature": temp, "humidity": 35}
            for side in "ab":
                status[f"temperature_sensor heater_temp_{side}_box1"] = {"temperature": temp}
            state = dryer.step(
                status,
                sampled_at=tick,
                now=tick,
                airflow=True,
                action="start" if not tick else "observe",
            )
            for out, on in zip(outputs, [state["heat"]] + [state["fans"]] * 3):
                out.set_digital(start + tick, int(on))
        if state["phase"] != "complete":
            raise gcmd.error(f"Dryer replay did not complete: {state}")
        printer.lookup_object("toolhead").dwell(16)

    gcode.register_command("SIM_BOX_CYCLE", cycle)
