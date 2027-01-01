"""Supervised SD tool changes for a calibrated Plus4 service station."""

import json
import logging
import re
import uuid

from unofficial.printer.service import ServicePath

BOX = "plus4_box box1"
SWITCH = "filament_switch_sensor filament"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def exchange(motor, tool, reactor, observe, limits, park, loading):
    """One drive at a time. Require a separate encoder-backed transition at each switch."""
    direction = 1 if loading else -1
    last_edge = travel = 0
    second = False
    previous = reactor.monotonic()

    def advance(target):
        nonlocal previous
        motor.do_move(direction * target, speed=4.0, accel=20.0, sync=True)
        tool.wait_moves()
        reactor.pause(reactor.monotonic() + 0.15)
        now = reactor.monotonic()
        require(0 <= now - previous < 2, "Lost supervision during exchange")
        previous = now
        return observe()

    try:
        motor.do_set_position(0)
        path, inlet, baseline = observe()
        require(path == inlet == (not loading), "Unexpected initial path")
        edges = baseline
        while True:
            target = travel + limits["step_mm"]
            reserve = 0 if loading else park
            require(target + reserve <= limits["total_max_mm"], "Exceeded total lane travel")
            if loading and not second:
                require(target <= limits["path_max_mm"], "Exceeded shared path travel")
            require(target - last_edge <= limits["gap_mm"], "Encoder stalled")
            path, inlet, count = advance(target)
            travel = target
            require(count >= edges, "Encoder reset")
            if count > edges:
                last_edge, edges = travel, count
            first, final = (path, inlet) if loading else (not inlet, not path)
            require(not final or second, "Switches changed out of order")
            require(first or not second, "Lost first switch")
            if first and not second:
                require(edges > baseline, "First switch without motion")
                second, baseline = True, edges
            elif final:
                require(edges > baseline, "Second switch without motion")
                break
        if not loading:
            # Once clear of the path the encoder may no longer see the tip.
            # Use only the independently measured parking stroke.
            remaining = park
            while remaining > 0:
                step = min(remaining, limits["step_mm"])
                travel += step
                path, inlet, count = advance(travel)
                require(count >= edges, "Encoder reset")
                edges = count
                require(not path and not inlet, "Path occupied while parking")
                remaining -= step
    finally:
        motor.do_enable(False)


class Colours:
    def __init__(self, config, devices):
        self.devices = devices
        self.profile = json.loads(config.get("colours"))
        self.path = ServicePath(self.profile["service"])
        self.printer = config.get_printer()
        self.lookup = self.printer.lookup_object
        self.reactor = self.printer.get_reactor()
        self.gcode = self.lookup("gcode")
        self.guard = self.lookup("plus4_box_guard")
        self.tools = self.lookup("plus4_tools")
        self.job = self.lookup("plus4_job")
        self.sd = self.lookup("virtual_sdcard")
        self.phase = "idle"
        self.completed = 0
        self.reason = self.file = self.ticket = self.client = None
        self.abort = self.arming = False
        self.last = -1
        self.lookup("webhooks").register_endpoint("plus4/colour", self.handle)
        self.printer.register_event_handler("klippy:ready", self.ready)

    def ready(self):
        self.tool = self.lookup("toolhead")
        self.reactor.register_timer(self.poll, self.reactor.NOW)

    def status(self):
        return {
            "phase": self.phase,
            "ticket": self.ticket,
            "changes": self.completed,
            "reason": self.reason,
        }

    def handle(self, req):
        action = req.get_str("action")
        now = self.reactor.monotonic()
        sample = req.get_float("sample")
        if (
            req.get_str("instance") != self.devices.instance
            or not self.last < sample <= now
            or now - sample >= 2
        ):
            raise req.error("Stale colour request")
        self.last = sample
        if action == "abort-change":
            if self.phase in ("idle", "ended", "fault", "printing"):
                raise req.error("No active tool change")
            self.abort = True
            req.send(self.status())
            return
        mutex = self.gcode.get_mutex()
        if mutex.test():
            raise req.error("Command in progress")
        with mutex:
            if action == "start-colour":
                name = req.get_str("filename")
                if (
                    not re.fullmatch(r"tmp[a-z0-9_]+\.gcode", name)
                    or self.sd.current_file is not None
                    or self.phase not in ("idle", "ended")
                    or self.guard.slot != self.profile["tools"]["T0"]
                ):
                    raise req.error("Check the staged job and initial tool")
                self.gcode.run_script_from_command("SDCARD_PRINT_FILE FILENAME=" + name)
                self.file = self.job.selected
                self.abort = False
                self.reason = None
                self.completed = 0
                self.phase = "printing"
            else:
                expected = {"check_cut": "transfer", "check_load": "purge"}.get(self.phase)
                if not expected or action != expected or req.get_str("ticket") != self.ticket:
                    raise req.error("Check the current change and confirmation")
                self.ticket = None
                self.client = req.get_client_connection()
                try:
                    if action == "transfer":
                        self.transfer()
                    else:
                        self.purge()
                except Exception as exc:
                    self.fail(exc)
                    raise req.error("Colour change failed. Inspect the printer.") from exc
                finally:
                    self.client = None
            req.send(self.status())

    def fail(self, exc):
        self.reason = str(exc) if isinstance(exc, ValueError) else "Service operation failed"
        self.ticket = None
        self.phase = "fault"
        logging.getLogger(__name__).error("Colour change stopped: %s", exc)
        if (
            self.file is not None
            and self.sd.current_file is self.file
            and not self.printer.is_shutdown()
        ):
            try:
                self.gcode.run_script_from_command("CANCEL_PRINT")
            except Exception:
                self.lookup("heaters").turn_off_all_heaters()
                logging.getLogger(__name__).exception("Check cancellation and heater state")

    def poll(self, eventtime):
        now = self.reactor.monotonic()
        if self.phase in ("idle", "ended", "fault") or self.gcode.get_mutex().test():
            return now + 0.2
        if self.sd.current_file is not self.file or self.file is None:
            self.phase = "ended"
            self.ticket = self.file = None
            return now + 0.2
        if self.phase == "printing" and not self.tools.pending and not self.abort:
            return now + 0.2
        with self.gcode.get_mutex():
            try:
                require(not self.abort, "Change interrupted")
                if self.phase == "printing":
                    self.phase = "settling"
                    self.deadline = now + 30
                require(now < self.deadline, "Change timed out")
                if self.phase == "settling":
                    if self.tools._same_pause(now):
                        self.begin()
                else:
                    self.check()
                    settled = self.tools._same_pause(now)
                    if (
                        self.phase == "stabilizing"
                        and settled
                        and self.tools.get_status(now)["change_stage"] == "confirm"
                    ):
                        self.prompt("check_load")
                    elif self.phase == "returning" and settled:
                        self.check_station()
                        self.gcode.run_script_from_command("RESUME CONFIRM=FILAMENT_CHANGED")
                        self.completed += 1
                        self.phase = "printing"
            except Exception as exc:  # noqa: BLE001 - never let a timer fault silently leave a hot paused job
                self.fail(exc)
        return self.reactor.monotonic() + 0.2

    def prompt(self, phase):
        self.phase = phase
        self.ticket = uuid.uuid4().hex
        self.deadline = self.reactor.monotonic() + 120

    def begin(self):
        self.origin = self.tools.source_slot
        self.dest = self.tools.mapping[self.tools.pending]
        self.position = self.sd.file_position
        self.pause = self.guard.stats.last_pause_time
        box = self.lookup(BOX).get_status(self.reactor.monotonic())
        require(
            self.guard.slot == self.origin
            and self.guard.token is not None
            and self.guard.token[1][0] == self.tools.source_changes == box["path_changes"],
            "Original path changed before cutting",
        )
        self.counters = list(box["lane_changes"])
        self.before = box["path_changes"]
        self.phase = "cutting"
        self.deadline = self.reactor.monotonic() + 180
        self.check_station()
        self.stroke("cut")
        self.prompt("check_cut")

    def check(self):
        from extras.plus4_job import _stamp

        now = self.reactor.monotonic()
        require(
            not self.abort
            and (self.client is None or not self.client.is_closed())
            and now < self.deadline
            and self.printer.get_state_message()[1] == "ready",
            "Interrupted or expired change",
        )
        require(
            self.sd.current_file is self.file is self.job.selected
            and not self.sd.is_active()
            and self.sd.file_position == self.position
            and _stamp(self.file) == self.job.stamp
            and self.tools.job == self.guard.stats.print_start_time
            and self.tools.job is not None
            and self.pause is not None
            and self.pause == self.guard.stats.last_pause_time
            and self.guard.pause.is_paused is True
            and self.guard.pause.pause_command_sent is True
            and self.guard.pause.sd_paused is True
            and self.tools.mapping.get(self.tools.pending) == self.dest
            and self.tools.m600.get_status(now)["pending"] is True,
            "Paused job changed",
        )
        heater = self.lookup("extruder").get_status(now)
        target = self.profile["hotend"]
        require(
            self.tool.get_status(now)["homed_axes"] == "xyz"
            and heater["can_extrude"] is True
            and heater["target"] == target
            and abs(heater["temperature"] - target) <= 5,
            "Check homing and hotend temperature",
        )
        box = self.lookup(BOX).get_status(now)
        switch = self.lookup(SWITCH).get_status(now)
        path = box["path_occupied"]
        inlet = switch["filament_detected"]
        changes = box["path_changes"] - self.before
        require(
            box["online"] is True
            and switch["enabled"] is True
            and type(path) is bool
            and type(inlet) is bool
            and box["auto_insert"] is False
            and box["motion_mode"] == "polling"
            and len(box["present"]) == len(box["lane_changes"]) == 4
            and all(type(v) is bool for v in box["present"])
            and all(
                type(n) is int and n >= 0
                for n in (*box["lane_changes"], box["path_changes"], box["motion_edges"])
            )
            and box["lane_changes"] == self.counters
            and all(box["present"][int(s[-1])] is True for s in (self.origin, self.dest)),
            "Box offline or spool changed",
        )
        if self.phase in ("cutting", "check_cut"):
            require(
                path
                and inlet
                and changes == 0
                and self.guard.slot == self.origin
                and not self.guard.reason,
                "Original lane lost",
            )
        elif self.phase in ("unloading", "loading"):
            self.at(self.path.points["entry"])
            expected = (0 if path else 1) if self.phase == "unloading" else (2 if path else 1)
            require(
                changes == expected and self.guard.reason in (None, "changed", "path", "filament"),
                "Unexpected transition during exchange",
            )
        else:
            require(changes == 2 and path and inlet, "Replacement path lost")
            if self.phase in ("stabilizing", "check_load", "returning"):
                self.at(self.path.points["entry"])
            if self.phase in ("purging", "returning"):
                require(
                    self.guard.slot == self.dest and not self.guard.reason, "Replacement guard lost"
                )
        return path, inlet, box["motion_edges"]

    def check_station(self):
        self.check()
        self.at(self.path.points["entry"])

    def at(self, xy):
        pos = self.tool.get_position()
        require(
            all(abs(a - b) < 0.001 for a, b in zip(pos[:3], (*xy, self.path.z))),
            "Expected the measured service position",
        )

    def stroke(self, stage):
        previous = self.path.points["entry"]
        for point, amount in self.path.route(stage):
            self.check()
            self.at(previous)
            while True:
                increment = min(amount, 1.0)
                self.tool.manual_move(
                    [*point, self.path.z, self.tool.get_position()[3] + increment],
                    1.0 if increment else 5.0,
                )
                self.tool.wait_moves()
                self.check()
                self.at(point)
                amount -= increment
                if amount <= 0:
                    break
            previous = point
        self.check_station()

    def transfer(self):
        self.check_station()
        self.deadline = self.reactor.monotonic() + 2400
        for slot, loading in ((self.origin, False), (self.dest, True)):
            self.phase = "loading" if loading else "unloading"
            motor = self.lookup("plus4_handover plus4_lane" + slot[-1])
            exchange(
                motor,
                self.tool,
                self.reactor,
                self.check,
                self.profile["lanes"][slot],
                self.profile["park_mm"],
                loading,
            )
        self.phase = "stabilizing"
        self.deadline = self.reactor.monotonic() + 30

    def purge(self):
        self.check_station()
        require(
            self.tools.get_status(self.reactor.monotonic())["change_stage"] == "confirm",
            "Unstable replacement",
        )
        self.arming = True
        try:
            self.gcode.run_script_from_command(
                "PLUS_FOUR_BOX_ARM SLOT=" + self.dest + " CONFIRM=LOADED"
            )
        finally:
            self.arming = False
        self.devices.slot = self.dest
        self.phase = "purging"
        self.deadline = self.reactor.monotonic() + 240
        self.stroke("purge")
        self.phase = "returning"
        self.deadline = self.reactor.monotonic() + 30
