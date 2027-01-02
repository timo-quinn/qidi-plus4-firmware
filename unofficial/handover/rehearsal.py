"""Exercise the commissioned stack in an isolated native Klippy file-output process."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import accessories, candidate, printctl, printing, reload_store, run_log
from .feed_rehearsal import BOX as MONITOR
from .feed_rehearsal import SWITCH, Feed
from .printctl import request as api

BOX = "/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SIMULATED-if00"
SHA = "a" * 64
CHANGE_RUNOUT = ("change-loss", "change-blocked")
SPARE_LOSS = ("spare-loss", "spare-bounce")
END_UNLOAD = (
    "start-spare",
    "end-rebound",
    "end-spare",
    "end-blocked",
    "end-abort",
    "end-outside",
    "end-normal",
)
AUTOMATIC = (
    *END_UNLOAD,
    "studio-auto",
    "outside",
    "relative",
    "slow-sd",
    "park-loss",
    "cascade",
    *CHANGE_RUNOUT,
    *SPARE_LOSS,
    "runout",
    "blocked-tail",
    "spare",
    "no-grip",
    "active-loss",
    "auto",
)


def load_config(config):
    """Guest-only replacement for hardware inputs and live transport checks."""
    printer = config.get_printer()
    if not printer.get_start_args().get("debugoutput"):
        raise config.error("Simulation requires file output")
    printing.register(printer, config.get("profile"))
    devices = accessories.Accessories(config)
    if devices.reader_map:
        from types import SimpleNamespace

        from extras.plus4_box_rfid import BoxReader

        # The file-output MCU has standard SPI, no retained reader command.
        # Exercise the packaged reply decoder with a synthetic query.
        def read(args, retry):
            assert args == [7] and not retry
            with Path("reader-count").open("a") as f:
                f.write("1")
            if Path("delay-reader").exists():
                # Keep the synthetic query in flight while the real Klippy
                # webhook serves both desktop and MQTT status requests.
                reactor = printer.get_reactor()
                reactor.pause(reactor.monotonic() + 0.4)
            return {"oid": 7, "status": 1, "data": bytes([1, 4, 20])}

        reader = BoxReader.__new__(BoxReader)
        reader.retained = True
        reader.oid = 7
        reader.query = SimpleNamespace(send=read)
        printer.add_object("plus4_box_rfid reader2", reader)
        reader.get_status = lambda now: {}
    directory = Path.cwd() / "box-preferences"
    directory.mkdir(mode=0o700, exist_ok=True)
    log = run_log.install(printer, devices.instance, config.get("profile"), directory)
    if config.get("power_loss", "False") == "True":
        from . import power_loss

        power_loss.install(printer, devices, config.get("profile"), log, directory)
    if devices.tags and config.getboolean("automatic_tags", False):
        if Path("standalone").read_text() == "standalone-tags-boot":
            from . import reload_store

            reload_store.Preference(directory, config.get("profile"), "tag-boot").write(True)
            printer.add_object("plus4_box_rfid reader1", reader)
        if Path("standalone").read_text().startswith("standalone-insert"):
            from . import reload_store

            reload_store.Preference(directory, config.get("profile"), "tag-insert").write(True)
        devices.tags.activate(config.get("profile"), directory)

        def insert_tag(gcmd):
            box = printer.lookup_object(MONITOR)
            box.on_sample(printer.get_reactor().monotonic(), box.sample & ~2)

        printer.lookup_object("gcode").register_command("SIMULATE_INSERT_TAG", insert_tag)
    if devices.colours:
        devices.colours.restore_reload(config.get("profile"), directory)
    sensor = printer.lookup_object("aht10 box1", None)
    if sensor is not None:
        # Keep the pinned sensor decoder and its periodic callback intact.
        def sample(register, size):
            assert register == [] and size == 6
            packed = (round(0.385 * 2**20) << 20) | round((24.5 + 50) * 2**20 / 200)
            return {"response": bytes([8]) + packed.to_bytes(5, "big")}

        sensor.i2c.i2c_read = sample
    if devices.panel:
        devices.state = "connected"
    if devices.colours:

        def install(motor):
            move = motor.do_move

            def inject(target, **params):
                move(target, **params)
                reactor = printer.get_reactor()
                box = printer.lookup_object(MONITOR)
                switch = printer.lookup_object(SWITCH).runout_helper
                if devices.colours.phase in ("box_insert", "box_insert_back"):
                    stuck = Path("standalone").read_text() == "standalone-insert-stuck"
                    path = target >= 0.5 and not stuck
                    box.on_sample(
                        reactor.monotonic(), ((box.sample ^ 0x20) & ~0x10) | (0 if path else 0x10)
                    )
                    return
                if devices.colours.phase == "box_eject":
                    assert target < 0
                    stuck = Path("standalone").read_text() == "standalone-eject-stuck"
                    if not stuck and target <= -0.5:
                        box.on_sample(reactor.monotonic(), box.sample | 2)
                    return
                # Remove from the inlet before releasing the shared path.
                path = target > 0 or target == -0.25
                if devices.colours.phase in ("end_withdrawing", "box_withdraw"):
                    assert target < 0
                    stuck = (Path.cwd() / "end-blocked").exists()
                    switch.note_filament_present(reactor.monotonic(), stuck)
                    if stuck:
                        path = True
                else:
                    switch.filament_present = target >= 0.5
                if devices.colours.phase in ("priming", "purging", "box_purge"):
                    switch.filament_present = True
                box.on_sample(
                    reactor.monotonic(),
                    (box.sample & 0x0F) | (0 if path else 0x10) | ((box.sample ^ 0x20) & 0x20),
                )

            motor.do_move = inject

        for slot in devices.colours.profile["lanes"]:
            install(printer.lookup_object(f"plus4_handover plus4_lane{slot[-1]}"))

        def clear(gcmd):
            monitor = printer.lookup_object(MONITOR)
            printer.lookup_object(SWITCH).runout_helper.filament_present = False
            monitor.on_sample(printer.get_reactor().monotonic(), monitor.sample | 0x10)

        def lose(gcmd):
            monitor = printer.lookup_object(MONITOR)
            reactor = printer.get_reactor()
            monitor.on_sample(reactor.monotonic(), monitor.sample | (1 << gcmd.get_int("LANE")))
            reactor.pause(reactor.monotonic() + 0.6)

        gcode = printer.lookup_object("gcode")

        def verify_return(gcmd):
            tool = printer.lookup_object("toolhead")
            assert tool.get_position()[:3] == [gcmd.get_float("X"), 20, 1.5], tool.get_position()
            e = printer.lookup_object("gcode_move").get_status(printer.get_reactor().monotonic())[
                "gcode_position"
            ][3]
            assert abs(e - gcmd.get_float("E")) < 0.0001, e
            if gcmd.get("RAW_E", None) is not None:
                assert abs(tool.get_position()[3] - gcmd.get_float("RAW_E")) < 0.0001, (
                    tool.get_position()
                )
            assert devices.colours.phase == "printing"
            assert devices.slot == "slot" + gcmd.get("LANE")
            if (Path.cwd() / "materials").exists():
                expected = 215 if devices.slot == "slot1" else 205
                assert (
                    printer.lookup_object("extruder").get_status(printer.get_reactor().monotonic())[
                        "target"
                    ]
                    == expected
                )
                print("Verified material target on resume", expected, flush=True)
            print("Verified return after service", devices.slot, tool.get_position(), flush=True)

        gcode.register_command("SIMULATE_CHECK", verify_return)
        gcode.register_command("SIMULATE_CLEAR", clear)
        gcode.register_command("SIMULATE_LOSS", lose)
    elif devices.loader:

        def replace(gcmd):
            printer.lookup_object(MONITOR).on_sample(printer.get_reactor().monotonic(), 0x2E)

        printer.lookup_object("gcode").register_command("SIMULATE_REFILL", replace)
        motor = devices.loader.motor
        move = motor.do_move

        def inject(target, **kwargs):
            move(target, **kwargs)
            reactor = printer.get_reactor()
            box = printer.lookup_object(MONITOR)
            switch = printer.lookup_object(SWITCH).runout_helper
            # Provide inputs separately from the actual step queue.
            box.on_sample(reactor.monotonic(), 0x0E if target == 0.25 else 0x2E)
            if target == 0.5:
                switch.filament_present = True
            reactor.pause(reactor.monotonic() + 0.3)

        motor.do_move = inject
    elif devices.slot:
        feed = Feed(printer, devices.slot)

        def load(gcmd):
            box = printer.lookup_object(MONITOR)
            switch = printer.lookup_object(SWITCH).runout_helper

            def inject(step):
                # Encoder + shared path, then another edge + inlet switch.
                box.on_sample(printer.get_reactor().monotonic(), 0x0E if step == 1 else 0x2E)
                if step == 2:
                    switch.filament_present = True
                reactor = printer.get_reactor()
                reactor.pause(reactor.monotonic() + 0.4)

            feed.run(inject)
            assert feed.phase == "awaiting_confirmation" and feed.increments == 2

        printer.lookup_object("gcode").register_command("SIMULATE_BOX_LOAD", load)

    def ready():
        # File transports report an estimated MCU time of zero forever.
        # Give all three simulated boards the same advancing clock.
        epoch = printer.get_reactor().monotonic()
        for _, board in printer.lookup_objects("mcu"):
            board.estimated_print_time = lambda eventtime: eventtime - epoch
        tool = printer.lookup_object("toolhead")
        if Path("box-air").exists():
            printer.lookup_object(MONITOR).on_sample(epoch, 0x3F)

            # Exercise the actual ADC decoder, then interrupt it while keeping
            # the native temperature object alive with its last good reading.
            def probes(now):
                if not Path("hold-probes").exists():
                    for side in "ab":
                        adc = printer.lookup_object(
                            "temperature_sensor heater_temp_" + side + "_box1"
                        ).sensor
                        adc.adc_callback([(now - epoch - 0.01, adc.adc_convert.calc_adc(22.0))])
                return now + 0.3

            reactor = printer.get_reactor()
            reactor.register_timer(probes, reactor.NOW)
        if (Path.cwd() / "dashboard-break").exists():
            # File output normally skips all waits. Exercise the pinned
            # heater loop with cold synthetic inputs, still writing packets.
            heaters = printer.lookup_object("heaters")
            native_wait = heaters._wait_for_temperature

            def cold_wait(heater):
                args = printer.get_start_args()
                output = args.pop("debugoutput")
                try:
                    native_wait(heater)
                finally:
                    args["debugoutput"] = output

            heaters._wait_for_temperature = cold_wait
            hotend = printer.lookup_object("extruder").get_heater()
            set_temp = hotend.set_temp

            def record(temp):
                if temp:
                    (Path.cwd() / "unexpected-hotend").touch()
                set_temp(temp)

            hotend.set_temp = record
        if (Path.cwd() / "dashboard-tune").exists():
            # File-output MCUs don't throttle buffered moves. Simulate short
            # stalls inside native SD dispatch, as on a full motion queue.
            dispatcher = printer.lookup_object("gcode")
            dwell = dispatcher.register_command("G4", None)

            def slow_dwell(gcmd):
                dwell(gcmd)
                reactor = printer.get_reactor()
                reactor.pause(reactor.monotonic() + 0.25)

            dispatcher.register_command("G4", slow_dwell)

            def check_exclusion(gcmd):
                view = printer.lookup_object("exclude_object").get_status()
                assert view["current_object"] == "LID.STL_1"
                assert view["excluded_objects"] == ["LID.STL_1"]
                # SD advanced to X40 while the actual toolhead stayed at X26.
                assert printer.lookup_object("gcode_move").get_status()["gcode_position"][0] == 40
                assert tool.get_position()[0] == 26
                (Path.cwd() / "excluded").touch()

            dispatcher.register_command("SIMULATE_EXCLUSION", check_exclusion)
        manual = (Path.cwd() / "dashboard-manual").exists()
        preparing = manual or (Path.cwd() / "prepare").exists()
        if preparing:
            # Replace only the missing endstop inputs. Exercise the real safe
            # Z home, probe sessions, dual Z adjustment and mesh interpolation.
            kin = tool.get_kinematics()
            home = kin.home

            def home_axes(state):
                if state.get_axes() == [2]:
                    return home(state)
                assert state.get_axes() == [0, 1]
                tool.set_position([10, 10, *tool.get_position()[2:]], homing_axes="xy")

            kin.home = home_axes

            def trigger(mcu, pos, speed, check_movement=True):
                pos[2] = 1.0
                tool.set_position(pos)
                if devices.preparation["step"] == "mesh" and not Path("first-probe").exists():
                    Path("first-probe").touch()
                    reactor = printer.get_reactor()
                    deadline = reactor.monotonic() + 5
                    while not Path("release-probe").exists() and reactor.monotonic() < deadline:
                        reactor.pause(reactor.monotonic() + 0.05)
                    tool.wait_moves()
                return pos

            printer.lookup_object("homing").probing_move = trigger
        else:
            tool.set_position(
                [
                    10,
                    10,
                    15 if Path("rebooted").exists() and not Path("box-recovery").exists() else 1,
                    0,
                ],
                homing_axes="xyz",
            )

        if (
            preparing
            or Path("box-recovery").exists()
            or (Path.cwd() / "studio-auto").exists()
            or (Path.cwd() / "standalone").exists()
        ):
            # Advance only the file-output clock for acknowledged motion.
            # The Studio final park has a long round trip to the cutter.
            wait_moves = tool.wait_moves

            def drain():
                nonlocal epoch
                wait_moves()
                now = printer.get_reactor().monotonic()
                end, clock, _ = tool.check_busy(now)
                epoch -= max(0, end - clock + 0.01)
                # The simulated boards skipped time but the host polling timer
                # did not. Take a fresh synthetic I2C reading if one fell due.
                if sensor is not None and devices.environment.condition("air", now) == "stale":
                    sensor._sample_aht(now)

            tool.wait_moves = drain

        def status(name, **extra):
            obj = printer.lookup_object(name)
            original = obj.get_status
            obj.get_status = lambda t: dict(original(t), **extra)

        if not preparing:
            status("z_tilt", applied=True)
            status("bed_mesh", mesh_matrix=[[0.0, 0.0], [0.0, 0.0]])
        if devices.colours:
            auto = devices.colours.automatic
            box = printer.lookup_object(MONITOR)
            # The spare test starts with T0 absent and loses parked T1 after priming.
            bits = 0x31 if auto and auto.get("spares") else 0x3C
            if (Path.cwd() / "park-loss").exists():
                bits = 0x38
            if (Path.cwd() / "start-spare").exists():
                bits = 0x33  # Both primary lanes absent, only T1 has a spare
            if auto and auto.get("runout"):
                bits = 0x30 if "slot3" in devices.colours.profile["lanes"] else 0x38
            if auto and "insert_mm" in auto:
                bits |= 2
            if Path("power-loss-spare").exists():
                bits = 0x3A
            if Path("power-loss-box-missing").exists() and Path("rebooted").exists():
                bits = 0x3E
            box.on_sample(epoch, bits if auto else 0x2C)
            printer.lookup_object(SWITCH).runout_helper.filament_present = not auto
            if (Path.cwd() / "standalone").exists() and Path(
                "standalone"
            ).read_text() == "standalone-loss":
                c = devices.colours

                def lose_target(now):
                    if c.phase == "box_heat" and c.station.previous:
                        box.on_sample(c.reactor.monotonic(), box.sample | 1)
                        return c.reactor.NEVER
                    return now + 0.1

                c.reactor.register_timer(lose_target, c.reactor.NOW)
            if (Path.cwd() / "end-rebound").exists():
                c = devices.colours
                observed = None

                def late_pulse(now):
                    nonlocal observed
                    if c.phase == "end_clear":
                        if observed is None:
                            observed = now
                        elif now - observed >= 1:
                            box.on_sample(c.reactor.monotonic(), box.sample ^ 0x20)
                            return c.reactor.NEVER
                    return now + 0.1

                c.reactor.register_timer(late_pulse, c.reactor.NOW)
            if (Path.cwd() / "material-slip").exists():
                c = devices.colours

                def slip(now):
                    if c.phase == "material_wait":
                        box.on_sample(now, box.sample ^ 0x20)
                        return c.reactor.NEVER
                    return now + 0.1

                c.reactor.register_timer(slip, c.reactor.NOW)
            if (Path.cwd() / "spare-loss").exists():
                c = devices.colours
                bounce = (Path.cwd() / "spare-bounce").exists()
                lost_at = None

                def lose_spare(now):
                    nonlocal lost_at
                    if c.phase == "runout_wait" and c.recovery.state is not None:
                        if lost_at is None:
                            lost_at = now
                        elif now - lost_at >= 1:
                            if box.sample & 4:
                                if now - lost_at < 2:
                                    return now + 0.1
                                box.on_sample(c.reactor.monotonic(), box.sample & ~4)
                                return c.reactor.NEVER
                            box.on_sample(c.reactor.monotonic(), box.sample | 4)
                            if not bounce:
                                return c.reactor.NEVER
                    return now + 0.1

                c.reactor.register_timer(lose_spare, c.reactor.NOW)
            change_loss = (Path.cwd() / "change-loss").exists()
            if change_loss:
                c = devices.colours

                def exhaust_during_pause(now):
                    if c.phase == "settling" and c.transit and c.transit.state is not None:
                        assert c.tools.pending == "T1" and c.guard.pause.is_paused
                        box.on_sample(c.reactor.monotonic(), box.sample | 1)
                        return c.reactor.NEVER
                    return now + 0.1

                c.reactor.register_timer(exhaust_during_pause, c.reactor.NOW)
            if (Path.cwd() / "slow-sd").exists():
                # The packaged SD reader dispatches fileno() to its worker. Make
                # a real guard timer run while the descriptor request is pending.
                c = devices.colours
                executor = c.sd.executor
                submit = executor.submit
                pending = {"stabilizing", "restored"}

                def delayed(fn, *args, **kwargs):
                    if fn.__name__ != "fileno" or c.phase not in pending:
                        return submit(fn, *args, **kwargs)
                    pending.remove(c.phase)
                    before = c.reactor.monotonic()

                    def slow_read():
                        time.sleep(0.35)
                        return fn(*args, **kwargs)

                    result = submit(slow_read)
                    assert before < c.guard.last <= c.reactor.monotonic()
                    Path("sample-" + c.phase).touch()
                    print("Verified guard poll during SD file check", c.phase, flush=True)
                    return result

                executor.submit = delayed
            if auto:
                move = tool.manual_move
                drained = 0

                def pull(target, speed):
                    nonlocal drained
                    previous = tool.get_position()[3]
                    move(target, speed)
                    # Homing and probing can pass only a partial XYZ target.
                    if len(target) < 4 or target[3] is None:
                        return
                    phase = devices.colours.phase
                    if (
                        phase == "box_cut"
                        and tuple(target[:2]) == devices.colours.path.points["cut"]
                    ):
                        Path("cut-visited").touch()
                    if phase == "end_parking" and (Path.cwd() / "end-abort").exists():
                        # File-output wait_moves does not sleep for the lift.
                        reactor = printer.get_reactor()
                        reactor.pause(reactor.monotonic() + 0.6)
                    if change_loss and not devices.colours.completed:
                        assert phase != "cutting", "Attempted to cut an exhausted lane"
                    if (
                        phase == "parking"
                        and (Path.cwd() / "park-loss").exists()
                        and not box.sample & 2
                    ):
                        assert target[2] > 1.5
                        box.on_sample(printer.get_reactor().monotonic(), box.sample | 2)
                    if phase in ("priming", "purging", "box_purge"):
                        drained = 0
                    if phase == "draining" and target[3] > previous:
                        assert target[:3] == [10, 15, 1]
                        drained += 1
                        if drained <= 2:
                            bits = box.sample ^ 0x20
                            box.on_sample(
                                printer.get_reactor().monotonic(),
                                bits | (0x10 if drained == 2 else 0),
                            )
                        if drained == 4 and not (Path.cwd() / "blocked-tail").exists():
                            printer.lookup_object(SWITCH).runout_helper.filament_present = False
                    if (
                        target[3] > previous
                        and phase in ("priming", "purging", "box_purge")
                        and not (
                            phase in ("purging", "box_purge") and (Path.cwd() / "no-grip").exists()
                        )
                    ):
                        box.on_sample(printer.get_reactor().monotonic(), box.sample ^ 0x20)

                tool.manual_move = pull
        elif devices.slot:
            box = printer.lookup_object(MONITOR)
            pin = printer.lookup_object("output_pin beeper").mcu_pin
            set_output = pin.set_digital

            def trace_beeper(stamp, value):
                set_output(stamp, value)
                if Path("trace-chime").exists():
                    with Path("chime-edges").open("a") as trace:
                        trace.write(f"{stamp} {int(value)}\n")

            pin.set_digital = trace_beeper
            if Path("power-loss-lane").exists():
                box.on_sample(epoch, 0x2E)
                printer.lookup_object(SWITCH).runout_helper.filament_present = True
            else:
                box.on_sample(epoch, 0x3E)
            # File output skips the wall time of a dwell. Supply the sensor
            # transition and clock time only. The real guard must pause SD.
            gcode = printer.lookup_object("gcode")
            dwell = gcode.register_command("G4", None)

            def lose_lane(gcmd):
                dwell(gcmd)
                if gcmd.get("P", None) == "600":
                    reactor = printer.get_reactor()
                    if Path("notice-check").exists():
                        # Hold the synthetic sensor edge until the display has
                        # sampled an active checked job on the real SD worker.
                        Path("before-runout").touch()
                        deadline = reactor.monotonic() + 8
                        while not Path("release-runout").exists():
                            assert reactor.monotonic() < deadline
                            reactor.pause(reactor.monotonic() + 0.05)
                    box.on_sample(reactor.monotonic(), 0x2F)
                    reactor.pause(reactor.monotonic() + 0.6)

            gcode.register_command("G4", lose_lane)
        else:
            status(SWITCH, enabled=True, filament_detected=True)
            if not devices.uart_only and (
                Path("panel-level").exists()
                or Path("panel-resume").exists()
                or Path("power-loss-panel-path").exists()
            ):
                printer.lookup_object(MONITOR).on_sample(epoch, 0x3F)
                if Path("power-loss-panel-path").exists():

                    def crossing(now):
                        if not Path("crossing").exists():
                            return now + 0.05
                        box = printer.lookup_object(MONITOR)
                        box.on_sample(now, 0x2F)
                        box.on_sample(now, 0x3F)
                        return printer.get_reactor().NEVER

                    printer.get_reactor().register_timer(crossing, epoch + 0.05)
        if manual:
            status("heater_generic chamber", temperature=22.0)
        else:
            status("temperature_sensor chamber_probe", temperature=22.0)
        for name in ("heater_bed", "extruder"):
            status(name, temperature=22.0)
        if Path("panel-heated").exists():
            # Simulate the thermistor only. Keep native target and PID busy checks.
            bed = printer.lookup_object("heaters").lookup_heater("heater_bed")

            def bed_sample(now):
                bed.smoothed_temp = (
                    bed.target_temp if bed.target_temp and Path("settle-bed").exists() else 22.0
                )
                return bed.smoothed_temp, bed.target_temp

            bed.get_temp = bed_sample
            bed_status = bed.get_status
            bed.get_status = lambda t: dict(bed_status(t), temperature=bed_sample(t)[0])
        if devices.colours or manual:
            hotend = printer.lookup_object("extruder")
            original = hotend.get_status

            hold_heat = (Path.cwd() / "material-abort").exists()

            def measured(t):
                data = original(t)
                # Keep this cancellation fixture below the replacement target
                # while the HTTP client connects, even on a busy test host.
                if hold_heat and data["target"] == 215:
                    return dict(data, temperature=205.0)
                return dict(data, temperature=data["target"] or 22.0)

            hotend.get_status = measured

    printer.register_event_handler("klippy:ready", ready)
    return devices


def panel_cycle(
    work, session, page, touch=None, destination=None, *, setting=None, keyboard=None, power=None
):
    from unofficial.screen.session import _Transcript

    reply = {} if page is None else {"reply_hex": f"66{page:02x}ffffff"}
    if power:
        reply["events_hex"] = {"sleep": "86ffffff", "wake": "87ffffff"}[power]
    elif setting is not None:
        widget, value = setting
        reply["events_hex"] = (
            bytes([113, {16: 14, 18: 17, 36: 35, 58: 35}.get(page, page), widget])
            + value.to_bytes(2, "little")
            + b"\xff" * 3
        ).hex()
    elif keyboard is not None:
        reply["events_hex"] = (keyboard + b"\xff" * 3).hex()
    elif touch is not None:
        reply["events_hex"] = f"65{page:02x}{touch:02x}01ffffff"
    if destination is not None:
        reply["navigation_hex"] = f"66{destination:02x}ffffff"
    frames = []

    class Panel(_Transcript):
        def write(self, frame):
            frames.append(frame)
            if frame.startswith(bytes.fromhex("3aa1bb447ffffe01")):
                self.pending = b"\x05\xff\xff\xff"
                return len(frame)
            return super().write(frame)

    port = Panel(reply)
    report = accessories.cycle(session, port, work, threading.Event())
    assert not port.in_waiting and not port.reply and not port.navigation
    return dict(report, frames=frames)


def slicer_request(work, path, body=None, *, studio=False, host_store=None):
    import http.client
    import json

    from .slicer import Server

    key = "1" * 64
    library = work / "library" if studio else None
    if library:
        library.mkdir(mode=0o700, exist_ok=True)
    with Server(
        work,
        key,
        port=0,
        control=True,
        studio_profile=studio,
        library=library,
        host_store=host_store,
        power_caselight=(work / "dashboard-manual").exists(),
        manual_controls=(work / "dashboard-manual").exists()
        or (work / "dashboard-tune").exists()
        or (work / "standalone").exists(),
    ) as server:
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        conn = http.client.HTTPConnection(*server.server_address, timeout=30)
        headers = {"X-Api-Key": key}
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        elif body:
            headers["Content-Type"] = "multipart/form-data; boundary=example"
        try:
            conn.request("GET" if body is None else "POST", path, body, headers)
            response = conn.getresponse()
            result = json.loads(response.read())
            assert response.status in (200, 201), result
            return result
        finally:
            conn.close()
            thread.join()


def slicer_cancel(work):
    """Exercise the live path when the optional host dependency is present."""
    import json

    from .slicer import Server

    try:
        from websockets.sync.client import connect
    except ImportError:
        assert slicer_request(work, "/printer/print/cancel", b"")["result"] == "ok"
        return

    key = "1" * 64
    with Server(
        work, key, port=0, control=True, studio_profile=True, library=work / "library"
    ) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,))
        worker.start()
        try:
            with connect(
                f"ws://127.0.0.1:{server.server_port}/websocket",
                additional_headers={"X-Api-Key": key},
            ) as ws:
                prefs = {"namespace": "fluidd", "key": "uiSettings.layout"}
                for number, (verb, params) in enumerate(
                    (("post", dict(prefs, value=["printer"])), ("get", prefs), ("delete", prefs)),
                    10,
                ):
                    ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": number,
                                "method": "server.database." + verb + "_item",
                                "params": params,
                            }
                        )
                    )
                    reply = json.loads(ws.recv(timeout=5))
                    assert reply["id"] == number and reply["result"] == dict(
                        prefs, value=["printer"]
                    )
                print("Verified live Fluidd preferences", flush=True)
                ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 14,
                            "method": "printer.objects.query",
                            "params": {"objects": {"configfile": ["settings"]}},
                        }
                    )
                )
                settings = json.loads(ws.recv(timeout=5))["result"]["status"]["configfile"][
                    "settings"
                ]
                assert (
                    settings["printer"]["kinematics"] == "corexy"
                    and settings["extruder"]["max_temp"] > 205
                )
                assert "mcu" not in settings
                assert all(
                    settings[name] == {}
                    for name in (
                        "virtual_sdcard",
                        "display_status",
                        "pause_resume",
                        "gcode_macro cancel_print",
                    )
                )
                ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 15,
                            "method": "printer.gcode.script",
                            "params": {"script": "M105"},
                        }
                    )
                )
                response = json.loads(ws.recv(timeout=5))
                assert response.get("result") == "ok", response
                message = json.loads(ws.recv(timeout=5))
                assert (
                    message["method"] == "notify_gcode_response"
                    and "T:22.0 /205.0 B:22.0 /50.0" in message["params"][0]
                ), message
                print("Verified live dashboard profile and temperature response", flush=True)
                ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "printer.objects.subscribe",
                            "params": {"objects": {"print_stats": ["filename", "state"]}},
                        }
                    )
                )
                initial = json.loads(ws.recv(timeout=5))
                assert initial["result"]["status"]["print_stats"] == {
                    "filename": "test.gcode",
                    "state": "paused",
                }
                deadline = time.monotonic() + 5
                while True:
                    ws.send(
                        json.dumps(
                            {"jsonrpc": "2.0", "id": 3, "method": "server.temperature_store"}
                        )
                    )
                    readings = json.loads(ws.recv(timeout=5))["result"]
                    if len(readings["extruder"]["temperatures"]) >= 2:
                        break
                    assert time.monotonic() < deadline, readings
                    time.sleep(0.1)
                assert readings["extruder"]["targets"][-2:] == [205, 205]
                assert readings["heater_bed"]["targets"][-2:] == [50, 50]
                assert "speeds" in readings["temperature_fan adaptive_board_fan"]
                ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "server.sensors.measurements",
                            "params": {"sensor": "extruder"},
                        }
                    )
                )
                sensor = json.loads(ws.recv(timeout=5))["result"]["extruder"]
                assert sensor["target"][-2:] == [205, 205]
                assert len(sensor["target"]) == len(sensor["temperature"])
                print(
                    "Verified live temperature histories, sensor measurements and fan samples",
                    flush=True,
                )
                ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "printer.print.cancel"}))
                assert json.loads(ws.recv(timeout=5))["result"] == "ok"
                changes = [json.loads(ws.recv(timeout=5)) for _ in range(2)]
                notices = {item["method"]: item["params"][0] for item in changes}
                assert notices["notify_status_update"] == {"print_stats": {"state": "cancelled"}}
                done = notices["notify_history_changed"]
                assert done["action"] == "finished" and done["job"]["status"] == "cancelled"
                assert done["job"]["filename"] == "test.gcode" and done["job"]["exists"]
                print("Verified live WebSocket cancellation and changed fields", flush=True)
        finally:
            server.shutdown()
            worker.join()


def studio_pair():
    # Synthetic geometry with a complete station block. None of the
    # slicer's station extrusion may reach the native job.
    return (
        b"M73 P0 R8\nM106 S0\nM106 P2 S0\nDISABLE_BOX_HEATER\nBOX_TEMP_SET VT0=0 VT1=0\n"
        b"PRINT_START BED=50 HOTEND=205 CHAMBER=0 EXTRUDER=0\n"
        b"SET_PRINT_STATS_INFO TOTAL_LAYER=2\nM83\nT0\nG90\nG21\nM83\n"
        b"G1 X20 Y20 Z1.5 E0.1 F600\nG1 Z15 F1200\n"
        b"TOOL_CHANGE_START F=0 T=1\nDISABLE_ALL_SENSOR\nG1 E-5 F300\n"
        b"CUT_FILAMENT T=0\nMOVE_TO_TRASH\nM400\nM104 S220\nM106 S0\nM106 P2 S0\n"
        b"UNLOAD_T0\nG92 E0\nM83\nG1 E2 F50\nT1\n"
        b"SET_HEATER_TEMPERATURE HEATER=extruder TARGET=220 WAIT=1\nM400\nM106 S60\n"
        b"G1 E1 F50\nG1 E38 F300\nM73 P50 R4\nG1 E-2 F1800\n"
        b"M104 S205\nM400\nM106 S255\nG91\nG1 X-5 F60\nG1 X5 F60\nG90\n"
        b"M109 S205\nG92 E0\nM400\nCLEAR_FLUSH\nCLEAR_OOZE\nM400\nM106 S0\n"
        b"TOOL_CHANGE_END\nG1 Y305 F9000\nENABLE_ALL_SENSOR\n"
        b"G1 Z1.5 F600\nSIMULATE_CHECK X=20 E=0 RAW_E=2.85 LANE=1\nG1 X24 E0.2 F600\n"
        b"DISABLE_BOX_HEATER\nM141 S0\nM140 S0\nDISABLE_ALL_SENSOR\n"
        b"G1 E-3 F1800\nG0 Z5 F600\nUNLOAD_FILAMENT T=1\nG0 Y290 F12000\n"
        b"G0 X90 Y290 F12000\nG1 Z10 F600\nM104 S0\nM73 P100 R0\n"
    )


def slicer_start(work, *, studio=False, octo=False, pair=False):
    job = studio_pair() if pair else (work / "test.gcode").read_bytes()
    if pair and (work / "materials").exists():
        job = (
            job.replace(b"M104 S205", b"M104 S215")
            .replace(b"M109 S205", b"M109 S215")
            .replace(b"RAW_E=2.85", b"RAW_E=3.35")
        )
    if studio:
        job = job.replace(b"M600\n", b"TIMELAPSE_TAKE_FRAME\nM0\n")
        job = job.replace(
            b"HOTEND=205\n",
            b"HOTEND=205 CHAMBER=0 EXTRUDER=0\nSET_PRINT_STATS_INFO TOTAL_LAYER=1\nM83\nT0\n",
        ).replace(
            b"PRINT_END\n",
            b"DISABLE_BOX_HEATER\nM141 S0\nM140 S0\nDISABLE_ALL_SENSOR\n"
            b"G1 E-3 F1800\nG0 Z5 F600\nUNLOAD_FILAMENT T=0\nG0 Y290 F12000\n"
            b"G0 X90 Y290 F12000\nG1 Z10 F600\nM104 S0\n",
        )
        if not octo:
            job = job.replace(
                b"M83\nT0\n", b"M83\nM140 S50\nM104 S205\nM141 S0\nG4 P3000\nT0\n"
            ).replace(b"G0 X90 Y290 F12000", b"G0 X90 F12000")
        job = (
            b"EXCLUDE_OBJECT_DEFINE NAME=Part CENTER=20,20 POLYGON=[[18,18],[20,23],[22,18]]\n"
            b"M73 P0 R4\nM106 S0\nM106 P2 S0\nDISABLE_BOX_HEATER\nBOX_TEMP_SET VT0=0\n"
            + job.replace(b"TIMELAPSE_TAKE_FRAME\n", b"TIMELAPSE_TAKE_FRAME\nM73 P37 R3\n")
            + b"M73 P100 R0\n"
        )
    body = (
        b'--example\r\nContent-Disposition: form-data; name="root"\r\n\r\ngcodes\r\n'
        b'--example\r\nContent-Disposition: form-data; name="print"\r\n\r\ntrue\r\n'
        b'--example\r\nContent-Disposition: form-data; name="file"; filename="test.gcode"\r\n\r\n'
        + job
        + b"\r\n--example--\r\n"
    )
    if (work / "studio-plates").exists():
        import io
        import zipfile

        plates = io.BytesIO()
        with zipfile.ZipFile(plates, "w", zipfile.ZIP_DEFLATED) as archive:
            # Selecting the default would fail the independent position check.
            archive.writestr(
                "Metadata/plate_1.gcode",
                job.replace(b"SIMULATE_CHECK X=20", b"SIMULATE_CHECK X=19"),
            )
            archive.writestr("Metadata/plate_2.gcode", job)
        body = (
            b'--example\r\nContent-Disposition: form-data; name="file"; filename="pair.3mf"\r\n\r\n'
            + plates.getvalue()
            + b"\r\n--example--\r\n"
        )
        assert not slicer_request(work, "/server/files/upload", body, studio=True)["print_started"]
        [entry] = slicer_request(work, "/api/qidiclient/files/list", studio=True)["result"]
        assert [p["plate_index"] for p in entry["plates"]] == ["1", "2"]
        if (work / "queue-plates").exists():
            queue = "/server/job_queue/"
            params = {"filenames": ["pair.3mf"], "plateindex": 2}
            [ticket] = slicer_request(work, queue + "job", params, studio=True)["result"][
                "queued_jobs"
            ]
            assert ticket["plateindex"] == "2"
            started = slicer_request(work, queue + "start", b"", studio=True)["result"]
            assert started == {"queue_state": "paused", "queued_jobs": []}
            print("Verified queued Studio plate start after bridge restart", flush=True)
        else:
            options = {"filename": "pair.3mf", "plateindex": "2", "need_extract": True}
            assert (
                slicer_request(work, "/printer/print/start", options, studio=True)["result"] == "ok"
            )
            print("Verified separate saved Studio plate start after bridge restart", flush=True)
    elif pair:
        assert slicer_request(work, "/server/files/upload", body, studio=True)["print_started"]
    elif studio:
        body = body.replace(b"\r\ntrue\r\n", b"\r\nfalse\r\n")
        if octo:
            receipt = slicer_request(work, "/api/files/local", body, studio=True)
            assert receipt["done"] and not receipt["print_started"]
            resource = receipt["files"]["local"]["refs"]["resource"]
            assert (
                slicer_request(work, resource, {"command": "select", "print": True}, studio=True)
                == {}
            )
            print("Verified OctoPrint local upload and saved Studio job selection", flush=True)
            return
        assert not slicer_request(work, "/server/files/upload", body, studio=True)["print_started"]
        info = slicer_request(work, "/server/files/metadata?filename=test.gcode", studio=True)
        assert info["result"]["size"] > 0
        queue = "/server/job_queue/"
        pending = slicer_request(work, queue + "job?filenames=test.gcode", b"", studio=True)[
            "result"
        ]
        assert pending["queue_state"] == "paused" and len(pending["queued_jobs"]) == 1
        scanned = slicer_request(
            work, "/server/files/metascan", {"filename": "test.gcode"}, studio=True
        )
        assert scanned["result"] == info["result"]
        started = slicer_request(work, queue + "start", b"", studio=True)["result"]
        assert started == {"queue_state": "paused", "queued_jobs": []}
        print("Verified slicer library restart and explicit queued Studio job start", flush=True)
    else:
        assert slicer_request(work, "/server/files/upload", body)["print_started"]


def reversed_plate(job):
    # Use opposite file numbering while retaining the same expected physical sequence.
    assert b"\nT0\n" in job and b"\nT1\n" in job
    return b"".join(
        {b"T0\n": b"T1\n", b"T1\n": b"T0\n"}.get(line, line)
        for line in job.splitlines(keepends=True)
    )


def stock_dashboard(bridge):
    from . import bridge_rpc

    client = bridge_rpc.Session(bridge, live=True)
    client.call(
        "server.connection.identify",
        {
            "type": "web",
            "client_name": "QIDI Tech",
            "version": "1.30.4",
            "url": "https://example.invalid",
        },
    )
    return client


def dashboard_mapping(work):
    """Play back the stock first-print dialogue with two reversed file tools."""
    from .slicer import Server

    catalog = work / "dashboard.cfg"
    catalog.write_text(
        "[fila1]\nfilament=PLA\ntype=PLA\nmin_temp=190\nmax_temp=220\n"
        "box_min_temp=0\nbox_max_temp=40\n[colordict]\n1=#112233\n2=#ABCDEF\n[vendor_list]\n1=Example\n"
    )
    job = work / "colour.gcode"
    job.write_bytes(
        b"; filament_type = PLA;PLA\n; filament_colour = #ABCDEF;#112233\n"
        + reversed_plate((work / "test.gcode").read_bytes())
    )
    with Server(
        work, "b" * 64, port=0, control=True, job_mapping=True, filament_catalog=catalog
    ) as bridge:
        bridge.prepare_upload(bridge.library, job.name, job)
        for lane in range(2):
            bridge.box_view.observe(
                bridge.snapshot(),
                tag=(bridge.catalog.public, lane, {"material": 1, "color": lane + 1}),
            )
        client = stock_dashboard(bridge)
        variables = client.call("printer.objects.subscribe", {"objects": {"save_variables": None}})[
            "status"
        ]["save_variables"]["variables"]
        assert variables["box_count"] == 1, variables
        [file] = client.call(
            "server.files.get_directory", {"root": "gcodes", "path": "gcodes", "extended": True}
        )["files"]
        assert file["used_extruders"] == [0, 1] and file["preset_colours"] == ["#ABCDEF", "#112233"]
        script = "\n".join(
            f"SAVE_VARIABLE VARIABLE=value_t{i} VALUE=\"'slot{1 - i}'\"" for i in range(2)
        )
        assert client.call("printer.gcode.script", {"script": script}) == "ok"
        assert client.call("printer.print.start", {"filename": job.name}) == "ok"
        print("Verified Fluidd first print with reversed Box lanes", flush=True)


def reprint_plates(work):
    """Restore a prior Fluidd selection across a bridge restart."""
    import zipfile

    from .slicer import Server

    library = work / "library"
    library.mkdir(mode=0o700)
    archive = work / "pair.3mf"
    job = (work / "test.gcode").read_bytes()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Metadata/plate_1.gcode", job.replace(b"G1 X24", b"G1 X18"))
        z.writestr("Metadata/plate_2.gcode", reversed_plate(job))
    options = {"port": 0, "library": library, "control": True, "job_mapping": True}
    with Server(work, "b" * 64, **options) as bridge:
        bridge.prepare_upload(bridge.library, archive.name, archive)
        metadata = bridge.library.metadata(archive.name, plate="2")
        metadata["consumable"] = [1, 0]
        bridge.history.stage("tmppriorjob.gcode", metadata)
        previous = bridge.snapshot()
        previous["status"]["print_stats"].update(
            filename="tmppriorjob.gcode",
            state="complete",
            total_duration=12,
            print_duration=10,
            filament_used=1,
        )
        bridge.history.observe(previous, force=True)
    with Server(work, "b" * 64, **options) as bridge:
        client = stock_dashboard(bridge)
        [row] = client.call("server.history.list", {})["jobs"]
        assert "Plate 2, T0=1B, T1=1A" in row["filename"], row
        assert client.call("printer.print.start", {"filename": row["filename"]}) == "ok"
        print("Verified Fluidd plate reprint and Box assignments after restart", flush=True)


def remote_start(work, lanes):
    """Feed a selected 3MF plate through real loopback HTTP and TLS."""
    import base64
    import http.client
    import io
    import json
    import ssl
    import zipfile
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from .slicer import Server

    cert = work / "cert.pem"
    key = work / "source.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        timeout=10,
        stderr=subprocess.PIPE,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Metadata/plate_1.gcode", b"NOT_A_JOB")
        job = (work / "test.gcode").read_bytes()
        if lanes:
            assert lanes == [0, 1]
            job = reversed_plate(job)
        if (work / "remote-controls").exists():
            job = job.replace(b"M600\n", b"PAUSE\n")
        z.writestr("Metadata/plate_2.gcode", job)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        z.writestr("Metadata/plate_2.png", png)
    body = buf.getvalue()

    class Source(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/model.3mf" and not self.headers.get("X-Api-Key")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    with HTTPServer(("127.0.0.1", 0), Source) as source:
        source.socket = tls.wrap_socket(source.socket, server_side=True)
        origin = "https://127.0.0.1:" + str(source.server_port)
        library = work / "remote-library"
        library.mkdir(mode=0o700)
        options = {
            "port": 0,
            "library": library,
            "control": True,
            "job_origin": origin,
            "job_mapping": bool(lanes),
            "job_ca": cert,
            "reconnect_job": True,
        }
        with Server(work, "c" * 64, **options) as bridge:
            with ThreadPoolExecutor(max_workers=2) as pool:
                source.timeout = 5
                bridge.timeout = 5
                pool.submit(source.handle_request)
                pool.submit(bridge.handle_request)
                conn = http.client.HTTPConnection(*bridge.server_address, timeout=10)
                try:
                    params = {
                        "uid": "example-712",
                        "fileurl": origin + "/model.3mf",
                        "filename": "test.3mf",
                        "consumable": lanes[::-1],
                        "plateindex": "2",
                    }
                    conn.request(
                        "POST",
                        "/printer/print/start",
                        json.dumps(params),
                        {"X-Api-Key": "c" * 64, "Content-Type": "application/json"},
                    )
                    reply = conn.getresponse()
                    response = json.loads(reply.read())
                    assert reply.status == 200 and response == {"result": "ok"}, response
                finally:
                    conn.close()
            bridge.cloud.worker.join(20)
            result = bridge.cloud.status()
            assert result["jobState"] == "started", result
            if not lanes:
                deadline = time.monotonic() + 10
                while True:
                    view = bridge.invoke(
                        "GET",
                        "/printer/objects/query",
                        {"print_stats": "filename,plateindex,state"},
                    )
                    stats = view["status"]["print_stats"]
                    if stats.get("state") == "paused":
                        break
                    assert time.monotonic() < deadline, stats
                    time.sleep(0.1)
                assert stats == {"filename": "test.3mf", "plateindex": "2", "state": "paused"}, (
                    stats
                )
                assert bridge.active_plate("2") == png
                print("Verified active remote plate and PNG", flush=True)
            print("Verified remote plate start over loopback TLS", lanes, flush=True)
        if not lanes:
            with Server(work, "d" * 64, **options) as restarted:
                assert restarted.invoke("GET", "/server/cloud/job", {}) == result
                assert restarted.snapshot()["status"]["print_stats"]["state"] == "paused"
                assert not restarted.cloud.busy()
                print("Verified remote job reconnection without restarting or resuming", flush=True)


def reporting_check(work, uid="native"):
    import json
    from types import SimpleNamespace

    from .mqtt_report import receive, sample
    from .reporting import Session

    sent = []

    class Broker:
        def publish(self, topic, payload, *, qos, retain):
            sent.append((topic, json.loads(payload), qos, retain))
            return self

        def is_published(self):
            return True

    session = Session(Broker(), serial="example", version="sim", ver="test", clock=lambda: 100)
    session.connect(shard="test", user="viewer")
    packet = {
        "action": "focus.start",
        "expireAt": 110000,
        "objects": {"print_stats": ["state"], "temperature_sensor chamber_probe": ["temperature"]},
    }
    if uid != "native":
        packet["objects"] = {"objects": packet["objects"]}
        packet = {"event": "request", "serialNumber": "example", "data": packet}
    receive(
        session,
        "d/fixture",
        SimpleNamespace(topic="d/fixture", retain=False, payload=json.dumps(packet).encode()),
    )
    for now in (0, 1, 1.1):
        status = sample(work)
        assert "filename" not in status["status"]["print_stats"]
        session.observe(now, status, {"paused": ("jobState", "paused")}, bound=True)
    session.close()
    assert len(sent) == 4
    assert sent[1][0] == "u/viewer" and sent[1][1]["data"]["status"] == {
        "print_stats": {"state": "paused"},
        "temperature_sensor chamber_probe": {"temperature": 22.0},
    }
    assert sent[2][0] == "up/test" and sent[2][1]["data"]["job"]["uid"] == uid and sent[2][2] == 1
    assert sent[3] == ("up/test", {"server": "offline"}, 0, True)
    print("Verified focused temperatures and job identity", uid, flush=True)


def exercise(work, process, guarded):
    def wait(predicate, timeout=20):
        deadline = time.monotonic() + timeout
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
    if (work / "host-store").exists():
        from .host_store import Store
        from .slicer import Server

        library = work / "library"
        library.mkdir(mode=0o700)
        root = work / "releases"
        root.mkdir(mode=0o700)
        store = Store(root)
        old = "0.1.0-alpha.16"
        new = printing.BASE_VERSION
        for label, folder in ((old, Path("/previous")), (new, Path("/zip"))):
            digest, name = (folder / "SHA256SUMS").read_text().split()
            assert name == f"plus4-host-{label}-arm64.zip"
            store.prepare(label, folder / name, digest, initial=label == old)
        with Server(
            work,
            "1" * 64,
            port=0,
            control=True,
            library=library,
            host_store=root,
            panel_updates=True,
        ) as server:
            server.refresh_panel()
            session = accessories.panel_session()
            assert panel_cycle(work, session, 3)["page"] == 3
            assert (
                f't6.txt="{old}"'.encode() + b"\xff" * 3
                in panel_cycle(work, session, 3, 37, 32)["frames"]
            )
            assert panel_cycle(work, session, 32, 6, 66)["page"] == 66
            assert (
                f't7.txt="Install {new}?"'.encode() + b"\xff" * 3
                in panel_cycle(work, session, 66)["frames"]
            )
            panel_cycle(work, session, 66, 6)
            wait(lambda: server.panel_response, timeout=90)
            assert server.panel_response[1] == "accepted", server.panel_response
            assert store.inventory()["system"]["version"] == new
            assert not api(work, "plus4/ownership", action="inspect")["sealed"]
            print(f"Verified offline panel installation from alpha.16 to {new}", flush=True)
        result = slicer_request(
            work,
            "/server/jsonrpc",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "machine.update.recover",
                "params": {"name": "system"},
            },
            host_store=root,
        )
        assert result["result"] == "ok", result
        assert store.inventory()["system"]["version"] == old
        assert not api(work, "plus4/ownership", action="inspect")["sealed"]
        print("Verified JSON-RPC recovery to alpha.16 after bridge restart", flush=True)
        return
    if (work / "panel-updates").exists():
        from json import dumps
        from unittest.mock import patch

        from . import slicer

        library = work / "library"
        library.mkdir(mode=0o700)
        path = work / "versions.json"
        row = {"version": "1.0", "remote_version": "1.1", "rollback_version": None}
        path.write_text(dumps({"system": row}))
        path.chmod(0o600)
        installed = []

        def installer(*args, **options):
            assert args[0] == "--user" and args[-1] == "plus4-update-system.service"
            if args[1] == "show":
                return "LoadState=loaded\nType=oneshot\nActiveState=inactive\nRemainAfterExit=no\n"
            assert args[1] == "start" and options == {"timeout": 180}
            assert api(work, "plus4/ownership", action="inspect")["sealed"]
            installed.append(row["remote_version"])
            row.update(version="1.1", rollback_version="1.0")
            path.write_text(dumps({"system": row}))

        bridge = slicer.Server(
            work,
            "b" * 64,
            port=0,
            library=library,
            control=True,
            update_state=path,
            panel_updates=True,
        )
        with patch.object(slicer, "systemctl", installer), bridge as server:
            session = accessories.panel_session()
            server.refresh_panel()
            assert panel_cycle(work, session, 3)["page"] == 3
            assert panel_cycle(work, session, 3, 37, 32)["page"] == 32
            assert panel_cycle(work, session, 32, 6, 66)["page"] == 66
            assert b"vis b6,1\xff\xff\xff" in panel_cycle(work, session, 66)["frames"]
            assert panel_cycle(work, session, 66, 6)["page"] == 66
            wait(lambda: server.panel_response)
            assert server.panel_response[1] == "accepted", server.panel_response
            server.refresh_panel()
            assert b't8.txt="Installed"\xff\xff\xff' in panel_cycle(work, session, 66)["frames"]
            assert b't6.txt="1.1"\xff\xff\xff' in panel_cycle(work, session, 66, 7, 32)["frames"]
            assert installed == ["1.1"]
            assert api(work, "plus4/ownership", action="inspect") == {
                "profile": SHA,
                "idle": True,
                "sealed": False,
            }
            print(
                "Verified panel update reservation and release with simulated installer", flush=True
            )
        return
    if (work / "panel-accounts").exists():
        from .slicer import Server

        library = work / "library"
        library.mkdir(mode=0o700)
        session = accessories.panel_session()
        assert panel_cycle(work, session, 3)["page"] == 3
        with Server(
            work,
            "b" * 64,
            port=0,
            library=library,
            control=True,
            accounts=True,
            panel_accounts=True,
            panel_network=True,
            network_interfaces=["eth0"],
        ) as server:
            server.host.system_info = lambda: {"system_info": {"network": {}}}
            server.refresh_panel()

            def press(page, widget, destination):
                assert panel_cycle(work, session, page, widget, destination)["page"] == destination

            press(3, 1, 62)
            press(62, 20, 88)
            press(88, 8, 89)
            press(89, 12, 90)
            for field, value in ((8, b"bench"), (9, b"sample bench password")):
                press(90, field, 92)
                report = panel_cycle(
                    work, session, 92, destination=90, keyboard=bytes([112, 90, field]) + value
                )
                assert report["page"] == 90 and "sample bench password" not in str(report)
            assert panel_cycle(work, session, 90, 7)["page"] == 90
            wait(lambda: server.panel_response)
            assert server.panel_response[1] == "accepted"
            server.refresh_panel()
            assert (
                b't0.txt="bench"\xff\xff\xff'
                in panel_cycle(work, session, 90, destination=89)["frames"]
            )
            press(89, 15, 62)
            press(62, 33, 3)
        with Server(work, "b" * 64, port=0, library=library, control=True, accounts=True) as server:
            login = server.accounts.request(
                "POST", "/access/login", {"username": "bench", "password": "sample bench password"}
            )
            assert server.accounts.identify(login["token"]) == "bench"
            assert api(work, "plus4/ownership", action="inspect")["idle"]
            print("Verified local touchscreen account after bridge restart", flush=True)
        return

    panel_restarts = (work / "panel-restarts").exists()
    dashboard_restarts = (work / "dashboard-restarts").exists()
    if panel_restarts or dashboard_restarts or (work / "client-restarts").exists():
        import http.client

        from .slicer import Server, wait_restart

        library = work / "library"
        library.mkdir(mode=0o700)
        expected = None
        ui = None
        if dashboard_restarts:
            import zipfile

            from .bridge_rpc import Session

            ui = work / "dashboard.zip"
            with zipfile.ZipFile(ui, "w") as archive:
                archive.writestr("index.html", "offline")
                archive.writestr("config.json", "{}")
        endpoints = ["printer/restart", "printer/firmware_restart", None]
        if not panel_restarts:
            endpoints.insert(0, "server/restart")
        for endpoint in endpoints:
            with Server(
                work,
                "e" * 64,
                control=True,
                port=0,
                library=library,
                client_restarts=not (panel_restarts or dashboard_restarts),
                dashboard_restarts=dashboard_restarts,
                dashboard_zip=ui,
                panel_restarts=panel_restarts,
                expected_instance=expected,
            ) as server:
                if not endpoint:
                    assert server.snapshot()["status"]["webhooks"]["state"] == "ready"
                    if panel_restarts:
                        session = accessories.panel_session()
                        assert panel_cycle(work, session, 3)["page"] == 3
                        print(
                            "Verified panel Klippy and firmware restarts and return Home",
                            flush=True,
                        )
                    else:
                        print(
                            "Verified cold bridge, Klippy and firmware restart sequence", flush=True
                        )
                    return
                thread = threading.Thread(target=server.serve_forever, args=(0.02,))
                thread.start()
                conn = http.client.HTTPConnection(*server.server_address, timeout=10)
                try:
                    if panel_restarts:
                        session = accessories.panel_session()
                        server.refresh_panel()
                        assert panel_cycle(work, session, 3)["page"] == 3
                        assert panel_cycle(work, session, 3, 37, 29)["page"] == 29
                        button = 7 if endpoint == "printer/restart" else 8
                        assert panel_cycle(work, session, 29, button)["page"] == 29
                        wait(lambda: server.panel_response)
                        assert server.panel_response[1] == "accepted", server.panel_response
                        assert server.restarting[2] == endpoint.split("/")[1]
                    elif dashboard_restarts:
                        session = Session(server, live=True, dashboard_login=True)
                        if endpoint == "printer/restart":
                            result = session.call(
                                "machine.services.restart", {"service": "klipper"}
                            )
                        else:
                            result = session.call(endpoint.replace("/", "."), {})
                        assert result == "ok"
                    else:
                        conn.request(
                            "POST",
                            "/" + endpoint,
                            b"{}",
                            {"X-Api-Key": "e" * 64, "Content-Type": "application/json"},
                        )
                        response = conn.getresponse()
                        body = response.read()
                        assert response.status == 200, (endpoint, body)
                    thread.join(3)
                    assert not thread.is_alive()
                finally:
                    conn.close()
                    server.shutdown()
                    thread.join()
            expected = wait_restart(work, *server.restarting)
            assert (server.instance == expected) == endpoint.startswith("server/")

    def panel_recovery(record, directory):
        session = accessories.panel_session()
        assert panel_cycle(work, session, 3)["page"] == 3
        assert panel_cycle(work, session, 3, destination=56)["page"] == 56
        assert panel_cycle(work, session, 56, 2)["page"] == 56
        discard = (work / "power-loss-discard").exists()
        assert panel_cycle(work, session, 56, int(discard), 3)["page"] == 3
        assert status()["extruder"]["target"] == 0
        if discard:
            wait(lambda: not (directory / (SHA + ".plr.json")).exists())
            assert printctl.recovery(work, "power-loss-status")["state"] == "empty"
            assert panel_cycle(work, session, 3)["page"] == 3
            print("Verified panel discard of interrupted job", flush=True)
            return
        assert printctl.recovery(work, "power-loss-status")["record"] == record
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                printctl.recovery, work, "power-loss-permit", record["checkpoint"], directory
            )
            wait(
                lambda: (
                    future.done()
                    or api(work, "objects/query", objects={"plus4_recovery": None})["status"][
                        "plus4_recovery"
                    ].get("permit")
                )
            )
            if future.done():
                raise AssertionError(future.result())
            try:
                printctl.recovery(work, "power-loss-resume", record["checkpoint"], directory)
            except RuntimeError:
                assert printctl.recovery(work, "power-loss-status")["record"] == record
            else:
                raise AssertionError("Concurrent recovery bypassed operator wait")
            assert panel_cycle(work, session, 3, destination=56)["page"] == 56
            assert status()["extruder"]["target"] == 0
            if (work / "power-loss-panel-path").exists():
                (work / "crossing").touch()
                try:
                    future.result(timeout=5)
                except RuntimeError:
                    assert panel_cycle(work, session, 56, 0, 3)["page"] == 3
                    assert printctl.recovery(work, "power-loss-status")["record"] == record
                    assert status()["extruder"]["target"] == 0
                    print("Verified panel refusal after transient path crossing", flush=True)
                    return
                raise AssertionError("Missed transient filament path crossing")
            assert panel_cycle(work, session, 56, 0, 3)["page"] == 3
            result = future.result(timeout=90)
            print("Verified panel release of interrupted job", flush=True)
            return result

    if (work / "box-recovery").exists():

        def inspect_box():
            return printctl.recovery(work, "power-loss-status")

        def paused_at_boundary():
            data = status()
            colour = data["plus4_handover"]["colour"]
            assert colour["phase"] != "fault", colour
            return (
                data["print_stats"]["state"] == "paused"
                and colour["phase"] == "printing"
                and data["toolhead"]["position"][0] == 22
            )

        directory = work / "box-preferences"
        time.sleep(2.2)
        if not (work / "rebooted").exists():
            printctl.operate(work, "start-auto", work / "test.gcode")
            wait(paused_at_boundary, 90)
            wait(lambda: inspect_box()["offset"] and (directory / (SHA + ".runs")).exists())
            return
        info = inspect_box()
        record = info["record"]
        spare = (work / "power-loss-spare").exists()
        lane = "slot2" if spare else "slot1"
        assert (
            record and record["box"]["tool"] == "T1" and record["box"]["mapping"]["T1"] == lane
        ), info
        assert record["hotend"] == 215 and record["xyz"] == [21, 20, 1.5], record
        try:
            if (work / "power-loss-panel-box").exists():
                result = panel_recovery(record, directory)
            else:
                result = printctl.recovery(
                    work, "power-loss-resume", record["checkpoint"], directory
                )
        except RuntimeError:
            if not (work / "power-loss-box-missing").exists():
                raise
            assert inspect_box()["record"] == record and status()["extruder"]["target"] == 0
            print("Verified Box recovery refused changed inventory", flush=True)
            return
        assert result == {"accepted": "resume"} and not inspect_box()["record"]
        wait(paused_at_boundary, 90)
        data = status()
        pos = data["toolhead"]["position"]
        assert data["extruder"]["target"] == 215 and data["plus4_box_guard"]["slot"] == lane, data[
            "plus4_box_guard"
        ]
        # Engagement, T1 purge, then just the unprinted extrusion increment.
        assert pos[:3] == [22, 20, 1.5] and abs(pos[3] - (0.5 + 1.5 + 0.05)) < 1e-5, pos
        printctl.operate(work, "resume")
        wait(lambda: status()["print_stats"]["state"] == "complete", 90)
        data = status()
        assert data["toolhead"]["position"][0] == 24 and data["extruder"]["target"] == 0
        assert data["plus4_handover"]["colour"]["changes"] == 1 and not inspect_box()["record"]
        print("Verified Box recovery on", lane, flush=True)
        return
    if (work / "power-loss").exists():

        def inspect():
            return printctl.recovery(work, "power-loss-status")

        directory = work / "box-preferences"
        if (work / "power-loss-lane").exists():
            time.sleep(2.3)
            if (work / "rebooted").exists():
                record = inspect()["record"]
                assert record["lane"] == "slot0"
                try:
                    printctl.recovery(work, "power-loss-resume", record["checkpoint"], directory)
                except RuntimeError:
                    assert inspect()["record"] == record and status()["extruder"]["target"] == 0
                else:
                    raise AssertionError("Unarmed recovery admitted")
            printctl.operate(work, "confirm-loaded")
        if not (work / "rebooted").exists():
            printctl.operate(work, "start", work / "test.gcode")
            wait(lambda: status()["print_stats"]["state"] == "paused")
            wait(lambda: inspect()["offset"] and (directory / (SHA + ".runs")).exists())
            if (work / "exclude-before-loss").exists():
                api(work, "gcode/script", script="EXCLUDE_OBJECT NAME=PART")
                wait(
                    lambda: (
                        inspect()["state"] == "empty"
                        and not (directory / (SHA + ".plr.json")).exists()
                    )
                )
            return
        info = inspect()
        if (work / "exclude-before-loss").exists():
            assert info["state"] == "empty" and not info["record"]
            assert status()["extruder"]["target"] == 0
            print("Verified exclusion invalidates recovery across restart", flush=True)
            return
        assert info["state"] == "available" and info["record"]["xyz"] == [25, 32, 3]
        assert info["record"]["fans"] == [120, 70, 0]
        token = info["record"]["checkpoint"]
        try:
            api(
                work,
                "plus4/power_loss",
                action="check",
                instance=info["instance"],
                filename=info["record"]["source"],
                checkpoint=token,
                sample=0.0,
                print_time=0.0,
            )
        except RuntimeError:
            assert inspect()["state"] == "available" and status()["extruder"]["target"] == 0
        else:
            raise AssertionError("Admitted stale recovery")
        if (work / "power-loss-discard").exists() or (work / "power-loss-panel-path").exists():
            panel_recovery(info["record"], directory)
            return
        if (work / "power-loss-panel").exists() or (work / "power-loss-panel-lane").exists():
            result = panel_recovery(info["record"], directory)
        else:
            result = printctl.recovery(work, "power-loss-resume", token, directory)
        assert result == {"accepted": "resume"}
        wait(lambda: status()["print_stats"]["state"] == "paused")
        assert not (directory / (SHA + ".plr.json")).exists()
        assert not inspect()["record"]

        def fans_restored():
            fans = api(
                work,
                "objects/query",
                objects={
                    name: ["speed"]
                    for name in (
                        "fan",
                        "fan_generic auxiliary_cooling_fan",
                        "fan_generic chamber_circulation_fan",
                    )
                },
            )["status"]
            return (
                abs(fans["fan"]["speed"] * 255 - 120) < 0.01
                and abs(fans["fan_generic auxiliary_cooling_fan"]["speed"] * 255 - 70) < 0.01
                and fans["fan_generic chamber_circulation_fan"]["speed"] == 0
            )

        wait(fans_restored, 6)
        parts = api(work, "objects/query", objects={"exclude_object": None})["status"][
            "exclude_object"
        ]
        assert parts["current_object"] == "PART" and parts["objects"][0]["name"] == "PART"
        pos = status()["toolhead"]["position"]
        assert pos[:3] == [26, 32, 3] and abs(pos[3] - 0.05) < 1e-6
        printctl.operate(work, "resume")
        wait(lambda: status()["print_stats"]["state"] == "complete")
        result = status()
        assert result["toolhead"]["position"][0] == 40
        assert result["heater_bed"]["target"] == result["extruder"]["target"] == 0
        assert inspect()["state"] == "empty"
        print(
            "Verified recovery after abrupt Klippy loss with no replay of prior extrusion",
            flush=True,
        )
        return
    if (work / "dashboard-tune").exists():
        printctl.operate(work, "start", work / "test.gcode")
        wait(
            lambda: (
                status()["print_stats"]["state"] == "printing"
                and status()["extruder"]["target"] == 205
            )
        )

        def parts():
            return slicer_request(work, "/printer/objects/query?exclude_object")["result"][
                "status"
            ]["exclude_object"]

        wait(lambda: len(parts()["objects"]) == 2)

        def speed():
            return api(work, "objects/query", objects={"gcode_move": ["speed_factor"]})["status"][
                "gcode_move"
            ]["speed_factor"]

        session = accessories.panel_session()
        assert speed() == 1
        assert b"b13.picc=303\xff\xff\xff" in panel_cycle(work, session, 17)["frames"]
        attempt = panel_cycle(work, session, 17, 13)
        assert attempt["action"] == "quiet" and speed() == 0.5, attempt
        assert b"b13.picc=304\xff\xff\xff" in panel_cycle(work, session, 17)["frames"]
        time.sleep(1.1)
        assert panel_cycle(work, session, 17)["action"] is None
        time.sleep(1.0)
        assert panel_cycle(work, session, 17, 13)["action"] == "quiet" and speed() == 1
        print("Verified paired Quiet reduced and restored active SD speed", flush=True)
        for widget, value, field in ((3, 78, "speed_factor"), (2, 94, "extrude_factor")):
            time.sleep(1.05)
            panel_cycle(work, session, 17)
            assert panel_cycle(work, session, 17, widget, 18)["page"] == 18
            time.sleep(1.05)
            attempt = panel_cycle(work, session, 18, destination=17, setting=(widget, value))
            assert attempt["action"] == ("speed.percent" if widget == 3 else "flow.percent"), (
                attempt
            )
            factor = api(work, "objects/query", objects={"gcode_move": [field]})["status"][
                "gcode_move"
            ][field]
            assert abs(factor - value / 100) < 0.00001
        print("Verified page 18 keyboard speed and flow with the active SD job", flush=True)
        for script in (
            "EXCLUDE_OBJECT NAME=LID.STL_1",
            "M220 S95",
            "M221 S98",
            "M106 S179",
            "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=210",
        ):
            reply = slicer_request(work, "/printer/gcode/script", {"script": script})
            assert reply["result"] == "ok", reply
        report = api(
            work,
            "objects/query",
            objects=dict.fromkeys(["gcode_move", "fan", "extruder", "print_stats"]),
        )["status"]
        assert report["print_stats"]["state"] == "printing"
        assert status()["print_stats_manager"]["main_status"] == "printing"
        assert abs(report["gcode_move"]["speed_factor"] - 0.95) < 0.001
        assert abs(report["gcode_move"]["extrude_factor"] - 0.98) < 0.001
        assert abs(report["fan"]["speed"] - 179 / 255) < 0.01
        assert report["extruder"]["target"] == 210
        assert parts()["excluded_objects"] == ["LID.STL_1"]
        wait(lambda: status()["print_stats"]["state"] == "complete")
        assert (work / "excluded").is_file()
        assert status()["toolhead"]["position"][0] == 24
        print("Verified dashboard object exclusion and return to the remaining part", flush=True)
        assert status()["extruder"]["target"] == 0
        print(
            "Verified dashboard tuning during buffered SD dispatch through job completion",
            flush=True,
        )
        return
    if (work / "box-air").exists():
        from . import mqtt_report, reporting

        def environment():
            return status()["plus4_handover"]["box_environment"]

        session = reporting.Session(None, serial="example", version="sim", ver="test")
        probe = "temperature_sensor heater_temp_a_box1"
        fields = reporting.selection({probe: [], "aht10 box1": ["humidity"]})

        def query():
            return session.snapshot(mqtt_report.sample(work), fields)

        wait(lambda: all(v == "ok" for v in environment()["sensors"].values()))
        time.sleep(2.1)
        assert environment()["air_test"]
        first = query()
        assert abs(first[probe]["temperature"] - 22) < 0.1, first
        assert 0 <= first["aht10 box1"]["humidity"] <= 100, first
        for name in ("a", "b", "board"):
            wait(lambda: not environment()["cooldown"])
            assert printctl.operate(work, "box-fan-" + name) == {"queued": name.upper()}
            assert environment()["last_fan"] == name.upper()
        (work / "hold-probes").touch()
        wait(lambda: not environment()["cooldown"])
        assert environment()["sensors"] == {"air": "ok", "a": "stale", "b": "stale"}
        readings = api(
            work, "objects/query", objects={"temperature_sensor heater_temp_a_box1": None}
        )
        assert readings["status"]["temperature_sensor heater_temp_a_box1"]["temperature"] is None
        assert query() == {probe: {"temperature": None}, "aht10 box1": first["aht10 box1"]}
        try:
            printctl.operate(work, "box-fan-a")
        except RuntimeError as e:
            assert "Klippy rejected" in str(e)
        else:
            raise AssertionError("Accepted stale thermistors")
        (work / "hold-probes").unlink()
        wait(lambda: query() == first)
        print("Verified retained fan checks and stale sensor rejection", flush=True)
        print("Verified MQTT sample loss and recovery with independent air readings", flush=True)
        return
    if (work / "dashboard-level").exists():
        from . import bridge_rpc, slicer

        def idle():
            return api(work, "plus4/ownership", action="inspect")["idle"]

        with slicer.Server(
            work, "b" * 64, control=True, port=0, manual_controls=True, dashboard_levelling=True
        ) as bridge:
            client = bridge_rpc.Session(bridge, live=True)

            def script(command):
                return client.respond(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "printer.gcode.script",
                        "params": {"script": command},
                    }
                )

            assert script("G28")["result"] == "ok"
            wait(idle)
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(script, "BED_MESH_CALIBRATE")
                wait(lambda: task.done() or (work / "first-probe").exists())
                assert not task.done(), task.result()
                assert status()["print_stats_manager"]["main_status"] == "meshing"
                assert client.call("printer.breakmacro", {}) == "ok"
                (work / "release-probe").touch()
                assert "error" in task.result(timeout=15)
            wait(idle)
            assert status()["bed_mesh"]["mesh_matrix"] == [[]]
            assert status()["plus4_handover"]["preparation"]["phase"] == "fault"
            print("Verified dashboard probe interruption", flush=True)
            assert script("Z_TILT_ADJUST")["result"] == "ok"
            wait(idle)
            assert status()["z_tilt"]["applied"] and status()["toolhead"]["homed_axes"] == "xyz"
            assert script("BED_MESH_CALIBRATE")["result"] == "ok"
            wait(idle)
            mesh = client.call("printer.objects.query", {"objects": {"bed_mesh": None}})["status"][
                "bed_mesh"
            ]
            assert len(mesh["probed_matrix"]) == 9 and len(mesh["mesh_matrix"]) == 25
            assert script('BED_MESH_PROFILE SAVE="Plate A"')["result"] == "ok"
            assert script("BED_MESH_CLEAR")["result"] == "ok"
            assert status()["bed_mesh"]["mesh_matrix"] == [[]]
            assert script('BED_MESH_PROFILE LOAD="Plate A"')["result"] == "ok"
            restored = status()["bed_mesh"]
            assert restored["profile_name"] == "Plate A"
            assert restored["probed_matrix"] == mesh["probed_matrix"]
            assert restored["mesh_matrix"] == mesh["mesh_matrix"]
            assert script("BED_MESH_CLEAR")["result"] == "ok"
            assert script('BED_MESH_PROFILE REMOVE="Plate A"')["result"] == "ok"
            assert "Plate A" not in status()["bed_mesh"]["profiles"]
            assert "error" in script('BED_MESH_PROFILE LOAD="Plate A"')
            print("Verified dashboard session mesh profiles", flush=True)
            wait(idle)
            final = status()
            assert final["bed_mesh"]["mesh_matrix"] == [[]]
            assert final["virtual_sdcard"]["file_path"] is None
            assert final["extruder"]["target"] == final["heater_bed"]["target"] == 0
            print("Verified dashboard Z tilt, mesh, query and clear", flush=True)
        return
    if (work / "dashboard-manual").exists():

        def gesture(script):
            reply = slicer_request(work, "/printer/gcode/script", {"script": script})
            assert reply["result"] == "ok", reply

        def view():
            return api(
                work,
                "objects/query",
                objects=dict.fromkeys(
                    [
                        "toolhead",
                        "gcode_move",
                        "idle_timeout",
                        "fan",
                        "fan_generic auxiliary_cooling_fan",
                        "fan_generic chamber_circulation_fan",
                        "output_pin caselight",
                    ]
                ),
            )["status"]

        def ready():
            return api(work, "plus4/ownership", action="inspect")["idle"]

        gesture("G28")
        wait(ready)
        assert view()["toolhead"]["homed_axes"] == "xyz"
        print("Verified dashboard cold home", flush=True)
        switches = slicer_request(work, "/printer/query_endstops/status")["result"]
        assert set(switches) == {"stepper_x", "stepper_y", "stepper_z"}
        assert switches == api(work, "query_endstops/status")
        gesture("M119")
        last = api(work, "objects/query", objects={"query_endstops": ["last_query"]})
        assert last["status"]["query_endstops"]["last_query"] == {
            name: value == "TRIGGERED" for name, value in switches.items()
        }
        print("Verified dashboard native endstops", switches, flush=True)
        gesture("G90\nG1 X12 F7800")
        wait(ready)
        assert view()["toolhead"]["position"][0] == 12
        home_y = view()["toolhead"]["position"][1]
        gesture("G91\nG1 Y1 F7800\nG90")
        wait(ready)
        assert view()["toolhead"]["position"][1] == home_y + 1
        print("Verified dashboard absolute and relative jog", flush=True)
        gesture("SET_PIN PIN=caselight VALUE=1")
        gesture("SET_FAN_SPEED FAN=cooling_fan SPEED=0.70")
        gesture("SET_FAN_SPEED FAN=auxiliary_cooling_fan SPEED=0.5")
        gesture("SET_FAN_SPEED FAN=chamber_circulation_fan SPEED=1")
        wait(lambda: view()["output_pin caselight"]["value"] == 1)
        wait(lambda: view()["fan_generic chamber_circulation_fan"]["speed"] == 1)
        assert abs(view()["fan"]["speed"] - 178 / 255) < 0.01
        studio = slicer_request(
            work, "/printer/objects/query?fan_generic%20cooling_fan=speed&fan=speed"
        )
        fan = studio["result"]["status"]
        assert fan["fan"] == fan["fan_generic cooling_fan"]
        api(
            work,
            "gcode/script",
            script="SET_PRINT_MAIN_STATUS MAIN_STATUS=homing SUB_STATUS=Homing\nPUSH_PRINT_STATUS\nSET_PRINT_MAIN_STATUS MAIN_STATUS=meshing SUB_STATUS=Probing",
        )
        labels = status()["print_stats_manager"]
        assert labels["main_status_stack"] == ["homing"] and labels["sub_status"] == "Probing"
        api(
            work,
            "gcode/script",
            script="SET_PRINT_SUB_STATUS SUB_STATUS=First\nSET_PRINT_SUB_STATUS SUB_STATUS=First\nSET_PRINT_SUB_STATUS SUB_STATUS=Second",
        )
        progress = slicer_request(
            work, "/printer/objects/query?print_stats_manager=current_step,sub_status"
        )
        assert progress["result"]["status"]["print_stats_manager"] == {
            "current_step": 2,
            "sub_status": "Second",
        }
        api(work, "gcode/script", script="POP_PRINT_STATUS")
        labels = status()["print_stats_manager"]
        assert labels["main_status"] == "homing" and labels["sub_status"] == "Second"
        assert labels["current_step"] == 0
        api(work, "gcode/script", script="SET_PRINT_MAIN_STATUS MAIN_STATUS=ready")
        print("Verified QIDIStudio part fan and macro status stack", flush=True)
        assert abs(view()["fan_generic auxiliary_cooling_fan"]["speed"] - 0.5) < 0.01
        for pin in (0, 2, 3):
            gesture(f"M107 P{pin}")
        assert slicer_request(work, "/machine/device_power/device?device=caselight")["result"] == {
            "caselight": "on"
        }
        assert slicer_request(work, "/machine/device_power/off", {"caselight": None})["result"] == {
            "caselight": "off"
        }
        assert view()["output_pin caselight"]["value"] == 0
        print("Verified dashboard outputs", flush=True)
        for heater, target in (("extruder", 205), ("heater_bed", 60), ("chamber", 42)):
            gesture(f"SET_HEATER_TEMPERATURE HEATER={heater} TARGET={target}")
        heated = status()
        assert heated["extruder"]["target"] == 205 and heated["heater_bed"]["target"] == 60
        assert heated["heater_generic chamber"]["target"] == 42
        print("Verified dashboard PID heater targets", flush=True)
        wait(lambda: view()["idle_timeout"]["state"] == "Ready")
        before = view()["gcode_move"]
        gesture("M83\nG1 E10 F300")
        wait(lambda: view()["idle_timeout"]["state"] == "Ready")
        after = view()["gcode_move"]
        assert after["position"][3] == before["position"][3] + 10
        for field in (
            "absolute_coordinates",
            "absolute_extrude",
            "speed_factor",
            "extrude_factor",
            "gcode_position",
        ):
            assert after[field] == before[field], (field, before, after)
        gesture("G91\nG1 E-10 F300\nG90")
        wait(lambda: view()["idle_timeout"]["state"] == "Ready")
        restored = view()["gcode_move"]
        for field in (
            "absolute_coordinates",
            "absolute_extrude",
            "speed_factor",
            "extrude_factor",
            "gcode_position",
        ):
            assert restored[field] == before[field]
        print("Verified QIDIStudio relative retract and mode restoration", flush=True)
        gesture("TURN_OFF_HEATERS")
        wait(ready)
        assert view()["gcode_move"]["position"][3] == before["position"][3]
        print("Verified dashboard extrusion, retract, mode restoration and cooldown", flush=True)
        from .slicer import Server

        with Server(work, "c" * 64, port=0, control=True, panel_manual=True) as controls:
            session = accessories.panel_session()
            controls.refresh_panel()
            panel_cycle(work, session, 3)
            assert panel_cycle(work, session, 3, 34, 35)["page"] == 35

            def button(touch=None, setting=None):
                controls.refresh_panel()
                panel_cycle(work, session, 35)
                controls.panel_response = []
                if setting:
                    assert panel_cycle(work, session, 35, 3, 36)["page"] == 36
                    assert (
                        panel_cycle(work, session, 36, destination=35, setting=setting)["page"]
                        == 35
                    )
                else:
                    panel_cycle(work, session, 35, touch)
                wait(lambda: bool(controls.panel_response))
                assert controls.panel_response[1] == "accepted", (
                    touch,
                    setting,
                    controls.panel_response,
                )

            button(10)
            wait(ready)
            base = view()["toolhead"]["position"][0]
            controls.refresh_panel()
            panel_cycle(work, session, 35)
            time.sleep(1.1)
            assert b"b6.picc=115\xff\xff\xff" in panel_cycle(work, session, 35, 6)["frames"]
            time.sleep(1.0)
            button(17)
            wait(ready)
            assert view()["toolhead"]["position"][0] == base + 1
            print("Verified page 35 cold home and selected jog", flush=True)
            for widget, target, heater in (
                (0, 205, "extruder"),
                (1, 55, "heater_bed"),
                (2, 45, "heater_generic chamber"),
            ):
                time.sleep(2.05)
                button(setting=(widget, target))
                assert status()[heater]["target"] == target
            wait(lambda: view()["idle_timeout"]["state"] == "Ready")
            print("Verified page 36 keypad PID heater targets", flush=True)
            controls.refresh_panel()
            panel_cycle(work, session, 35)
            time.sleep(1.1)
            panel_cycle(work, session, 35, 7)
            time.sleep(1.0)
            before = view()["gcode_move"]["position"][3]
            button(21)
            wait(lambda: view()["idle_timeout"]["state"] == "Ready")
            assert view()["gcode_move"]["position"][3] == before + 10
            print("Verified page 35 external extrusion", flush=True)
            gesture("TURN_OFF_HEATERS")
            wait(ready)
            time.sleep(2.05)
            button(11)
            wait(ready)
            assert view()["toolhead"]["homed_axes"] == ""
            print("Verified page 35 motor release clears homing", flush=True)
            from .manual import PANEL_FANS

            def speeds():
                state = view()
                return [state[name]["speed"] for name in PANEL_FANS]

            wait(lambda: speeds() == [0, 0, 0])
            controls.refresh_panel()
            panel_cycle(work, session, 35)
            assert panel_cycle(work, session, 35, 22, 58)["page"] == 58
            for widget in (6, 7, 8):
                for turn_on in (True, False):
                    time.sleep(2.05)
                    controls.refresh_panel()
                    frames = panel_cycle(work, session, 58)["frames"]
                    assert (
                        f"h{widget - 6}.val={0 if turn_on else 100}".encode() + b"\xff" * 3
                        in frames
                    )
                    controls.panel_response = []
                    if turn_on:
                        panel_cycle(work, session, 58, widget)
                    else:
                        panel_cycle(work, session, 58, setting=(widget + 16, 0))
                    wait(lambda: bool(controls.panel_response))
                    assert controls.panel_response[1] == "accepted", controls.panel_response
                    expected = [int(turn_on and i == widget) for i in (6, 7, 8)]
                    wait(lambda expected=expected: speeds() == expected)
            assert panel_cycle(work, session, 58, 22, 35)["page"] == 35
            print("Verified page 58 independent fan switches and slider stops", flush=True)
        return

    def panel_prepare(bridge, cancel=False):
        source = work / "test.gcode"
        if bridge.job_mapping:
            source = work / "reversed.gcode"
            source.write_bytes(
                b"; filament_type = PLA;PLA\n; filament_colour = #FF1100;#103ABC\n"
                + reversed_plate((work / "test.gcode").read_bytes())
            )
            assert (
                bridge.invoke(
                    "POST",
                    "/printer/gcode/script",
                    {
                        "script": "UPDATE_FILAMENT_INFORMATION SLOT=1 VENDOR=Example FILAMENT=PLA COLOR=FF1101"
                    },
                )
                == "ok"
            )
        plates = (work / "panel-plates").exists()
        if plates:
            import zipfile

            with tempfile.TemporaryDirectory(dir=work) as tmp:
                path = Path(tmp) / "Level.3mf"
                with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                    archive.write(work / "test.gcode", "Metadata/plate_1.gcode")
                    archive.write(source, "Metadata/plate_12.gcode")
                bridge.prepare_upload(bridge.library, path.name, path)
        else:
            bridge.prepare_upload(bridge.library, "Level.gcode", source)
        bridge.refresh_panel()
        session = accessories.panel_session()
        assert panel_cycle(work, session, 3)["page"] == 3
        assert panel_cycle(work, session, 3, 35, 4)["page"] == 4
        if plates:
            listing = panel_cycle(work, session, 4, 0)
            assert b't1.txt="Plate 12"\xff\xff\xff' in listing["frames"]
        assert panel_cycle(work, session, 4, 1 if plates else 0, 5)["page"] == 5
        on = panel_cycle(work, session, 5, 2)
        assert b"b2.picc=25\xff\xff\xff" in on["frames"]
        assert status()["virtual_sdcard"]["file_path"] is None
        if bridge.job_mapping:
            first = panel_cycle(work, session, 5, 1, 121)
            assert b't2.txt="1A"\xff\xff\xff' in first["frames"]
            assert b'b6.txt="PLA"\xff\xff\xff' in first["frames"]
            assert b"vis j0,1\xff\xff\xff" in first["frames"]
            assert b't22.txt="1B"\xff\xff\xff' in first["frames"], first
            assert b't23.txt="1A"\xff\xff\xff' in first["frames"]
            assert panel_cycle(work, session, 121, 11)["page"] == 121
            manual = panel_cycle(work, session, 121, 7)
            assert b't22.txt="1A"\xff\xff\xff' in manual["frames"]
            assert panel_cycle(work, session, 121, 11)["page"] == 121
            changed = panel_cycle(work, session, 121, 8)
            assert b't22.txt="1B"\xff\xff\xff' in changed["frames"]
            assert status()["virtual_sdcard"]["file_path"] is None
            assert panel_cycle(work, session, 121, 2, 5)["page"] == 5
            print("Verified panel colour suggestions and lane swaps before levelling", flush=True)
        else:
            assert panel_cycle(work, session, 5, 1)["page"] == 5
        if cancel:
            wait(
                lambda: (work / "first-probe").exists() or bridge.panel_response[1:] == ["declined"]
            )
            assert bridge.panel_response[1:] == ["preparing"], bridge.panel_response
            bridge.refresh_panel()
            progress = panel_cycle(work, session, 5)
            label = b"P12 / Probing" if plates else b"Probing"
            assert b't2.txt="' + label + b'"\xff\xff\xff' in progress["frames"], progress
            assert not api(work, "plus4/ownership", action="seal")["sealed"]
            assert bridge.invoke("POST", "/printer/print/cancel", {}) == "ok"
            (work / "release-probe").touch()
        wait(lambda: bridge.panel_response and bridge.panel_response[1] != "preparing", 40)
        assert bridge.panel_response[1] == ("declined" if cancel else "accepted"), (
            bridge.panel_response
        )
        print("Verified panel levelling", "cancel" if cancel else "start", flush=True)

    def adjust(cancel, temperature=0):
        with PanelBridge(
            work, "b" * 64, control=True, port=0, panel_adjust=True, levelling_bed=temperature
        ) as bridge:
            assert not bridge.panel_start and not bridge.panel_manual
            bridge.refresh_panel()
            session = accessories.panel_session()
            panel_cycle(work, session, 3)
            assert panel_cycle(work, session, 3, 36, 95)["page"] == 95
            review = panel_cycle(work, session, 95, 1, 14)
            assert (
                review["page"] == 14
                and f"n0.val={temperature}".encode() + bytes([255]) * 3 in review["frames"]
            ), review
            if temperature and not cancel:
                assert panel_cycle(work, session, 14, 0, 16)["page"] == 16
                assert panel_cycle(work, session, 16, destination=15, setting=(4, 55))["page"] == 15
            else:
                assert panel_cycle(work, session, 14, 3, 15)["page"] == 15
            if temperature:
                target = temperature if cancel else 55
                wait(
                    lambda: (
                        status()["heater_bed"]["target"] == target
                        or bridge.panel_response[1:] == ["declined"]
                    )
                )
                hot = status()
                assert hot["heater_bed"]["target"] == target, hot["plus4_handover"]
                assert hot["toolhead"]["homed_axes"] == ""
                assert hot["print_stats_manager"]["main_status"] == "bed_heating"
                bridge.refresh_panel()
                if cancel:
                    panel_cycle(work, session, 15, 6)
                else:
                    panel_cycle(work, session, 15)
                    (work / "settle-bed").touch()
                    wait(
                        lambda: (
                            (work / "first-probe").exists()
                            or bridge.panel_response[1:] == ["declined"]
                        )
                    )
                    assert status()["heater_bed"]["target"] == target
                    (work / "release-probe").touch()
            elif cancel:
                wait(
                    lambda: (
                        (work / "first-probe").exists() or bridge.panel_response[1:] == ["declined"]
                    )
                )
                assert bridge.panel_response[1:] == ["preparing"], bridge.panel_response
                bridge.refresh_panel()
                pending = panel_cycle(work, session, 15, 6)
                assert b"q1.picc=62" + bytes([255]) * 3 in pending["frames"], pending
                (work / "release-probe").touch()
            wait(lambda: bridge.panel_response and bridge.panel_response[1] != "preparing", 40)
            assert bridge.panel_response[1] == ("declined" if cancel else "accepted"), (
                bridge.panel_response
            )
            bridge.refresh_panel()
            end = 95 if cancel else 61
            assert panel_cycle(work, session, 15, destination=end)["page"] == end
            if not cancel:
                assert panel_cycle(work, session, 61, 3, 95)["page"] == 95
            assert status()["virtual_sdcard"]["file_path"] is None
            if temperature:
                finished = status()
                assert finished["heater_bed"]["target"] == 0
                if cancel:
                    assert finished["toolhead"]["homed_axes"] == ""
                else:
                    assert len(finished["bed_mesh"]["mesh_matrix"]) == 25
                print(
                    "Verified standalone heated mesh", "abort" if cancel else "complete", flush=True
                )
            print("Verified standalone panel mesh", "abort" if cancel else "complete", flush=True)

    panel_adjust = (work / "panel-adjust").exists()
    panel_level = (work / "panel-level").exists()
    if panel_level:
        from .slicer import Server as PanelBridge
    if (work / "panel-heated").exists():
        adjust(True, 60)
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        adjust(False, 60)
        return
    if (work / "prepare").exists():
        presets = work / "example-materials.json"
        presets.write_text(
            '{"Example PLA":{"type":"PLA","filament_id":"PLA01","filament_vendor":"Example",'
            '"nozzle_temperature":[190,220],"box_temperature_range_low":["0"],'
            '"box_temperature_range_high":["40"]}}',
            encoding="ascii",
        )
        action = "prepare-auto" if guarded else "prepare-start"
        if guarded:
            time.sleep(2.5)
        assert status()["toolhead"]["homed_axes"] == ""
        invalid = work / "unmapped.gcode"
        invalid.write_bytes(b"PRINT_START BED=50 HOTEND=205\nT3\nPRINT_END\n")
        try:
            printctl.operate(work, action, invalid)
        except RuntimeError as error:
            assert "Klippy rejected" in str(error)
        else:
            raise AssertionError("Unmapped tool accepted")
        refused = status()
        assert refused["plus4_handover"]["preparation"]["step"] == "preflight"
        assert refused["toolhead"]["homed_axes"] == ""
        assert refused["virtual_sdcard"]["file_path"] is None
        print("Verified cold rejection of unmapped tool before homing", flush=True)
        if panel_adjust:
            adjust(True)
        elif panel_level:
            with PanelBridge(
                work, "b" * 64, control=True, port=0, panel_start=True, panel_levelling=True
            ) as bridge:
                panel_prepare(bridge, cancel=True)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(printctl.operate, work, action, work / "test.gcode")
                wait(lambda: (work / "first-probe").exists())
                assert status()["print_stats_manager"]["main_status"] == "meshing"
                assert not api(work, "plus4/ownership", action="seal")["sealed"]
                assert printctl.operate(work, "abort-prepare") == {
                    "phase": "stopping",
                    "step": "mesh",
                }
                (work / "release-probe").touch()
                try:
                    task.result()
                except RuntimeError as error:
                    assert "Klippy rejected" in str(error)
                else:
                    raise AssertionError("Preparation continued after cancellation")
        stopped = status()
        assert stopped["plus4_handover"]["preparation"] == {"phase": "fault", "step": "mesh"}
        if panel_adjust:
            assert stopped["plus4_handover"]["preparation_fault_id"]
            alert = accessories.panel_session()
            panel_cycle(work, alert, 3)
            shown = panel_cycle(work, alert, 3, None, 44)
            assert b't0.txt="Bed mesh stopped"\xff\xff\xff' in shown["frames"], shown
            assert panel_cycle(work, alert, 44, 0, 3)["page"] == 3
            print("Verified interrupted mesh notice on the paired panel", flush=True)
        assert stopped["bed_mesh"]["mesh_matrix"] == [[]]
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        assert stopped["virtual_sdcard"]["file_path"] is None
        assert stopped["extruder"]["target"] == stopped["heater_bed"]["target"] == 0
        print("Verified cold probe cancellation and cleared mesh", flush=True)
        if panel_adjust:
            adjust(False)
        else:
            assert printctl.operate(work, "prepare")["phase"] == "complete"
        prepared = status()
        assert prepared["plus4_handover"]["preparation_fault_id"] is None
        assert prepared["z_tilt"]["applied"] and prepared["toolhead"]["homed_axes"] == "xyz"
        assert len(prepared["bed_mesh"]["probed_matrix"]) == 9
        assert len(prepared["bed_mesh"]["mesh_matrix"]) == 25
        assert prepared["heater_bed"]["target"] == prepared["extruder"]["target"] == 0
        assert prepared["virtual_sdcard"]["file_path"] is None
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        print("Verified cold setup, Z adjustment and full mesh from synthetic triggers", flush=True)
        # Consume the first calibration's console output before another 81
        # probe messages. The replay has no terminal emulator attached.
        fd = os.open(work / "tty", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            while os.read(fd, 65536):
                pass
        except BlockingIOError:
            pass
        finally:
            os.close(fd)
    if (work / "prepare").exists() and not guarded:
        if panel_level:
            with PanelBridge(
                work,
                "b" * 64,
                control=True,
                port=0,
                panel_start=True,
                panel_levelling=True,
                filament_presets=presets,
            ) as bridge:
                assert (
                    bridge.invoke(
                        "POST",
                        "/printer/multi_color_controller/set_filament_info",
                        {"slot": 16, "vendor": "Example", "filament": "PLA", "color": "#123ABC"},
                    )
                    == "ok"
                )
                view = bridge.invoke(
                    "GET",
                    "/printer/objects/query",
                    {
                        "multi_color_controller": "extra,box_count,enable_box",
                        "box_extras": "loaded_slot",
                    },
                )["status"]
                assert view["box_extras"]["loaded_slot"] is None
                controller = view["multi_color_controller"]
                assert controller["extra"]["filament_info"]["filament_id"] == "PLA01"
                assert controller["box_count"] == 1 and controller["enable_box"] == 0
                assert status()["extruder"]["target"] == 0
                print("Verified external label with passive Box and no heat", flush=True)
                panel_prepare(bridge)
        else:
            assert (
                printctl.operate(work, "prepare-start", work / "test.gcode")["phase"] == "started"
            )
        wait(lambda: status()["print_stats"]["state"] == "paused")
        assert status()["gcode_macro M600"]["pending"]
        printctl.operate(work, "resume-filament")
        wait(lambda: status()["print_stats"]["state"] == "complete")
        state = status()
        assert state["toolhead"]["position"][0] == 24
        assert state["extruder"]["target"] == state["heater_bed"]["target"] == 0
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        assert api(work, "plus4/ownership", action="seal")["sealed"]
        print("Verified cold preparation through native print completion", flush=True)
        return
    if guarded in AUTOMATIC:
        from .box_view import BoxView

        desktop_view = BoxView()

        def check_activity(data, phase):
            # Use the same sample for native and desktop observations. A
            # second query can cross a state transition during a lane move.
            report = {"status": data, "eventtime": time.monotonic()}
            flat = desktop_view.observe(report, studio=True)["multi_color_controller"]["box"]
            expected = {
                "box_insert": 1,
                "box_feed": 1,
                "loading": 1,
                "box_insert_back": 2,
                "box_withdraw": 2,
                "box_eject": 2,
                "unloading": 2,
                "end_withdrawing": 2,
                "box_clear": 0,
                "stabilizing": 0,
                "end_clear": 0,
                "fault": 0,
            }
            if phase in expected:
                assert (flat["box0_flow_state"], flat["box0_error_status"]) == (
                    expected[phase],
                    int(phase == "fault"),
                ), (
                    phase,
                    data["plus4_box_guard"],
                    flat["box0_flow_state"],
                    flat["box0_error_status"],
                )

        time.sleep(2.5)
        if (work / "standalone").exists():
            case = (work / "standalone").read_text()
            abort = case == "standalone-abort"
            slip = case == "standalone-slip"
            blocked = case == "standalone-blocked"
            loss = case == "standalone-loss"

            def service(command, lane=1):
                script = command + "_FILAMENT_CONTROL SLOT=" + str(lane)
                targets = []
                if case in ("standalone-panel", "standalone-eject-panel"):
                    from .slicer import Server as PanelService

                    with PanelService(
                        work,
                        "b" * 64,
                        port=0,
                        control=True,
                        manual_controls=True,
                        panel_box_service=True,
                    ) as bridge:
                        bridge.refresh_panel()
                        session = accessories.panel_session()
                        panel_cycle(work, session, 3)
                        panel_cycle(work, session, 3, 34, 35)
                        assert panel_cycle(work, session, 35, 13, 114)["page"] == 114
                        frame = panel_cycle(work, session, 114, 11 + lane)
                        assert any(f.startswith(b't6.txt="Sel 2"') for f in frame["frames"]), frame
                        panel_cycle(
                            work, session, 114, {"LOAD": 3, "UNLOAD": 4, "EJECT": 2}[command]
                        )
                        wait(lambda: bridge.panel_response, 3)
                        assert bridge.panel_response[1] == "accepted", bridge.panel_response
                        print("Verified page 114", command, flush=True)
                else:
                    reply = slicer_request(work, "/printer/gcode/script", {"script": script})
                    assert reply["result"] == "ok"
                phases = set()

                def done():
                    data = status()
                    colour = data["plus4_handover"]["colour"]
                    phase = colour["phase"]
                    check_activity(data, phase)
                    if phase == "fault":
                        assert colour["fault_phase"] == {
                            "standalone-abort": "box_heat",
                            "standalone-slip": "box_purge",
                            "standalone-blocked": "box_withdraw",
                            "standalone-loss": "box_heat",
                            "standalone-eject-stuck": "box_eject",
                        }.get(case), colour
                        return True
                    if phase == "box_heat":
                        target = data["extruder"]["target"]
                        if not targets or targets[-1] != target:
                            targets.append(target)
                    if phase == "box_heat" and phase not in phases:
                        assert targets[0] == 215
                        assert data["print_stats_manager"]["main_status"] == "extruder_heating"
                        if abort:
                            assert (
                                slicer_request(
                                    work, "/printer/multi_color_controller/flow_stop", {}
                                )["result"]
                                == "ok"
                            )
                    phases.add(phase)
                    return phase == "idle"

                wait(done, 45)
                data = status()
                assert data["extruder"]["target"] == 0
                if command == "EJECT":
                    colour = data["plus4_handover"]["colour"]
                    assert data["plus4_box_guard"]["state"] == "disarmed"
                    if case == "standalone-eject-stuck":
                        assert colour["phase"] == "fault" and "Eject limit" in colour["reason"], (
                            colour
                        )
                        assert not targets and data[MONITOR]["present"][1]
                    else:
                        assert "box_eject_settle" in phases and colour["phase"] == "idle", colour
                        assert not data[MONITOR]["present"][1] and data[MONITOR]["present"][0]
                        loaded = case == "standalone-eject-panel"
                        assert targets == ([215] if loaded else [])
                        assert (work / "cut-visited").exists() is loaded
                    assert data["toolhead"]["position"][:3] == [10, 10, 1]
                    print("Verified standalone ejection", case, phases, flush=True)
                    return
                assert "box_heat" in phases or (loss and lane == 0)
                assert data["virtual_sdcard"]["file_path"] is None
                assert data["print_stats"]["state"] == "standby"
                if abort or slip or (blocked and command == "UNLOAD") or (loss and lane == 0):
                    colour = data["plus4_handover"]["colour"]
                    assert colour["phase"] == "fault" and colour["fault_id"]
                    if loss:
                        assert "spool changed" in colour["reason"].lower(), colour
                        assert not (work / "cut-visited").exists()
                    if slip:
                        assert "pull" in colour["reason"].lower(), colour
                    if blocked:
                        assert "release" in colour["reason"], colour
                    view = slicer_request(work, "/printer/objects/query?box_extras=loaded_slot")
                    assert view["result"]["status"]["box_extras"]["loaded_slot"] is None
                    print("Verified standalone service fault", case, colour["reason"], flush=True)
                    return
                assert data["toolhead"]["position"][:3] == [10, 10, 1]
                assert (
                    abs(
                        api(work, "objects/query", objects={"gcode_move": ["gcode_position"]})[
                            "status"
                        ]["gcode_move"]["gcode_position"][3]
                    )
                    < 0.0001
                )
                view = slicer_request(work, "/printer/objects/query?box_extras=loaded_slot")[
                    "result"
                ]["status"]
                assert targets == ([215, 205] if lane == 0 else [215])
                assert view["box_extras"]["loaded_slot"] == (
                    "slot" + str(lane) if command == "LOAD" else None
                )
                assert data["plus4_box_guard"]["state"] == (
                    "armed" if command == "LOAD" else "disarmed"
                )
                print("Verified standalone", command, phases, flush=True)

            if case.startswith("standalone-insert"):
                time.sleep(1)
                before = status()[MONITOR]
                assert before["present"] == [True, False, False, False]
                api(work, "gcode/script", script="SIMULATE_INSERT_TAG")
                phases = set()

                def inserted():
                    data = status()
                    colour = data["plus4_handover"]["colour"]
                    assert data["extruder"]["target"] == data["heater_bed"]["target"] == 0
                    assert data["plus4_box_guard"]["state"] == "disarmed"
                    phase = colour["phase"]
                    check_activity(data, phase)
                    if (
                        phase == "box_insert_wait"
                        and "box_insert_wait" not in phases
                        and case == "standalone-insert-abort"
                    ):
                        assert (
                            slicer_request(work, "/printer/multi_color_controller/flow_stop", {})[
                                "result"
                            ]
                            == "ok"
                        )
                    phases.add(phase)
                    return phase == "fault" or ("box_insert_settle" in phases and phase == "idle")

                wait(inserted, 20)
                data = status()
                colour = data["plus4_handover"]["colour"]
                assert colour["insert_slots"] == ["slot1"]
                assert colour["fault_slot"] == (None if case == "standalone-insert" else "slot1")
                assert "box_insert_wait" in phases
                if case == "standalone-insert-abort":
                    assert colour["fault_phase"] == "box_insert_wait", colour
                    assert not (work / "reader-count").exists()
                else:
                    assert (work / "reader-count").read_text() == "11"
                    assert set(data["plus4_handover"]["reader_labels"]) == {"1"}
                    if case == "standalone-insert-stuck":
                        assert (
                            colour["fault_phase"] == "box_insert"
                            and "travel limit" in colour["reason"]
                        ), colour
                        alert = accessories.panel_session()
                        panel_cycle(work, alert, 3)
                        shown = panel_cycle(work, alert, 3, None, 44)
                        assert (
                            b't0.txt="Box lane 2 - Insertion stopped"\xff\xff\xff'
                            in shown["frames"]
                        ), shown
                        assert panel_cycle(work, alert, 44, 0, 3)["page"] == 3
                        assert (
                            status()["plus4_handover"]["colour"]["fault_id"] == colour["fault_id"]
                        )
                        print(
                            "Verified idle insertion fault notice without clearing latch",
                            flush=True,
                        )
                    else:
                        assert (
                            colour["phase"] == "idle"
                            and data[MONITOR]["path_changes"] == before["path_changes"] + 6
                        ), colour
                        assert not data[MONITOR]["path_occupied"] and data[MONITOR]["present"] == [
                            True,
                            True,
                            False,
                            False,
                        ]
                        time.sleep(3)
                        assert (work / "reader-count").read_text() == "11"
                print("Verified insert", case, phases, flush=True)
                return
            if case == "standalone-tags-boot":
                wait(lambda: len(status()["plus4_handover"]["reader_labels"]) == 2, 6)
                assert status()["plus4_handover"]["reader_settings"] == {
                    "boot": True,
                    "insert": False,
                }
                assert (work / "reader-count").read_text() == "1111"
                api(work, "gcode/script", script="SIMULATE_LOSS LANE=1")
                assert set(status()["plus4_handover"]["reader_labels"]) == {"0"}
                api(work, "gcode/script", script="SIMULATE_INSERT_TAG")
                time.sleep(3)
                assert (work / "reader-count").read_text() == "1111"
                assert status()["extruder"]["target"] == 0
                print("Verified stationary startup tags", flush=True)
                return
            if case == "standalone-tags":
                from . import bridge_rpc, mqtt_report, reporting
                from .slicer import Server as Bridge

                presets = work / "material.json"
                presets.write_text(
                    '{"Example PLA":{"type":"PLA","filament_id":"PLA01","filament_vendor":"Example",'
                    '"nozzle_temperature":[190,220],"box_temperature_range_low":["0"],'
                    '"box_temperature_range_high":["40"]}}'
                )
                catalog = work / "material.cfg"
                catalog.write_text(
                    "[fila1]\nfilament=PLA\ntype=PLA\nmin_temp=190\nmax_temp=220\nbox_min_temp=0\nbox_max_temp=40\n[colordict]\n4=#123ABC\n[vendor_list]\n1=Example\n"
                )
                with Bridge(
                    work,
                    "b" * 64,
                    port=0,
                    control=True,
                    manual_controls=True,
                    panel_box_service=True,
                    filament_presets=presets,
                    filament_catalog=catalog,
                ) as bridge:
                    desktop = bridge_rpc.Session(bridge, live=True)
                    desktop.call(
                        "server.connection.identify",
                        {
                            "type": "desktop",
                            "client_name": "QIDIStudio",
                            "version": "1",
                            "url": "local",
                        },
                    )
                    fields = {"multi_color_controller": ["box"]}
                    mqtt = reporting.Session(None, serial="sim", version="1", ver="test")

                    def flat():
                        data = desktop.call("printer.objects.query", {"objects": fields})
                        return data["status"]["multi_color_controller"]["box"]

                    def published():
                        return mqtt.project_box(mqtt_report.sample(work))["multi_color_controller"][
                            "box"
                        ]

                    flag = "box0_filament_info_1_read_rfid_state"
                    assert flat()["box0_flow_state"] == published()[flag] == 0
                    delay = work / "delay-reader"
                    delay.touch()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(
                            bridge.invoke,
                            "POST",
                            "/printer/gcode/script",
                            {"script": "READ_RFID SLOT=1"},
                        )
                        wait(lambda: flat()["box0_flow_state"] == 3, 3)
                        assert published()[flag] == flat()[flag] == 1
                        assert future.result(timeout=3) == "ok"
                    delay.unlink()
                    assert flat()["box0_flow_state"] == flat()[flag] == published()[flag] == 0
                    print("Verified in-flight reader activity on desktop and MQTT", flush=True)
                    assert (work / "reader-count").read_text() == "11"
                    bridge.refresh_panel()
                    session = accessories.panel_session()
                    panel_cycle(work, session, 3)
                    panel_cycle(work, session, 3, 34, 35)
                    slots = panel_cycle(work, session, 35, 13, 114)
                    assert b't6.txt="PLA"\xff\xff\xff' in slots["frames"]
                    panel_cycle(work, session, 114, 12)
                    panel_cycle(work, session, 114, 72)
                    wait(lambda: bridge.panel_response, 3)
                    assert bridge.panel_response[1] == "accepted", bridge.panel_response
                    assert (work / "reader-count").read_text() == "1111"
                    assert status()["extruder"]["target"] == 0
                    assert status()["plus4_box_guard"]["state"] == "disarmed"
                    bridge.panel_response = []
                    bridge.refresh_panel()
                    panel_cycle(work, session, 114, 20, 133)
                    panel_cycle(work, session, 133, 4)
                    wait(lambda: bridge.panel_response, 3)
                    assert bridge.panel_response[1] == "accepted", bridge.panel_response
                    assert (
                        bridge.invoke(
                            "POST",
                            "/printer/gcode/script",
                            {"script": 'SET_ENABLE_INIT_READ_RFID ENABLE="1"'},
                        )
                        == "ok"
                    )
                    assert status()["plus4_handover"]["reader_settings"] == {
                        "boot": True,
                        "insert": True,
                    }
                    assert (work / "box-preferences" / (SHA + ".tag-boot")).read_bytes() == b"1\n"
                    time.sleep(0.7)
                    api(work, "gcode/script", script="SIMULATE_LOSS LANE=1")
                    time.sleep(0.7)
                    api(work, "gcode/script", script="SIMULATE_INSERT_TAG")
                    wait(lambda: (work / "reader-count").read_text() == "111111", 6)

                    def auto_label():
                        reply = bridge.invoke("GET", "/printer/objects/query", {"box_extras": ""})
                        return (
                            reply["status"]["box_extras"]["boxes"][0]["filament_info"][1][
                                "info_from_rfid"
                            ]
                            == 1
                        )

                    wait(auto_label, 3)
                    assert status()["extruder"]["target"] == 0
                    print("Verified stationary tags on QIDIStudio and panel", flush=True)
                return
            if case.startswith("standalone-eject"):
                if case == "standalone-eject-panel":
                    service("LOAD")
                    time.sleep(2.5)
                service("EJECT")
                return
            service("LOAD")
            if not abort and not slip:
                time.sleep(2.5)
                for action, slot in (("box-load", "slot1"), ("box-unload", "slot0")):
                    report = api(
                        work,
                        "objects/query",
                        objects={"plus4_handover": ["instance"], "toolhead": ["print_time"]},
                    )
                    try:
                        api(
                            work,
                            "plus4/colour",
                            action=action,
                            slot=slot,
                            sample=report["eventtime"],
                            instance=report["status"]["plus4_handover"]["instance"],
                            print_time=report["status"]["toolhead"]["print_time"],
                        )
                    except RuntimeError:
                        assert status()["plus4_handover"]["colour"]["phase"] == "idle"
                    else:
                        raise AssertionError("Accepted duplicate load or wrong unload lane")
                if case == "standalone-switch" or loss:
                    service("LOAD", 0)
                    if loss:
                        return
                    assert (work / "cut-visited").exists()
                    assert status()["plus4_box_guard"]["slot"] == "slot0"
                    # T1 engage and purge, one paired release, T0 engage and directional purge.
                    raw = status()["toolhead"]["position"][3]
                    assert abs(raw - (0.5 + 1.5 - 0.25 + 0.5 + 2)) < 0.0001, raw
                    return
                service("UNLOAD")
                if not blocked:
                    assert status()["plus4_handover"]["colour"]["unloaded_slot"] == "slot1"
            return
        if guarded == "spare":

            def reload_state():
                from . import mqtt_report, reporting

                path = "/printer/objects/query?multi_color_controller=auto_reload_detect"
                view = slicer_request(work, path)["result"]["status"]
                value = view["multi_color_controller"]["auto_reload_detect"]
                report = mqtt_report.sample(work)
                service = report["status"]["plus4_handover"]
                assert set(service) == {"instance", "job_uid", "box_activity", "slot"}
                assert "ticket" not in service["box_activity"]["colour"]
                session = reporting.Session(None, serial="sim", version="sim", ver="sim")
                controller = session.project_box(report)["multi_color_controller"]
                assert controller["auto_reload_detect"] == value
                assert controller["box_count"] == 1 and len(controller["box"]) == 441
                return value

            assert reload_state() == 1
            from .slicer import Server as SettingsBridge

            with SettingsBridge(work, "b" * 64, port=0, control=True, panel_reload=True) as bridge:
                bridge.refresh_panel()
                session = accessories.panel_session()
                panel_cycle(work, session, 3)
                panel_cycle(work, session, 3, 34, 35)
                panel_cycle(work, session, 35, 13, 114)
                page = panel_cycle(work, session, 114, 20, 133)
                assert page["page"] == 133 and any(
                    f.startswith(b"b5.picc=403") for f in page["frames"]
                )
                for value in (0, 1):
                    bridge.panel_response = []
                    panel_cycle(work, session, 133, 6)
                    wait(lambda: bridge.panel_response, 3)
                    assert bridge.panel_response[1] == "accepted", bridge.panel_response
                    bridge.refresh_panel()
                    page = panel_cycle(work, session, 133)
                    assert any(
                        f.startswith(f"b5.picc={402 + value}".encode()) for f in page["frames"]
                    )
                    assert reload_store.Preference(work / "box-preferences", SHA).read() is bool(
                        value
                    )
                    assert reload_state() == value
                print("Verified page 133 persisted reload with client and MQTT status", flush=True)
            disabled = (work / "reload-off").exists()
            for value in (0,) if disabled else (0, 1):
                body = {"script": f'SET_ENABLE_AUTO_RELOAD ENABLE="{value}"'}
                assert slicer_request(work, "/printer/gcode/script", body)["result"] == "ok"
                assert reload_state() == value
                assert reload_store.Preference(work / "box-preferences", SHA).read() is bool(value)
            if disabled:
                try:
                    printctl.operate(work, "start-auto", work / "test.gcode")
                except RuntimeError:
                    state = status()
                    colour = state["plus4_handover"]["colour"]
                    assert colour["phase"] == "fault" and "reload disabled" in colour["reason"], (
                        colour
                    )
                    assert not colour["using_spares"]
                    assert state["extruder"]["target"] == state["heater_bed"]["target"] == 0
                    print("Verified reload off refuses absent primary before feed", flush=True)
                    return
                raise AssertionError("Missing primary accepted with automatic reload disabled")
            print("Verified QIDIStudio reload setting across bridge restarts", flush=True)
        if (work / "prepare").exists():
            from .slicer import Server as Bridge

            with Bridge(
                work,
                "a" * 64,
                control=True,
                port=0,
                panel_files=True,
                filament_presets=presets,
                panel_start=panel_level,
                job_mapping=panel_level,
                panel_levelling=panel_level,
            ) as bridge:
                assert (
                    bridge.invoke(
                        "POST",
                        "/printer/gcode/script",
                        {
                            "script": "UPDATE_FILAMENT_INFORMATION SLOT=0 VENDOR=Example FILAMENT=PLA COLOR=123ABC"
                        },
                    )
                    == "ok"
                )
                bridge.refresh_panel()
                panel = accessories.panel_session()
                assert panel_cycle(work, panel, 3)["page"] == 3
                assert panel_cycle(work, panel, 3, 34, 35)["page"] == 35
                slots = panel_cycle(work, panel, 35, 13, 114)
                assert b't5.txt="PLA"\xff\xff\xff' in slots["frames"]
                assert panel_cycle(work, panel, 114, 3)["action"] is None
                assert panel_cycle(work, panel, 114, 1, 35)["page"] == 35
                print("Verified stock Box page and return with no feed", flush=True)
                if panel_level:
                    panel_prepare(bridge)
                    result = status()["plus4_handover"]["preparation"]
                else:
                    result = printctl.operate(work, "prepare-auto", work / "test.gcode")
                view = bridge.invoke(
                    "GET",
                    "/printer/objects/query",
                    {"multi_color_controller": "box,operation", "box_extras": "loaded_slot"},
                )["status"]
                assert view["box_extras"]["loaded_slot"] is None
                controller = view["multi_color_controller"]
                assert len(controller["box"]) == 441 and controller["box"]["identity"] == "box_v1"
                assert controller["box"]["box0_aht20_temp"] == 24.5, bridge.snapshot()[
                    "status"
                ].get("aht10 box1")
                assert controller["box"]["box0_aht20_humidity"] == 38
                assert controller["operation"]["active_slot"] == "slot0"
                assert controller["box"]["box0_filament_info_0_filament_id"] == "PLA01"
                print("Verified stock Box label and active feed before guard arming", flush=True)
            assert result == {"phase": "started", "step": None}
            assert status()["plus4_handover"]["colour"]["phase"] == "initial_stable"
            assert len(status()["bed_mesh"]["mesh_matrix"]) == 25
            print("Verified cold mesh, entry travel and automatic feed", flush=True)
        elif (work / "dashboard-mapping").exists():
            dashboard_mapping(work)
        elif (work / "reprint-plates").exists():
            reprint_plates(work)
        elif (work / "remote").exists():
            remote_start(work, [0, 1])
        elif guarded == "studio-auto":
            slicer_start(work, pair=True)
        elif guarded == "cascade":
            slicer_start(work)
        else:
            result = printctl.operate(work, "start-auto", work / "test.gcode")
            assert result["phase"] == "initial_stable" and result["ticket"] is None
        phases = set()
        proposals = []
        session = accessories.panel_session()

        def done():
            data = status()
            state = data["plus4_handover"]["colour"]
            phase = state["phase"]
            check_activity(data, phase)
            if guarded in SPARE_LOSS and phase == "runout_wait":
                slot = state["pending_spare"]
                if slot not in proposals:
                    proposals.append(slot)
                    assert not state["using_spares"]
                    report = panel_cycle(work, session, 17)
                    title = f't5.txt="Auto Runout pause - {slot}"'.encode("ascii")
                    assert any(frame.startswith(title) for frame in report["frames"]), report
                    print("Verified pending spare on touchscreen", slot, flush=True)
            if phase not in phases:
                print("Verified automatic phase", phase, state["reason"], flush=True)
                phases.add(phase)
                if phase == "material_wait" and not (work / "material-slip").exists():
                    assert data["extruder"]["target"] == 215
                    assert data["print_stats_manager"]["main_status"] == "extruder_heating"
                    assert data["print_stats"]["state"] == "paused"
                    report = panel_cycle(work, session, 17)
                    assert any(
                        frame.startswith(b't5.txt="Auto Nozzle temp - T1"')
                        for frame in report["frames"]
                    ), report
                    print("Verified material wait on panel", flush=True)
                    if (work / "material-abort").exists():
                        assert data["extruder"]["temperature"] == 205
                        time.sleep(2.2)
                        assert status()["plus4_handover"]["colour"]["phase"] == "material_wait"
                        assert slicer_request(work, "/printer/print/cancel", {})["result"] == "ok"
                if phase == "end_parking" and guarded == "end-abort":
                    stopped = slicer_request(work, "/printer/multi_color_controller/flow_stop", {})
                    assert stopped["result"] == "ok"
                    print("Verified client flow stop during final unloading", flush=True)
                if phase == "end_clear":
                    report = panel_cycle(work, session, 17)
                    assert any(
                        frame.startswith(b't5.txt="Auto Checking clear"')
                        for frame in report["frames"]
                    ), report
                    print("Verified final unload on touchscreen", flush=True)
                if phase == "spare_wait":
                    assert state["using_spares"] == {"T1": "slot2"}
                    report = panel_cycle(work, session, 17)
                    assert any(
                        frame.startswith(b't5.txt="Auto Checking spare - T1"')
                        for frame in report["frames"]
                    ), report
                    print("Verified automatic spare check on touchscreen", flush=True)
                if phase == "runout_wait" and guarded not in SPARE_LOSS:
                    report = panel_cycle(work, session, 17)
                    assert any(
                        frame.startswith(
                            b't5.txt="Auto Runout pause - T1"'
                            if guarded in CHANGE_RUNOUT
                            else b't5.txt="Auto Runout pause - slot2"'
                        )
                        for frame in report["frames"]
                    ), report
                    print("Verified touchscreen runout pause", flush=True)
                if phase == "stabilizing" and guarded not in ("runout", "end-spare", *SPARE_LOSS):
                    report = panel_cycle(work, session, 17)
                    assert any(
                        frame.startswith(b't5.txt="Auto Checking path - T1"')
                        for frame in report["frames"]
                    ), report
                    print("Verified automatic touchscreen title", flush=True)
            assert state["ticket"] is None and phase not in ("check_cut", "check_load")
            if phase == "fault":
                reasons = {
                    "outside": "lift clearance",
                    "end-outside": "lift clearance",
                    "end-blocked": "Inlet did not release",
                    "end-abort": "Interrupted",
                    "end-rebound": "Final path or drive",
                    "no-grip": "pull",
                    "active-loss": "Active filament",
                    "blocked-tail": "Tail did not clear",
                    "change-blocked": "Tail did not clear",
                    "spare-bounce": "Unexpected lane change",
                }
                if (work / "material-slip").exists():
                    assert (
                        state["fault_phase"] == "material_wait"
                        and "Filament moved" in state["reason"]
                    ), state
                elif (work / "material-abort").exists():
                    assert (
                        state["fault_phase"] == "material_wait" and "Interrupted" in state["reason"]
                    ), state
                else:
                    assert guarded in reasons and reasons[guarded] in state["reason"], state
                if guarded in END_UNLOAD and data["print_stats"]["state"] == "error":
                    raise AssertionError("Failed to cancel end operation")
                return data["print_stats"]["state"] == "cancelled"
            return data["print_stats"]["state"] == "complete"

        wait(done, 260 if guarded in ("cascade", "change-loss", "studio-auto") else 90)
        result = status()
        assert result["heater_bed"]["target"] == result["extruder"]["target"] == 0
        change = result["plus4_handover"]["colour"]
        if (work / "materials").exists():
            assert change["materials"]["T1"] == {"filament_id": "PLA02", "hotend": 215}
            if not (work / "material-slip").exists():
                assert ("material_wait" in phases) == (guarded != "start-spare")
        if (work / "material-abort").exists() or (work / "material-slip").exists():
            assert change["phase"] == "fault" and change["changes"] == 0 and "purging" not in phases
            assert not result["virtual_sdcard"]["is_active"]
            print("Verified material cancellation before replacement extrusion", flush=True)
        elif guarded == "studio-auto":
            assert change["changes"] == 1 and change["unloaded_slot"] == "slot1", change
            assert result["plus4_box_guard"]["state"] == "disarmed"
            assert result["toolhead"]["position"][:3] == [90, 290, 10]
            assert not result[MONITOR]["path_occupied"] and not result[SWITCH]["filament_detected"]
            print("Verified translated two-colour print, final unload and slicer park", flush=True)
        elif guarded in END_UNLOAD:
            if guarded in ("end-normal", "end-spare", "start-spare"):
                slot = "slot0" if guarded == "end-normal" else "slot2"
                if guarded == "start-spare":
                    assert result["plus4_job"]["initial_tool"] == "T1"
                    assert result["plus4_job"]["initial_slot"] == "slot2"
                    assert change["changes"] == 0
                    print("Verified direct T1 start on spare with T0 absent", flush=True)
                assert change["unloaded_slot"] == slot and "end_clear" in phases, change
                assert change["runouts_recovered"] == int(guarded == "end-spare")
                assert change["phase"] == "ended" and not change["using_spares"]
                assert result["plus4_box_guard"]["state"] == "disarmed"
                assert (
                    not result[MONITOR]["path_occupied"] and not result[SWITCH]["filament_detected"]
                )
                assert not result["pause_resume"]["is_paused"]
                assert result["toolhead"]["position"][:3] == [24, 20, 1.5]
                print("Verified automatic terminal withdrawal and return", slot, flush=True)
            else:
                assert change["fault_id"] and not change["unloaded_slot"]
                assert change["fault_phase"] == {
                    "end-blocked": "end_withdrawing",
                    "end-rebound": "end_clear",
                }.get(guarded, "end_parking")
                assert not result["virtual_sdcard"]["is_active"]
                assert result["virtual_sdcard"]["file_path"] is None
                if guarded == "end-rebound":
                    assert result["toolhead"]["position"][:3] == [10, 10, 1]
                    wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"], 60)
                    assert printctl.operate(work, "reset-colour")["phase"] == "idle"
                    assert status()["plus4_box_guard"]["state"] == "disarmed"
                print("Verified terminal refusal and shutdown", guarded, flush=True)
                return
        elif guarded == "change-loss":
            assert "runout_wait" in phases
            assert change["changes"] == 2 and change["runouts_recovered"] == 1, change
            assert change["using_spares"] == {"T0": "slot2"}
            assert result["plus4_tools"]["active_tool"] == "T0"
            position = result["toolhead"]["position"]
            assert position[:3] == [24, 20, 1.5] and abs(position[3] - 6.8) < 0.0001, position
            print(
                "Verified directional purges after runout on pending T1 and return to T0 on its spare",
                flush=True,
            )
        elif guarded == "cascade":
            assert change["changes"] == 2 and change["runouts_recovered"] == 2, change
            assert (
                change["using_spares"] == {"T0": "slot3"}
                and result["plus4_tools"]["active_tool"] == "T0"
            )
            assert result["toolhead"]["position"][:3] == [24, 20, 1.5]
            assert abs(result["toolhead"]["position"][3] - 9.5) < 0.0001, result["toolhead"][
                "position"
            ]
            print(
                "Verified two automatic parking trips and two consecutive runout recoveries",
                flush=True,
            )
        elif guarded in ("relative", "slow-sd", "park-loss"):
            if guarded == "park-loss":
                assert "spare_wait" in phases and change["using_spares"] == {"T1": "slot2"}
            if guarded == "slow-sd":
                assert (work / "sample-stabilizing").exists() and (
                    work / "sample-restored"
                ).exists()
            assert change["changes"] == 1 and change["runouts_recovered"] == 0, change
            assert result["plus4_tools"]["active_tool"] == "T1"
            position = result["toolhead"]["position"]
            assert position[:3] == [24, 20, 1.5] and abs(position[3] - 3.05) < 0.0001, position
            print("Verified relative travel and extrusion after automatic parking", flush=True)
        elif guarded == "outside":
            assert change["changes"] == 0 and result["toolhead"]["position"][:3] == [26, 20, 1.5]
            print("Verified out-of-area change cancelled without station travel", flush=True)
        elif guarded == "spare-bounce":
            assert not change["runouts_recovered"] and change["fault_phase"] == "runout_wait"
            assert result["toolhead"]["position"][:3] == [20, 20, 1.5]
            print("Verified cancellation on spare return before travel", flush=True)
        elif guarded in ("runout", "spare-loss"):
            if guarded == "spare-loss":
                assert proposals == ["slot2", "slot3"], proposals
            assert change["changes"] == 0 and change["runouts_recovered"] == 1
            assert (
                change["using_spares"] == {"T0": "slot3" if guarded == "spare-loss" else "slot2"}
                and result["plus4_tools"]["active_tool"] == "T0"
            )
            assert result["toolhead"]["position"][:3] == [24.0, 20.0, 1.5], result["toolhead"][
                "position"
            ]
            assert abs(result["toolhead"]["position"][3] - 4.3) < 0.0001, result["toolhead"][
                "position"
            ]
            print(
                "Verified active runout, automatic spare load, XYZ and absolute E restoration",
                flush=True,
            )
        elif guarded in ("blocked-tail", "change-blocked"):
            assert (
                not change["changes"]
                and not change["runouts_recovered"]
                and change["fault_phase"] == "draining"
            )
            print("Verified blocked tail cancellation before spare feed", flush=True)
        elif guarded in ("no-grip", "active-loss"):
            assert change["phase"] == "fault" and change["changes"] == 0 and change["fault_id"]
            assert change["fault_phase"] == ("purging" if guarded == "no-grip" else "printing")
            wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
            alert = accessories.panel_session()
            panel_cycle(work, alert, 3)
            shown = panel_cycle(work, alert, 3, None, 45)
            expected = b"Purge stopped" if guarded == "no-grip" else b"Print stopped"
            assert any(expected in frame for frame in shown["frames"]), shown
            assert panel_cycle(work, alert, 45, 0, 3)["page"] == 3
            assert panel_cycle(work, alert, 3)["page"] == 3
            assert status()["plus4_handover"]["colour"]["fault_id"] == change["fault_id"]
            print("Verified cancelled print fault notice before cold recovery", flush=True)
            try:
                printctl.operate(work, "reset-colour")
            except RuntimeError as exc:
                assert "Klippy rejected" in str(exc)
            else:
                raise AssertionError("Reset with an occupied path")
            api(work, "gcode/script", script="SIMULATE_CLEAR")
            wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
            reset = printctl.operate(work, "reset-colour")
            assert (
                reset["phase"] == "idle" and reset["fault_id"] is None and not reset["using_spares"]
            )
            assert status()["plus4_box_guard"]["state"] == "disarmed"
            assert status()["virtual_sdcard"]["file_path"] is None
            print(
                "Verified",
                guarded,
                "cancellation, blocked unsafe reset and cold recovery",
                flush=True,
            )
        else:
            if guarded == "spare":
                assert change["using_spares"] == {"T0": "slot2", "T1": "slot3"}, change
                assert result["plus4_tools"]["mapping"] == change["using_spares"]
                print("Verified preflight and pre-cut spare failover", flush=True)
            assert change["changes"] == 2 and result["plus4_tools"]["active_tool"] == "T0"
            assert result["toolhead"]["position"][:3] == [24.0, 10.0, 1.0]
            assert abs(result["toolhead"]["position"][3] - 4.3) < 0.0001, result["toolhead"][
                "position"
            ]
            print(
                "Verified automatic two changes from empty path without confirmations", flush=True
            )
        # File transport clocks still have to drain the final round trip.
        wait(
            lambda: api(work, "plus4/ownership", action="inspect")["idle"],
            60 if guarded in END_UNLOAD else 20,
        )
        return
    if guarded == "colour":

        def phase():
            return status()["plus4_handover"]["colour"]["phase"]

        def reached(target):
            value = phase()
            if value == "fault":
                raise RuntimeError("Colour fault " + str(status()["plus4_handover"]["colour"]))
            return value == target

        time.sleep(2.5)
        printctl.operate(work, "confirm-loaded")
        printctl.operate(work, "start-colour", work / "test.gcode")
        session = accessories.panel_session()
        for number, tool in enumerate(("T1", "T0"), 1):
            wait(lambda: reached("check_cut"))
            paused = status()
            assert paused["plus4_tools"]["pending_tool"] == tool
            assert paused["pause_resume"]["is_paused"]
            assert not api(work, "plus4/ownership", action="seal")["sealed"]
            assert panel_cycle(work, session, 17)["properties"] >= 7
            printctl.operate(work, "transfer")
            wait(lambda: reached("check_load"))
            assert status()["plus4_tools"]["change_stage"] == "confirm"
            printctl.operate(work, "purge")
            wait(
                lambda n=number: (
                    status()["plus4_handover"]["colour"]["changes"] == n or reached("printing")
                )
            )
            print("Verified cutter, unload, feed, purge, wipe and resume for", tool, flush=True)
        wait(lambda: status()["print_stats"]["state"] == "complete")
        state = status()
        assert state["plus4_tools"]["active_tool"] == "T0"
        assert state["plus4_handover"]["colour"]["changes"] == 2
        assert state["toolhead"]["position"][:3] == [24.0, 10.0, 1.0]
        assert abs(state["toolhead"]["position"][3] - 2.3) < 0.0001, state["toolhead"]["position"]
        assert state["extruder"]["target"] == state["heater_bed"]["target"] == 0
        print("Verified two-colour completion and absolute extrusion restoration", flush=True)
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        wait(lambda: phase() == "ended")
        wrong = work / "bad-entry.gcode"
        wrong.write_text("PRINT_START BED=50 HOTEND=205\nT0\nG90\nG1 X11 Y10 F600\nT1\nPRINT_END\n")
        printctl.operate(work, "start-colour", wrong)
        wait(lambda: phase() == "fault")
        wait(lambda: status()["print_stats"]["state"] == "cancelled")
        refused = status()
        assert "service position" in refused["plus4_handover"]["colour"]["reason"], refused
        assert refused["extruder"]["target"] == refused["heater_bed"]["target"] == 0
        assert refused["toolhead"]["position"][:3] == [11.0, 10.0, 1.0]
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        assert api(work, "plus4/ownership", action="seal")["sealed"]
        print("Verified wrong-entry refusal, cancellation and final idle seal", flush=True)
        return
    if guarded:
        session = accessories.panel_session()
        assert panel_cycle(work, session, 3)["properties"] == 3
        from .slicer import Server

        if guarded == "cancel":
            import base64

            from unofficial.screen.protocol import END

            from .panel_images import encode

            # Exercise the idle guards and offline switch without starting a broker worker.
            private = work / "panel-mqtt"
            private.mkdir(mode=0o700)
            profile = work / "broker.json"
            profile.write_text(
                '{"host":"127.0.0.1","port":8883,"client_id":"bench","serial":"example",'
                '"version":"test","ver":"one","shard":"local","user":"operator","bound":true,'
                '"username":"fixture","password":"disposable","mapping":{"standby":["summary","idle"]}}'
            )
            profile.chmod(0o600)
            with Server(
                work,
                "a" * 64,
                port=0,
                control=True,
                wifi=True,
                panel_network=True,
                library=private,
                panel_mqtt=True,
                mqtt_control=True,
                mqtt_profile=profile,
                network_interfaces=["wlan0"],
            ) as setup:
                # Exercise the real idle guards and datagrams without a radio.
                setup.host.system_info = lambda: {"system_info": {"network": {}}}

                def scan(request, panel):
                    setup.wifi.until = time.monotonic() + 120
                    setup.wifi.snapshot = {
                        "id": request,
                        "available": True,
                        "connected": None,
                        "names": ["Bench"],
                    }

                def join(panel, revision, index, key, guard):
                    guard()
                    assert revision == setup.wifi.snapshot["id"] and index == 0 and len(key) == 64

                setup.wifi.scan, setup.wifi.join = scan, join
                setup.refresh_panel()
                assert panel_cycle(work, session, 3, 1, 62)["page"] == 62
                assert (
                    b'servert1.txt="default"' + END
                    in panel_cycle(work, session, 62, 21, 63)["frames"]
                )
                assert panel_cycle(work, session, 63, 9, 62)["page"] == 62
                assert panel_cycle(work, session, 62, 10)["page"] == 62
                wait(lambda: setup.panel_response)
                assert setup.panel_response[1] == "accepted" and not setup.broker.enabled
                setup.refresh_panel()
                assert b"vis b21,0" + END in panel_cycle(work, session, 62)["frames"]
                print("Verified panel MQTT region list and reporting switch", flush=True)
                setup.panel_response = []
                assert panel_cycle(work, session, 62, 8, 22)["page"] == 22
                wait(lambda: setup.panel_response)
                assert setup.panel_response[1] == "accepted", setup.panel_response
                setup.refresh_panel()
                assert b'wifit1.txt="Bench"' + END in panel_cycle(work, session, 22)["frames"]
                assert panel_cycle(work, session, 22, 11, 23)["page"] == 23
                setup.panel_response = []
                result = panel_cycle(
                    work, session, 23, destination=24, keyboard=b"\x70\x16\x0btest setup"
                )
                assert result["page"] == 24 and "test setup" not in str(result)
                wait(lambda: setup.panel_response)
                assert setup.panel_response[1] == "accepted", setup.panel_response
                setup.refresh_panel()
                assert panel_cycle(work, session, 24, destination=62)["page"] == 62
                assert panel_cycle(work, session, 62, 33, 3)["page"] == 3
                print("Verified panel Wi-Fi onboarding with simulated radio", flush=True)

            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            with Server(
                work, "a" * 64, port=0, panel_thumbnails=True, panel_file_icons=True
            ) as browser:
                browser.library.publish(
                    "home.gcode", work / "test.gcode", "simulation", ({}, [(1, 1, png)])
                )
                browser.library.publish(
                    "parts/test.gcode", work / "test.gcode", "simulation", ({}, [(1, 1, png)])
                )
                browser.refresh_panel()
                # Prime Home on the new bridge. Startup can outlast the two-second
                # validity of the previous network fixture's last panel sample.
                session = accessories.panel_session()
                initial = panel_cycle(work, session, 3)
                assert (
                    initial["page"] == 3 and b't3.txt="home.gcode"' + END not in initial["frames"]
                )
                assert b't3.txt="home.gcode"' + END in panel_cycle(work, session, 3)["frames"]
                browser.refresh_panel()
                assert b"vis q0,1" + END in panel_cycle(work, session, 3)["frames"]
                assert panel_cycle(work, session, 3, 3, 5)["page"] == 5
                assert panel_cycle(work, session, 5, 0, 4)["page"] == 4
                browser.refresh_panel()
                icons = panel_cycle(work, session, 4)["frames"]
                assert any(frame.startswith(b'twfile "ram/file1.jpg",') for frame in icons)
                assert b"vis q1,1" + END in icons
                print("Verified Home and file-list artwork with simulated RAM writes", flush=True)
                page = panel_cycle(work, session, 4, 0)
                assert any(frame.startswith(b't0.txt="test.gcode"') for frame in page["frames"])
                assert panel_cycle(work, session, 4, 0, 5)["page"] == 5
                browser.refresh_panel()
                preview = panel_cycle(work, session, 5)["frames"]
                assert b'cp0.write("' + encode([0] * 272**2, 272) + b'")' + END in preview
                assert preview[-1] == b"vis cp0,1" + END
                assert panel_cycle(work, session, 5, 0, 4)["page"] == 4
                assert panel_cycle(work, session, 4, 33, 3)["page"] == 3
                print(
                    "Verified paired library browsing, ColPic preview and home return", flush=True
                )
        assert panel_cycle(work, session, 3, 0)["action"] == "light"
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        try:
            printctl.operate(work, "start", work / "test.gcode")
        except ValueError as error:
            assert "loaded Box lane" in str(error)
        else:
            raise AssertionError("Started without an armed Box")
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])

        from unofficial.box.transport import Transport

        replay = Transport(max_age=2, stall_timeout=5, operation_timeout=10)
        if guarded == "recover":
            try:
                api(work, "gcode/script", script="MANUAL_STEPPER STEPPER=plus4_lane0 MOVE=0.25")
            except RuntimeError as exc:
                assert "Klippy rejected" in str(exc)
            else:
                raise AssertionError("Direct drive command unexpectedly accepted")
            time.sleep(2.2)
        trace = printctl.trace_load(work)
        assert replay.step(**next(trace))["phase"] == "selected"
        assert replay.step(**next(trace))["phase"] == "entering_path"
        with ThreadPoolExecutor(max_workers=1) as pool:
            if guarded == "recover":
                future = pool.submit(printctl.operate, work, "feed")
            else:
                future = pool.submit(api, work, "gcode/script", script="SIMULATE_BOX_LOAD")
            for row in trace:
                result = replay.step(**row)
                assert result["reason"] is None, result
                if guarded == "recover" and result["phase"] == "reaching_filament":
                    assert not api(work, "plus4/ownership", action="inspect")["idle"]
            response = future.result()
            if guarded == "recover":
                assert response == {"phase": "awaiting_confirmation", "reason": None, "mm": 0.5}, (
                    response
                )
                try:
                    printctl.operate(work, "feed")
                except RuntimeError as exc:
                    assert "Klippy rejected" in str(exc)
                else:
                    raise AssertionError("Duplicate cold load accepted")
                print(
                    "Verified commissioned cold load, raw motor refusal and duplicate refusal",
                    flush=True,
                )
        assert result["loaded_slot"] == "slot0"
        print("Verified passive trace replay of Box loading", flush=True)
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        time.sleep(2.5)
        assert status()[MONITOR]["motion_edges"] == 2 and status()[SWITCH]["filament_detected"]
        printctl.operate(work, "confirm-loaded")
        assert status()["plus4_box_guard"]["slot"] == "slot0"
        print("Verified automatic file-output feed, guard and touchscreen light", flush=True)

    def remote_control(action, allowed):
        current = api(work, "objects/query", objects={"plus4_handover": ["instance"]})
        try:
            result = api(
                work,
                "plus4/remote_control",
                action=action,
                uid="example-712",
                instance=current["status"]["plus4_handover"]["instance"],
                sample=current["eventtime"],
            )
        except RuntimeError as exc:
            assert not allowed and "Klippy rejected" in str(exc), exc
        else:
            assert allowed and result == {"accepted": action}, result
        print("Verified remote control", action, allowed, flush=True)

    for end in (guarded,) if guarded else ("resume", "cancel"):
        wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
        if not guarded and end == "cancel":
            slicer_start(work, studio=True, octo=(work / "octoprint").exists())
        elif guarded in ("cancel", "recover"):
            (work / "notice-check").touch()
            media = None
            if guarded == "recover":
                media = work / "mounted"
                media.mkdir()
                (media / "test.gcode").write_bytes(
                    b";TIME:3900\n; filament_type = ABS\n" + (work / "test.gcode").read_bytes()
                )
            library = work / "library"
            library.mkdir(mode=0o700)
            with Server(
                work,
                "b" * 64,
                port=0,
                control=True,
                panel_start=True,
                panel_more=True,
                usb_directory=media,
                library=library,
            ) as browser:
                if media:
                    browser.usb.refresh()
                else:
                    browser.library.publish(
                        "parts/test.gcode",
                        work / "test.gcode",
                        browser.profile("start"),
                        ({"estimated_time": 3900, "filament_type": "PETG"}, []),
                    )
                browser.refresh_panel()
                assert panel_cycle(work, session, 3)["page"] == 3
                assert panel_cycle(work, session, 3, 37, 33)["page"] == 33
                assert b"vis b9,0" + bytes([255]) * 3 in panel_cycle(work, session, 33)["frames"]
                assert panel_cycle(work, session, 33, 33, 3)["page"] == 3
                assert panel_cycle(work, session, 3, 35, 4)["page"] == 4
                assert panel_cycle(work, session, 4, 7 if media else 0)["page"] == 4
                preview = panel_cycle(work, session, 4, 0, 5)
                title = b"USB/test.gcode" if media else b"parts/test.gcode"
                assert b't1.txt="' + title + b'"\xff\xff\xff' in preview["frames"]
                assert b't2.txt="1h5m"\xff\xff\xff' in preview["frames"]
                assert status()["print_stats"]["state"] == "standby"
                assert panel_cycle(work, session, 5, 1)["page"] == 5
                wait(lambda: browser.panel_response)
                assert browser.panel_response[1] == "accepted", browser.panel_response
                wait(lambda: (work / "before-runout").exists())
                notice = 7 if media else 6
                assert panel_cycle(work, session, 5, None, notice)["page"] == notice
                if media:
                    assert not panel_cycle(work, session, None, power="sleep")["frames"]
                    assert not panel_cycle(work, session, None)["frames"]
                else:
                    browser.panel_response = []
                    assert panel_cycle(work, session, 6, 1, 17)["page"] == 17
                    wait(lambda: browser.panel_response)
                    assert (
                        browser.panel_response[1] == "accepted"
                        and not browser.more.snapshot()["pla"]
                    )
                    print(
                        "Verified PETG notice dismissal and suppression during printing", flush=True
                    )
                (work / "release-runout").touch()
                wait(lambda: status()["print_stats"]["state"] == "paused")
                if media:
                    media.rename(work / "detached")
                    browser.usb.refresh()
                    assert not browser.usb.library.items(False)
                    print("Verified USB removal after staging and before refill", flush=True)
                    woke = panel_cycle(work, session, 7, None, 17, power="wake")
                    assert woke["page"] == 17 and not woke["action"]
                    assert status()["pause_resume"]["is_paused"]
                    print("Verified wake on paused job after runout and USB removal", flush=True)
                print(
                    "Verified paired preview, explicit start and transition to paused job",
                    flush=True,
                )
        elif (work / "dashboard").exists():
            job = (work / "test.gcode").read_bytes()
            upload = (
                b'--example\r\nContent-Disposition: form-data; name="file"; filename="test.gcode"\r\n\r\n'
                + job
                + b'\r\n--example\r\nContent-Disposition: form-data; name="path"\r\n\r\n\r\n'
                b'--example\r\nContent-Disposition: form-data; name="root"\r\n\r\ngcodes\r\n'
                b'--example\r\nContent-Disposition: form-data; name="print"\r\n\r\ntrue\r\n--example--\r\n'
            )
            receipt = slicer_request(work, "/server/files/upload", upload)
            assert receipt["print_started"] and receipt["item"]["size"] == len(job)
            print("Verified dashboard file-first upload and native start", flush=True)
            if (work / "dashboard-break").exists():
                wait(lambda: status()["heater_bed"]["target"] == 50)
                assert status()["plus4_handover"]["thermal_wait"] is not None
                assert status()["print_stats_manager"]["main_status"] == "bed_heating"
                stop = (
                    "/printer/print/cancel"
                    if (work / "dashboard-cancel").exists()
                    else "/printer/breakheater"
                )
                if (work / "panel-warmup").exists():
                    session = accessories.panel_session()
                    assert panel_cycle(work, session, 17)["properties"] >= 7
                    assert panel_cycle(work, session, 17, 0, 53)["page"] == 53
                    assert status()["heater_bed"]["target"] == 50
                    assert panel_cycle(work, session, 53, 0)["action"] == "cancel"
                    print("Verified paired panel interrupted an SD heater wait", flush=True)
                else:
                    assert slicer_request(work, stop, {})["result"] == "ok"
                wait(lambda: status()["print_stats"]["state"] in ("error", "cancelled"), 5)
                state = status()
                assert state["plus4_handover"]["thermal_wait"] is None
                assert state["heater_bed"]["target"] == state["extruder"]["target"] == 0
                assert not (work / "unexpected-hotend").exists()
                assert api(work, "info")["state"] == "ready"
                if (work / "panel-warmup").exists():
                    print(
                        "Verified panel interruption outcome",
                        state["print_stats"]["state"],
                        flush=True,
                    )
                    if state["print_stats"]["state"] == "error":
                        notice = panel_cycle(work, session, 53, None, 45)
                        assert (
                            b't0.txt="Print stopped - Check printer"\xff\xff\xff'
                            in notice["frames"]
                        ), notice
                        assert panel_cycle(work, session, 45, 0, 3)["page"] == 3
                        assert status()["print_stats"]["state"] == "error"
                        print(
                            "Verified terminal error notice after heater interruption", flush=True
                        )
                    else:
                        assert panel_cycle(work, session, 53, None, 3)["page"] == 3
                print("Verified dashboard interruption before hotend heating", flush=True)
                return
        elif (work / "remote").exists():
            remote_start(work, [])
        elif (work / "panel-resume").exists():
            from .slicer import Server

            presets = work / "external.json"
            presets.write_text(
                '{"Example PLA":{"type":"PLA","filament_id":"PLA01","filament_vendor":"Example","nozzle_temperature":[190,220],"box_temperature_range_low":["0"],"box_temperature_range_high":["40"]}}'
            )
            with Server(
                work, "b" * 64, port=0, panel_files=True, control=True, filament_presets=presets
            ) as view:
                assert (
                    view.invoke(
                        "POST",
                        "/printer/gcode/script",
                        {
                            "script": "UPDATE_FILAMENT_INFORMATION SLOT=16 FILAMENT=PLA COLOR=00ff00 VENDOR=Example"
                        },
                    )
                    == "ok"
                )
                view.refresh_panel()
                session = accessories.panel_session()
                panel_cycle(work, session, 3)
                panel_cycle(work, session, 3, 34, 35)
                page = 113 if (work / "panel-external").exists() else 114
                assert (MONITOR in api(work, "objects/list")["objects"]) == (page == 114)
                spool = panel_cycle(work, session, 35, 13, page)
                assert b't1.txt="PLA"\xff\xff\xff' in spool["frames"]
                assert b"t1.bco=2016\xff\xff\xff" in spool["frames"]
                assert panel_cycle(work, session, page, 1, 35)["page"] == 35
                assert not view.panel_response
                print("Verified external spool label on page", page, flush=True)
            ordinary = work / "ordinary.gcode"
            ordinary.write_bytes((work / "test.gcode").read_bytes().replace(b"M600\n", b"PAUSE\n"))
            printctl.operate(work, "start", ordinary)
        else:
            printctl.operate(work, "start", work / "test.gcode")
        wait(lambda: status()["print_stats"]["state"] == "paused")
        if (work / "remote").exists() and end == "resume":
            reporting_check(work, "example-712")
            info = slicer_request(work, "/printer/objects/query?print_stats=uid")
            assert info["result"]["status"]["print_stats"]["uid"] == "example-712"
        if (work / "dashboard-stop").exists():
            from . import bridge_rpc
            from .slicer import Server

            with Server(work, "f" * 64, port=0) as bridge:
                observer = bridge_rpc.Session(bridge, live=True)
                bridge.events.connect(observer)
                stopped = slicer_request(
                    work,
                    "/server/jsonrpc",
                    {"jsonrpc": "2.0", "method": "printer.emergency_stop", "id": 42},
                )
                assert stopped.get("result") == "ok", stopped
                wait(lambda: api(work, "info")["state"] == "shutdown")
                assert not api(work, "plus4/ownership", action="inspect")["idle"]
                info = observer.call("server.info", {})
                assert info["klippy_connected"] and info["klippy_state"] == "shutdown", info
                assert bridge.events.pending(observer) == [
                    {"jsonrpc": "2.0", "method": "notify_klippy_shutdown", "params": []}
                ]
                print("Verified Klippy shutdown notification to a second bridge", flush=True)
            print("Verified dashboard request triggered Klipper shutdown", flush=True)
            return
        paused = status()
        assert paused["plus4_job"]["ok"] and paused["pause_resume"]["is_paused"]
        assert paused["extruder"]["target"] == 205 and paused["heater_bed"]["target"] == 50
        assert api(work, "plus4/ownership", action="seal")["sealed"] is False
        if guarded:
            guard = paused["plus4_box_guard"]
            assert (
                guard["latched"] and guard["pause_requested"] and guard["lost_slot"] == "slot0"
            ), guard
            assert not paused["gcode_macro M600"]["pending"]
            assert paused["toolhead"]["position"][0] == 20
            page = panel_cycle(work, session, 17)
            assert (
                page["properties"] >= 7
                and b't5.txt="Check Box runout"\xff\xff\xff' in page["frames"]
            ), page
            assert panel_cycle(work, session, 17, 13)["action"] is None
            print("Verified Box runout pause and touchscreen warning", flush=True)
            if guarded == "recover":
                assert not panel_cycle(work, session, 17, 1)["action"]
                assert status()["pause_resume"]["is_paused"]
                api(work, "gcode/script", script="SIMULATE_REFILL")
                wait(lambda: status()["idle_timeout"]["state"] in ("Idle", "Ready"))
                time.sleep(2.6)
                printctl.operate(work, "confirm-loaded")
                assert printctl.operate(work, "permit-resume") == {"accepted": True}
                assert not panel_cycle(work, session, 17)["action"]
                assert panel_cycle(work, session, 17, 1)["action"] == "resume"
                print("Verified operator-released touchscreen resume after refill", flush=True)
            else:
                assert panel_cycle(work, session, 17, 0, 53)["page"] == 53
                assert status()["pause_resume"]["is_paused"]
                assert panel_cycle(work, session, 53, 0)["action"] == "cancel"
                print("Verified touchscreen cancellation with dialog", flush=True)
        elif end == "cancel":
            assert not paused["gcode_macro M600"]["pending"]
            assert paused["plus4_handover"]["timelapse"] == {
                "filename": paused["print_stats"]["filename"],
                "frame": 1,
            }
            print("Verified native timelapse marker on the selected Studio SD file", flush=True)
            result = slicer_request(
                work,
                "/printer/objects/query?print_stats=state&display_status=progress&exclude_object",
            )
            view = result["result"]["status"]
            assert view["print_stats"]["state"] == "paused"
            assert view["display_status"]["progress"] == 0.37, view
            assert view["exclude_object"]["objects"][0]["name"] == "PART"
            print("Verified translated object definitions and native progress", flush=True)
            reporting_check(work)
            if (work / "remote").exists():
                remote_control("cancel", False)
                assert status()["pause_resume"]["is_paused"]
            history = slicer_request(work, "/server/history/list", studio=True)["result"]["jobs"]
            active = [record for record in history if record["status"] == "in_progress"]
            assert (
                len(active) == 1 and active[0]["filename"] == "test.gcode" and active[0]["exists"]
            )
            result = slicer_request(
                work,
                "/server/jsonrpc",
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "printer.objects.query",
                    "params": {"objects": {"print_stats": ["state"]}},
                },
            )
            assert result["result"]["status"]["print_stats"] == {"state": "paused"}
            if (work / "octoprint").exists():
                assert slicer_request(work, "/api/printer")["state"]["flags"]["paused"]
                assert slicer_request(work, "/api/job")["state"] == "Paused"
                assert (
                    slicer_request(work, "/api/printer/command", {"commands": ["CANCEL_PRINT"]})
                    == {}
                )
                print("Verified OctoPrint paused job and cancellation", flush=True)
            else:
                slicer_cancel(work)
            print("Verified slicer upload, paused progress and cancellation", flush=True)
        elif (work / "panel-resume").exists():
            session = accessories.panel_session()
            assert panel_cycle(work, session, 17)["properties"] >= 7
            assert not panel_cycle(work, session, 17, 1)["action"]
            assert status()["pause_resume"]["is_paused"]
            assert printctl.operate(work, "permit-resume") == {"accepted": True}
            assert not panel_cycle(work, session, 17, 1)["action"]
            assert status()["pause_resume"]["is_paused"]
            assert panel_cycle(work, session, 17, 1)["action"] == "resume"
            print("Verified single-spool touchscreen resume after fresh permission", flush=True)
        elif (work / "remote-controls").exists():
            remote_control("resume", True)
        else:
            if (work / "remote").exists():
                remote_control("resume", False)
                assert status()["pause_resume"]["is_paused"]
            printctl.operate(work, "resume-filament")
        expected = "complete" if end != "cancel" else "cancelled"
        wait(lambda expected=expected: status()["print_stats"]["state"] == expected)
        state = status()
        assert not state["virtual_sdcard"]["is_active"] and not state["pause_resume"]["is_paused"]
        assert state["extruder"]["target"] == state["heater_bed"]["target"] == 0
        if not guarded and end == "cancel":
            result = slicer_request(
                work, "/server/history/job?uid=" + active[0]["job_id"], studio=True
            )["result"]["job"]
            assert result["status"] == "cancelled" and result["end_time"] is not None
            assert result["total_duration"] >= active[0]["total_duration"]
            print("Verified retained Studio history after a native cancellation", flush=True)
            if (work / "dashboard").exists():
                cleared = slicer_request(
                    work, "/printer/gcode/script", {"script": "SDCARD_RESET_FILE"}, studio=True
                )
                assert cleared["result"] == "ok" and status()["print_stats"]["state"] == "standby"
                saved = slicer_request(
                    work, "/server/history/job?uid=" + active[0]["job_id"], studio=True
                )["result"]["job"]
                assert saved["exists"] and saved["status"] == "cancelled"
                print("Verified dashboard clear with retained job and history", flush=True)
        if end != "cancel":
            assert state["toolhead"]["position"][0] == 24
        if guarded in ("cancel", "recover"):
            # Finish and clear the native file while the panel bridge is offline.
            current = api(
                work,
                "objects/query",
                objects={"plus4_handover": ["instance"], "plus4_run_log": None},
            )
            row = current["status"]["plus4_run_log"]["recent"]
            (work / "trace-chime").touch()
            signal = {
                "instance": current["status"]["plus4_handover"]["instance"],
                "filename": state["print_stats"]["filename"],
                "sample": current["eventtime"],
            }
            for mutation in (
                {"sample": signal["sample"] - 5},
                {"filename": "tmp00000000.gcode"},
                None,
                {},
            ):
                try:
                    reply = api(work, "plus4/chime", **{**signal, **(mutation or {})})
                except RuntimeError as exc:
                    assert mutation is not None and "Klippy rejected" in str(exc)
                else:
                    assert mutation is None and reply == {"played": True}
            edges = work / "chime-edges"
            wait(lambda edges=edges: edges.exists() and len(edges.read_text().splitlines()) >= 4)
            pulses = [line.split() for line in edges.read_text().splitlines()]
            assert [int(v) for _, v in pulses] == [1, 0, 1, 0], pulses
            assert all(
                abs(float(t) - float(pulses[0][0]) - i * 0.5) < 0.01
                for i, (t, _) in enumerate(pulses)
            ), pulses
            print("Verified two bounded beeper pulses after", expected, flush=True)
            assert row[0][7] == (work / "printer_data/gcodes" / row[0][1]).stat().st_size
            assert len(row) == 1 and row[0][2] == (
                "cancelled" if end == "cancel" else "completed"
            ), row
            assert api(
                work,
                "plus4/clear_finished",
                instance=current["status"]["plus4_handover"]["instance"],
                filename=state["print_stats"]["filename"],
                sample=current["eventtime"],
            ) == {"cleared": True}
            assert status()["print_stats"]["state"] == "standby"
            for _ in range(2):
                jobs = slicer_request(work, "/server/history/list", studio=True)["result"]["jobs"]
                assert (
                    len(jobs) == 1
                    and jobs[0]["status"] == row[0][2]
                    and jobs[0]["filename"] == title.decode()
                ), jobs
                assert (
                    jobs[0]["total_duration"] == row[0][4] and jobs[0]["filament_used"] == row[0][6]
                )
            saved = work / "box-preferences" / (SHA + ".runs")

            def persisted(saved=saved, row=row):
                import json

                return saved.exists() and json.loads(saved.read_bytes()) == row

            wait(persisted, 3)
            print(
                "Verified native history after SD clear and bridge restart", row[0][2], flush=True
            )
        print("SD preflight, start, extrusion, pause and", expected, flush=True)

    wait(lambda: api(work, "plus4/ownership", action="inspect")["idle"])
    assert api(work, "plus4/ownership", action="seal") == {
        "profile": SHA,
        "idle": True,
        "sealed": True,
    }
    print("Verified final idle seal", flush=True)


STATION_CASES = (
    "standalone",
    "standalone-panel",
    "standalone-eject",
    "standalone-eject-panel",
    "standalone-eject-stuck",
    "standalone-insert",
    "standalone-insert-stuck",
    "standalone-insert-abort",
    "standalone-tags",
    "standalone-tags-boot",
    "standalone-abort",
    "standalone-slip",
    "standalone-blocked",
    "standalone-switch",
    "standalone-loss",
)

MATERIAL_CASES = {
    "material-studio": "studio-auto",
    "material-recovery": "change-loss",
    "material-abort": "auto",
    "material-slip": "auto",
    "material-first": "start-spare",
}


def simulate(payload, work, guarded):
    if guarded in ("reprint-plates", "dashboard-mapping"):
        (work / guarded).touch()
        guarded = "auto"
    if guarded == "queue-plates":
        (work / guarded).touch()
        guarded = "studio-plates"
    if guarded == "panel-plates":
        (work / guarded).touch()
        guarded = "panel-level-auto"
    if guarded == "studio-plates":
        (work / guarded).touch()
        guarded = "studio-auto"
    if guarded in STATION_CASES:
        (work / "standalone").write_text(guarded)
        if guarded == "standalone-blocked":
            (work / "end-blocked").touch()
        if guarded == "standalone-slip":
            (work / "no-grip").touch()
        (work / "materials").touch()
        guarded = "auto"
    if guarded == "reload-off":
        (work / guarded).touch()
        guarded = "spare"
    if guarded in MATERIAL_CASES:
        (work / "materials").touch()
        (work / guarded).touch()
        guarded = MATERIAL_CASES[guarded]
    if guarded in ("dashboard-cancel", "panel-warmup"):
        (work / guarded).touch()
        guarded = "dashboard-break"
    if guarded in ("dashboard-stop", "dashboard-break"):
        (work / guarded).touch()
        guarded = "dashboard"
    if guarded in ("dashboard", "octoprint"):
        (work / guarded).touch()
        guarded = False
    if guarded in (
        "power-loss-panel",
        "power-loss-panel-path",
        "power-loss-discard",
        "power-loss-panel-box",
        "power-loss-panel-lane",
    ):
        (work / guarded).touch()
        guarded = {
            "power-loss-panel-box": "power-loss-box",
            "power-loss-panel-lane": "power-loss-lane",
        }.get(guarded, "power-loss")
    exclusion = guarded == "power-loss-exclusion"
    if exclusion:
        (work / "exclude-before-loss").touch()
        guarded = "power-loss"
    box_recovery = guarded in ("power-loss-box", "power-loss-box-missing", "power-loss-spare")
    lane_recovery = guarded == "power-loss-lane"
    recovery = guarded == "power-loss" or box_recovery or lane_recovery
    uart_only = guarded == "panel-external" or (
        guarded == "power-loss" and not (work / "power-loss-panel-path").exists()
    )
    if box_recovery:
        (work / guarded).touch()
        (work / "materials").touch()
        (work / "box-recovery").touch()
        guarded = "auto"
    elif lane_recovery:
        (work / guarded).touch()
        (work / "power-loss").touch()
        guarded = "recover"
    elif recovery:
        (work / guarded).touch()
        guarded = False
    elif uart_only:
        (work / guarded).touch()
        guarded = "panel-resume"
    if guarded == "panel-resume":
        (work / guarded).touch()
        guarded = False
    if guarded == "remote-controls":
        (work / "remote-controls").touch()
        guarded = "remote"
    if guarded in ("remote", "remote-auto"):
        (work / "remote").touch()
        guarded = "auto" if guarded == "remote-auto" else False
    if guarded == "dashboard-level":
        (work / guarded).touch()
        guarded = "prepare"
    if guarded in ("panel-adjust", "panel-heated"):
        (work / guarded).touch()
        guarded = "panel-level"
    if guarded in ("panel-level", "panel-level-auto"):
        (work / "panel-level").touch()
        guarded = "prepare-auto" if guarded == "panel-level-auto" else "prepare"
    if guarded in ("prepare", "prepare-auto"):
        (work / "prepare").touch()
        guarded = "auto" if guarded == "prepare-auto" else False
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
    if guarded in (
        "client-restarts",
        "panel-restarts",
        "dashboard-restarts",
        "panel-accounts",
        "panel-updates",
        "host-store",
    ):
        (work / guarded).touch()
        guarded = False
    if guarded == "dashboard-tune":
        (work / guarded).touch()
        guarded = False
    if guarded == "dashboard-manual":
        (work / guarded).touch()
        guarded = False
        profile["chamber"] = True
        profile["calibration"]["heater_generic chamber"] = {"pid_kp": 12, "pid_ki": 1, "pid_kd": 40}
    if guarded == "box-air":
        (work / guarded).touch()
        guarded = False
    options = {"slot": "slot0", "panel": "2.1.3"} if guarded else {}
    if (work / "box-air").exists():
        options.update(box_environment=True, box_air_test=True)
    if guarded and (work / "prepare").exists():
        options["box_environment"] = True
    if any(
        (work / name).exists()
        for name in (
            "panel-warmup",
            "panel-restarts",
            "panel-accounts",
            "panel-updates",
            "host-store",
            "power-loss-panel",
            "power-loss-panel-path",
            "power-loss-discard",
            "panel-level",
            "panel-resume",
            "dashboard-tune",
            "dashboard-manual",
        )
    ):
        options["panel"] = "2.1.3"
    if guarded == "recover":
        options["feed"] = {
            "slot": "slot0",
            "machine": "b" * 32,
            "box": BOX,
            "rotation_distance": 13.6,
            "invert_dir": False,
            "step_mm": 0.25,
            "gap_mm": 1,
            "path_max_mm": 1,
            "total_max_mm": 2,
            "trace_sha256": "c" * 64,
        }
    if guarded:
        options["source"] = printing.trace_source("b" * 32, BOX, "slot0")
    if guarded in (*AUTOMATIC, "colour"):
        service = {
            "entry": [10, 10],
            "approach": [12, 10],
            "cut": [13, 10],
            "chute": [10, 15],
            "brush_start": [11, 15],
            "brush_end": [14, 15],
            "z": 1,
            "purge_mm": 1.0,
            "wipes": 2,
            "clearance": [9, 9, 16, 16],
        }
        lanes = {
            s: {
                "slot": s,
                "rotation_distance": 13.6,
                "invert_dir": False,
                "step_mm": 0.25,
                "gap_mm": 1,
                "path_max_mm": 1,
                "total_max_mm": 2,
            }
            for s in ("slot0", "slot1")
        }
        options["colours"] = {
            "tools": {"T0": "slot0", "T1": "slot1"},
            "service": service,
            "hotend": 205,
            "park_mm": 0.25,
            "lanes": lanes,
        }
        if guarded != "colour":
            options["colours"]["automatic"] = {"release_mm": 0.5, "engage_mm": 0.5}
            if (work / "materials").exists():
                options["colours"]["automatic"]["materials"] = {
                    "T0": {
                        "filament_id": "PLA01",
                        "hotend": 205,
                        "min_temp": 190,
                        "max_temp": 220,
                        "purge_mm": 1,
                    },
                    "T1": {
                        "filament_id": "PLA02",
                        "hotend": 215,
                        "min_temp": 200,
                        "max_temp": 230,
                        "purge_mm": 1.5,
                    },
                }
            if (work / "standalone").exists():
                if (work / "standalone").read_text() == "standalone-switch":
                    options["colours"]["automatic"]["purge_by_tool_mm"] = {"T1": {"T0": 2}}
                if (work / "standalone").read_text().startswith("standalone-insert"):
                    lanes["slot1"]["total_max_mm"] = 7
                    options["colours"]["automatic"]["insert_mm"] = {"slot1": 0.75}
                if (work / "standalone").read_text().startswith("standalone-eject"):
                    options["colours"]["automatic"]["eject_mm"] = {"slot1": 0.75}
                options["colours"]["automatic"]["standalone"] = {
                    "area": [8, 8, 25, 25],
                    "travel_z": 4,
                }
            if (work / "prepare").exists():
                options["colours"]["automatic"]["prepare"] = {
                    "area": [8, 8, 292, 292],
                    "travel_z": 8,
                }
            for limits in lanes.values():
                limits["gap_mm"] = 0.5
            if guarded == "spare":
                options["colours"]["automatic"].update(
                    spares={"T0": "slot2", "T1": "slot3"}, motion_distance=10
                )
                for slot in ("slot2", "slot3"):
                    lanes[slot] = dict(lanes["slot0"], slot=slot)
            if guarded == "studio-auto":
                (work / guarded).touch()
                options["colours"]["automatic"].update(
                    transit={"area": [8, 8, 25, 25], "travel_z": 17},
                    end_unload={"area": [8, 8, 100, 292], "travel_z": 17},
                )
            if guarded in END_UNLOAD:
                options["colours"]["automatic"]["end_unload"] = {
                    "area": [8, 8, 25, 25],
                    "travel_z": 4,
                }
                (work / guarded).touch()
            if guarded in (
                "runout",
                "blocked-tail",
                "cascade",
                "end-spare",
                *CHANGE_RUNOUT,
                *SPARE_LOSS,
            ):
                options["colours"]["automatic"].update(
                    spares={"T0": "slot2"},
                    motion_distance=10,
                    runout={
                        "area": [8, 8, 25, 25],
                        "travel_z": 4,
                        "path_max_mm": 1,
                        "tail_min_mm": 0.5,
                        "tail_max_mm": 1.5,
                    },
                )
                lanes["slot2"] = dict(lanes["slot0"], slot="slot2")
            if guarded in CHANGE_RUNOUT:
                options["colours"]["automatic"]["purge_by_tool_mm"] = {
                    "T0": {"T1": 2},
                    "T1": {"T0": 1.25},
                }
            if guarded in ("park-loss", "start-spare"):
                options["colours"]["automatic"]["spares"] = {"T1": "slot2"}
                lanes["slot2"] = dict(lanes["slot0"], slot="slot2")
            if guarded in (
                "cascade",
                "outside",
                "relative",
                "slow-sd",
                "park-loss",
                *CHANGE_RUNOUT,
            ):
                options["colours"]["automatic"]["transit"] = {"area": [8, 8, 25, 25], "travel_z": 4}
            if guarded in ("cascade", *SPARE_LOSS):
                options["colours"]["automatic"]["spares"] = {"T0": ["slot2", "slot3"]}
                lanes["slot3"] = dict(lanes["slot0"], slot="slot3")
            if guarded in SPARE_LOSS:
                (work / "spare-loss").touch()
            if guarded in ("no-grip", "blocked-tail", "spare-bounce"):
                (work / guarded).touch()
    if box_recovery:
        auto = options["colours"]["automatic"]
        auto["transit"] = {"area": [8, 8, 25, 25], "travel_z": 9}
        if (work / "power-loss-spare").exists():
            auto["spares"] = {"T1": "slot2"}
            lanes["slot2"] = dict(lanes["slot1"], slot="slot2")
    if recovery:
        options["power_loss"] = True
    config = candidate.print_config(work, profile, "none" if uart_only else BOX, SHA, **options)
    if (work / "standalone").exists() and (work / "standalone").read_text().startswith(
        ("standalone-tags", "standalone-insert")
    ):
        with config.open("a") as f:
            f.write("reader_map: 1212\nautomatic_tags: True\n")
    if guarded == "cancel":
        from unofficial.box.config import render_config

        drive = next(
            block
            for block in render_config([BOX], bench_drives=True).split("\n\n")
            if block.startswith("[plus4_box_drive plus4_lane0]")
        )
        with config.open("a") as out:
            out.write("\n" + drive + "\n")
    job = work / "test.gcode"
    job.write_text(
        "PRINT_START BED=50 HOTEND=205\nG90\nM83\nG1 X20 Y20 E0.1 F600\n"
        + ("G4 P600\n" if guarded else "M600\n")
        + "G1 X24 E0.2 F600\nPRINT_END\n"
    )
    if (work / "dashboard-tune").exists():
        job.write_text(
            "PRINT_START BED=50 HOTEND=205\nG90\nM83\nG1 X20 Y20 E0.1 F600\n"
            "EXCLUDE_OBJECT_DEFINE NAME=CUBE_0\nEXCLUDE_OBJECT_DEFINE NAME=LID.STL_1\n"
            + "G4 P10\n" * 52
            + "EXCLUDE_OBJECT_START NAME=CUBE_0\n"
            + "".join(f"G1 X{x} E0.1 F600\n" for x in range(21, 27))
            + "EXCLUDE_OBJECT_END NAME=CUBE_0\nEXCLUDE_OBJECT_START NAME=LID.STL_1\n"
            "G1 X40 E0.2 F600\nSIMULATE_EXCLUSION\nEXCLUDE_OBJECT_END NAME=LID.STL_1\n"
            "EXCLUDE_OBJECT_START NAME=CUBE_0\nG1 X24 E0.2 F600\n"
            "EXCLUDE_OBJECT_END NAME=CUBE_0\nPRINT_END\n"
        )
    if guarded in (*AUTOMATIC, "colour"):
        job.write_text(
            "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM82\nG1 X10 Y10 E0.1 F600\nT1\nT1\nG1 X10 Y10 E0.2 F600\nT0\nG1 X24 Y10 E0.3 F600\nPRINT_END\n"
        )
        if guarded in ("runout", "blocked-tail", "end-spare", *SPARE_LOSS):
            job.write_text(
                "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM82\nG1 X20 Y20 Z1.5 E0.1 F600\nSIMULATE_LOSS LANE=0\nT0\nG1 X24 E0.3 F600\nPRINT_END\n"
            )
        if guarded in END_UNLOAD and guarded != "end-spare":
            x = 26 if guarded == "end-outside" else 24
            job.write_bytes(
                (
                    "; café\r\nPRINT_START BED=50 HOTEND=205\r\nT0\r\nG90\r\nM83\r\n"
                    f"G1 X{x} Y20 Z1.5 E0.1 F600\r\nEND_PRINT ; test\r\n; footer\r\n"
                ).encode()
            )
        if guarded == "start-spare":
            job.write_text(
                "PRINT_START BED=50 HOTEND=205\nSET_PRINT_STATS_INFO TOTAL_LAYER=1\nM83\nT1\nG90\nG1 X24 Y20 Z1.5 E0.1 F600\nPRINT_END\n"
            )
        if guarded == "outside":
            job.write_text(
                "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM82\nG1 X26 Y20 Z1.5 E0.1 F600\nT1\nPRINT_END\n"
            )
        if guarded in ("relative", "slow-sd", "park-loss"):
            if guarded != "relative":
                (work / guarded).touch()
            lane = 2 if guarded == "park-loss" else 1
            job.write_text(
                "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM83\nG1 X20 Y20 Z1.5 E0.1 F600\n"
                f"G91\nT1\nSIMULATE_CHECK X=20 E=0.1 LANE={lane}\nG1 X4 E0.2 F600\nPRINT_END\n"
            )
        if guarded in CHANGE_RUNOUT:
            (work / "change-loss").touch()
            if guarded == "change-blocked":
                (work / "blocked-tail").touch()
            job.write_text(
                "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM82\nG1 X20 Y20 Z1.5 E0.1 F600\n"
                "T1\nT1\nSIMULATE_CHECK X=20 E=0.1 RAW_E=5.1 LANE=1\nG1 X21 E0.2 F600\n"
                "T0\nSIMULATE_CHECK X=21 E=0.2 RAW_E=6.7 LANE=2\nG1 X24 E0.3 F600\nPRINT_END\n"
            )
        if guarded == "cascade":
            job.write_text(
                "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM82\nG1 X20 Y20 Z1.5 E0.1 F600\n"
                "T1\nT1\nSIMULATE_CHECK X=20 E=0.1 LANE=1\nG1 X21 E0.2 F600\n"
                "T0\nSIMULATE_CHECK X=21 E=0.2 LANE=0\nG1 X22 E0.3 F600\n"
                "SIMULATE_LOSS LANE=0\nT0\nSIMULATE_CHECK X=22 E=0.3 LANE=2\nG1 X23 E0.4 F600\n"
                "SIMULATE_LOSS LANE=2\nT0\nSIMULATE_CHECK X=23 E=0.4 LANE=3\nG1 X24 E0.5 F600\nPRINT_END\n"
            )
        if guarded in ("spare", "active-loss"):
            lane = 1 if guarded == "spare" else 0
            job.write_text(job.read_text().replace("T1\nT1", f"SIMULATE_LOSS LANE={lane}\nT1\nT1"))
    if (work / "material-first").exists():
        job.write_text(job.read_text().replace("HOTEND=205", "HOTEND=215"))
    if box_recovery:
        job.write_text(
            "PRINT_START BED=50 HOTEND=205\nT0\nG90\nM82\nSET_PRINT_STATS_INFO TOTAL_LAYER=4\n"
            "G1 X20 Y20 Z1.5 E0.1 F600\nT1\nG1 X21 Y20 Z1.5 E0.2 F600\nM400\nSET_PRINT_STATS_INFO CURRENT_LAYER=2\n"
            "G1 X22 E0.25 F600\nPAUSE\nG1 X23 E0.3 F600\nT0\nG1 X24 E0.4 F600\nPRINT_END\n"
        )
    elif recovery:
        job.write_text(
            "PRINT_START BED=50 HOTEND=205\nG90\nM82\nSET_PRINT_STATS_INFO TOTAL_LAYER=4\n"
            "EXCLUDE_OBJECT_DEFINE NAME=Part CENTER=20,20 POLYGON=[[18,18],[20,23],[22,18]]\n"
            "EXCLUDE_OBJECT_START NAME=Part\nG1 X25 Y32 Z3 E0.2 F900\nM106 S120\nM106 P2 S70\nM106 P3 S55\nM107 P3\nM400\nSET_PRINT_STATS_INFO CURRENT_LAYER=2\n"
            "G1 X26 E0.25 F600\nPAUSE\nG1 X40 E0.3 F600\nEXCLUDE_OBJECT_END NAME=Part\nPRINT_END\n"
        )
    host = work / "klippy"
    shutil.copytree(
        payload / "host/klipper/klippy", host, ignore=shutil.ignore_patterns("*.so", "*.pyc")
    )
    (host / "extras/plus4_handover.py").write_text(
        "from unofficial.handover.rehearsal import load_config\nfrom unofficial.handover.feed import drive as load_config_prefix\n"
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
        if board != "box" or not uart_only:
            args += ["-d", prefix + str(payload / "replay" / f"plus4-{board}-klipper.dict")]
    for boot in range(2 if recovery else 1):
        if boot:
            # Recreate the lost runtime selection. Only the private state survives.
            jobs = list((work / "printer_data/gcodes").glob("tmp*.gcode"))
            assert len(jobs) == 1
            jobs[0].unlink()
            job.unlink()
            (work / "rebooted").touch()
            (work / "klippy.sock").unlink(missing_ok=True)
            (work / "tty").unlink(missing_ok=True)
        with subprocess.Popen(
            [*args, str(config)],
            cwd=work,
            env=dict(
                os.environ, HOME=str(work), PYTHONPATH=str(Path(__file__).resolve().parents[2])
            ),
        ) as proc:
            try:
                exercise(work, proc, guarded)
            finally:
                if recovery and not boot:
                    proc.kill()
                else:
                    proc.terminate()
    if uart_only:
        assert not (work / "packets-mcu_box1").exists()
        assert all((work / name).stat().st_size > 0 for name in ("packets", "packets-U_1"))
        print("Verified only mainboard and toolhead packet streams", flush=True)
        return
    from unofficial.simulate import _box_messages, box_parser

    protocol, parser = box_parser(work / "packets", payload / "replay")
    drives, directions, steps = {}, {}, {}
    fans = {}
    pulses = {key: [] for key in ("PA4", "PA5", "PA6")}
    for name, params in _box_messages(protocol, parser, (work / "packets-mcu_box1").read_bytes()):
        if (work / "box-air").exists():
            assert params.get("pin") != "PA3"
            if name == "config_digital_out" and params["pin"] in pulses:
                assert params["value"] == params["default_value"] == 0
                assert params["max_duration"] == 2 * 84000000
                fans[params["oid"]] = params["pin"]
            if name == "queue_digital_out" and params["oid"] in fans:
                pulses[fans[params["oid"]]].append((params["clock"], params["on_ticks"]))
        if name == "config_stepper":
            drives[params["oid"]] = params["step_pin"]
        elif name == "set_next_step_dir":
            directions[params["oid"]] = params["dir"]
        elif name == "queue_step":
            oid = params["oid"]
            key = drives[oid], directions.get(oid, 0)
            steps[key] = steps.get(key, 0) + params["count"]
    if (work / "box-air").exists():
        assert not steps
        for ticks in pulses.values():
            assert [v for _, v in ticks] == [1, 0], pulses
            assert (ticks[1][0] - ticks[0][0]) % 2**32 == 84000000, ticks
        print("Verified retained Box fan packets without heater assignment", flush=True)
        return
    if guarded in AUTOMATIC:
        expected = {("PC14", 1): 236, ("PC14", 0): 176, ("PB9", 1): 236}
        if guarded in END_UNLOAD:
            expected = {("PC14", 1): 236}
            if guarded == "start-spare":
                expected = {("PC12", 1): 236, ("PC12", 0): 176}
            if guarded == "end-spare":
                expected.update({("PC12", 1): 236, ("PC12", 0): 176})
            if guarded in ("end-normal", "end-rebound"):
                expected[("PC14", 0)] = 176
            if guarded == "end-blocked":
                expected[("PC14", 0)] = 118
        if guarded == "park-loss":
            expected = {("PC14", 1): 236, ("PC14", 0): 176, ("PC12", 1): 236}
        if guarded == "studio-auto":
            expected[("PB9", 0)] = 176
        if (work / "material-abort").exists() or (work / "material-slip").exists():
            expected[("PB9", 1)] = 118
        elif guarded == "auto":
            expected.update({("PC14", 1): 472, ("PB9", 0): 176})
        if guarded == "spare":
            expected = {("PC12", 1): 472, ("PC12", 0): 176, ("PC8", 1): 236, ("PC8", 0): 176}
        if guarded == "runout":
            expected = {("PC14", 1): 236, ("PC12", 1): 236}
        if guarded == "spare-loss":
            expected = {("PC14", 1): 236, ("PC8", 1): 236}
        if guarded == "change-loss":
            expected = {("PC14", 1): 236, ("PB9", 1): 236, ("PB9", 0): 176, ("PC12", 1): 236}
        if guarded == "cascade":
            expected.update({("PC14", 1): 472, ("PB9", 0): 176, ("PC12", 1): 236, ("PC8", 1): 236})
        if guarded in ("active-loss", "blocked-tail", "change-blocked", "spare-bounce", "outside"):
            expected = {("PC14", 1): 236}
        if (work / "standalone").exists():
            expected = {
                "standalone": {("PB9", 1): 236, ("PB9", 0): 176},
                "standalone-panel": {("PB9", 1): 236, ("PB9", 0): 176},
                "standalone-eject": {("PB9", 0): 118},
                "standalone-eject-stuck": {("PB9", 0): 176},
                "standalone-insert": {("PB9", 1): 354, ("PB9", 0): 354},
                "standalone-insert-stuck": {("PB9", 1): 176},
                "standalone-insert-abort": {},
                "standalone-tags": {},
                "standalone-tags-boot": {},
                "standalone-eject-panel": {("PB9", 1): 236, ("PB9", 0): 294},
                "standalone-abort": {("PB9", 1): 118},
                "standalone-slip": {("PB9", 1): 236},
                "standalone-blocked": {("PB9", 1): 236, ("PB9", 0): 118},
                "standalone-loss": {("PB9", 1): 236},
                "standalone-switch": {("PB9", 1): 236, ("PB9", 0): 176, ("PC14", 1): 236},
            }[(work / "standalone").read_text()]
        if (work / "reload-off").exists():
            expected = {}
        if box_recovery:
            pin = "PC12" if (work / "power-loss-spare").exists() else "PB9"
            expected = (
                {}
                if (work / "power-loss-box-missing").exists()
                else {(pin, 1): 236, (pin, 0): 176, ("PC14", 1): 236}
            )
        assert steps == expected, steps
    elif lane_recovery:
        assert not steps, steps
        print("Verified recovery after fresh single-lane confirmation", flush=True)
    elif guarded == "colour":
        assert steps == {(pin, d): n for pin in ("PC14", "PB9") for d, n in ((0, 176), (1, 118))}, (
            steps
        )
    else:
        assert steps == ({("PC14", 1): 118} if guarded else {}), steps
    print("Verified Box step packets", steps, flush=True)
    for suffix in ("", "-U_1", "-mcu_box1"):
        assert (work / ("packets" + suffix)).stat().st_size > 0


if __name__ == "__main__":
    for guarded in (
        *AUTOMATIC,
        *MATERIAL_CASES,
        "studio-plates",
        "queue-plates",
        "dashboard-mapping",
        "reprint-plates",
        "panel-plates",
        *STATION_CASES,
        "reload-off",
        "colour",
        False,
        "cancel",
        "recover",
        "prepare",
        "prepare-auto",
        "panel-adjust",
        "box-air",
        "panel-heated",
        "panel-level",
        "panel-level-auto",
        "remote",
        "remote-controls",
        "dashboard",
        "octoprint",
        "dashboard-stop",
        "dashboard-break",
        "dashboard-cancel",
        "dashboard-manual",
        "client-restarts",
        "dashboard-restarts",
        "panel-accounts",
        "panel-updates",
        "panel-restarts",
        "dashboard-level",
        "dashboard-tune",
        "panel-warmup",
        "panel-resume",
        "panel-external",
        "power-loss",
        "power-loss-panel",
        "power-loss-panel-path",
        "power-loss-panel-box",
        "power-loss-panel-lane",
        "power-loss-discard",
        "power-loss-exclusion",
        "power-loss-lane",
        "power-loss-box",
        "power-loss-box-missing",
        "power-loss-spare",
        "remote-auto",
    ):
        with tempfile.TemporaryDirectory() as tmp:
            simulate(Path(sys.argv[1]).resolve(), Path(tmp), guarded)
