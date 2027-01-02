"""Box lane service away from the SD worker, on the Klippy reactor."""

if __package__:
    from . import printing, runout
    from .printing import require
else:
    import printing
    import runout
    from printing import require

BOX = "plus4_box box1"


def check_panel(c, panel, now):
    if panel is None:
        return
    require(
        panel
        and c.devices.panel == "2.1.3"
        and c.devices.state == "connected"
        and c.lookup("plus4_panel").get_status(now)
        == {"profile": "2.1.3", "instance": panel, "job": 0},
        "Box service panel disconnected or changed",
    )


class Station:
    """An explicitly requested lane, never an automatically chosen spare."""

    def __init__(self, c, slot, loading, stamp, now, *, panel=None, evidence=None, eject=False):
        require(
            c.automatic
            and "standalone" in c.automatic
            and slot in c.profile["lanes"]
            and c.phase in ("idle", "ended")
            and not c.tools.pending
            and c.sd.current_file is None
            and c.devices.preparation["phase"] in ("idle", "complete", "started")
            and not c.guard.pause.pause_command_sent
            and printing.idle(c.printer),
            "Expected a commissioned lane and a cold idle printer",
        )
        self.eject = eject
        self.parked = eject and c.guard.slot is None
        if eject:
            require(
                not loading and slot in c.automatic.get("eject_mm", {}), "Uncommissioned eject lane"
            )
            printing.check_eject(c.profile)
            require(self.parked or c.guard.slot == slot, "Unload the guarded lane first")
        self.requested = slot
        self.previous = c.guard.slot if loading else None
        if self.previous:
            require(
                self.previous in c.profile["lanes"] and self.previous != slot,
                "Expected a different commissioned lane",
            )
            slot, loading = self.previous, False
        self.c, self.slot, self.loading = c, slot, loading
        self.logical_tool = c.owner(slot)
        self.stamp = stamp
        self.points = runout.itinerary(
            c.automatic["standalone"],
            tuple(c.tool.get_position()[:3]),
            (*c.path.points["entry"], c.path.z),
        )
        self.check_start(now)
        if loading or self.parked:
            c.clear_supply(now)
        else:
            tokens, _ = c.guard._read(now)
            require(
                c.guard.slot == c.devices.slot == c.tools.mapping[self.logical_tool] == slot
                and c.guard.token is not None
                and tokens.get(slot) == c.guard.token
                and not c.guard.reason
                and c.guard.stable_since is not None
                and now - c.guard.stable_since >= 2,
                "Unload only the stable guarded lane",
            )
        box = c.lookup(BOX)
        data = box.get_status(now)
        require(
            box.changed is not None
            and now - box.changed >= 2
            and data["present"][int(slot[-1])] is True
            and data["present"][int(self.requested[-1])] is True,
            "Check spool and stable Box",
        )
        self.panel = panel
        if panel is not None:
            check_panel(c, self.panel, now)
            require(
                evidence == printing.box_evidence(data, stamp, c.guard.slot),
                "Box changed since panel selection",
            )
        self.present = list(data["present"])
        self.edges = data["motion_edges"]
        self.epoch = c.guard.epoch
        self.armed = not (loading or self.parked)
        self.clear = False
        self.target = 0
        self.hot = False
        self.pulling = False
        self.saved = False
        self.mapping = c.tools.mapping.copy()
        self.deadline = c.last + 2
        c.reset_start()
        c.file = None
        c.origin = c.dest = slot
        c.counters = list(data["lane_changes"])
        c.before = data["path_changes"]
        c.phase = "box_start"

    def check_start(self, now):
        c = self.c
        tool = c.tool.get_status(now)
        require(
            tool["print_time"] == self.stamp
            and tool["homed_axes"] == "xyz"
            and c.lookup("z_tilt").get_status(now)["applied"] is True
            and c.lookup("bed_mesh").get_status(now)["mesh_matrix"]
            and "PLUS4_BOX_SERVICE" not in c.lookup("gcode_move").saved_states,
            "Check tool position, homing, tramming and mesh",
        )
        runout.at(c.tool, self.points[0])

    def check(self):
        c = self.c
        now = c.reactor.monotonic()
        guard = c.guard
        check_panel(c, self.panel, now)
        require(
            not c.abort
            and now < self.deadline
            and c.printer.get_state_message()[1] == "ready"
            and c.sd.current_file is None
            and not c.sd.is_active()
            and not guard.pause.is_paused
            and not guard.pause.pause_command_sent
            and guard.print_stats.get_status(now)["state"] in ("standby", "cancelled", "complete")
            and not c.tools.pending
            and c.tools.mapping == self.mapping
            and c.tools.m600.get_status(now)["pending"] is False
            and c.tool.get_status(now)["homed_axes"] == "xyz"
            and c.lookup("z_tilt").get_status(now)["applied"] is True
            and c.lookup("bed_mesh").get_status(now)["mesh_matrix"]
            and guard.epoch is self.epoch
            and guard.last is not None
            and 0 <= now - guard.last <= 1,
            "Box service interrupted or expired",
        )
        for name in c.lookup("heaters").get_status(now)["available_heaters"]:
            state = c.lookup(name).get_status(now)
            require(
                state["target"] == (self.target if name == "extruder" else 0),
                "Unexpected heater command during Box service",
            )
        if c.phase in ("box_start", "box_feed", "box_settle"):
            if self.previous and self.loading:
                # A new tip stops at the inlet. The nozzle may still be
                # cooling from the original lane, with the target off.
                temp = c.lookup("extruder").get_status(now)["temperature"]
                require(
                    type(temp) in (float, int) and 0 < temp <= c.temperature(self.previous) + 5,
                    "Unexpected temperature during lane change",
                )
            else:
                require(printing.cold(c.printer, now), "Unexpected heat before service")
        if self.hot:
            c.check_temperature(now)
        elif self.target:
            temp = c.lookup("extruder").get_status(now)["temperature"]
            high = max(self.target, c.temperature(self.previous)) if self.previous else self.target
            require(
                type(temp) in (float, int) and 0 < temp <= high + 5,
                "Unexpected nozzle temperature",
            )
        if self.parked:
            return self.check_parked(now)
        box, path, inlet, changes = c.inputs(now)
        edges = box["motion_edges"]
        require(box["present"] == self.present, "Spool changed during Box service")
        if c.phase not in ("box_feed", "box_withdraw") and not self.pulling:
            require(edges == self.edges, "Unexpected filament movement")
        if c.phase in ("box_feed", "box_withdraw"):
            c.at(c.path.points["entry"])
            require(
                changes == (int(path) if self.loading else int(not path)),
                "Unexpected path transitions",
            )
        elif self.loading:
            loaded = c.phase != "box_start"
            require(path == inlet == loaded and changes == int(loaded), "Load path changed")
        else:
            require(
                path == inlet == (not self.clear) and changes == int(self.clear),
                "Unload path changed",
            )
        if self.armed:
            require(
                (guard.slot == self.slot and not guard.reason)
                or (
                    not self.loading
                    and not inlet
                    and guard.lost_slot == self.slot
                    and guard.reason == "filament"
                ),
                "Lost Box service guard",
            )
        else:
            require(guard.slot is None and guard.reason is None, "Unexpected Box guard")
        return path, inlet, edges

    def check_parked(self, now):
        c = self.c
        runout.at(c.tool, self.points[0])
        # The disarmed guard still validates the polling configuration,
        # sample freshness and all four counters. No shared-path travel.
        _, paths, changes, _ = c.guard._observe(now, require_filament=False)
        data = c.lookup(BOX).get_status(now)
        lane = int(self.slot[-1])
        released = data["present"][lane] is False
        present, counters = self.present.copy(), c.counters.copy()
        if released:
            present[lane] = False
            counters[lane] += 1
        require(
            c.guard.slot is None
            and c.guard.reason is None
            and not paths
            and changes == [c.before]
            and c.lookup("filament_switch_sensor filament").get_status(now)["filament_detected"]
            is False
            and data["motion_edges"] == self.edges
            and data["present"] == present
            and data["lane_changes"] == counters
            and (not released or c.phase in ("box_eject", "box_eject_settle")),
            "Unexpected movement or spool change during ejection",
        )
        return released

    def eject_parked(self):
        c = self.c
        motor = c.lookup("plus4_handover plus4_lane" + self.slot[-1])
        step = printing.mm(c.profile["lanes"][self.slot]["step_mm"])
        limit = printing.mm(c.automatic["eject_mm"][self.slot])
        travel = 0
        previous = c.reactor.monotonic()
        self.deadline = previous + 1200
        c.phase = "box_eject"
        try:
            motor.do_set_position(0)
            require(not self.check(), "Spool removed before ejection")
            while True:
                require(travel < limit, "Eject limit reached without lane release")
                travel = min(travel + step, limit)
                motor.do_move(-float(travel), speed=4.0, accel=20.0, sync=True)
                c.tool.wait_moves()
                c.reactor.pause(c.reactor.monotonic() + 0.15)
                now = c.reactor.monotonic()
                require(0 <= now - previous < 2, "Lost supervision during ejection")
                previous = now
                if self.check():
                    break
        finally:
            motor.do_enable(False)
        c.phase = "box_eject_settle"
        self.arrived = c.reactor.monotonic()
        self.deadline = self.arrived + 30

    def pull(self, point, amount):
        self.pulling = True
        try:
            self.c.pull(point, amount)
            self.edges = self.check()[2]
        finally:
            self.pulling = False

    def heat(self):
        c = self.c
        c.phase = "box_heat"
        self.target = c.temperature(self.slot)
        previous = c.reactor.monotonic()
        self.deadline = previous + 180
        c.gcode.run_script_from_command("M104 S" + str(self.target))
        stable = None
        while True:
            c.check_station()
            now = c.reactor.monotonic()
            require(0 <= now - previous <= 1, "Lost supervision during Box heating")
            heater = c.lookup("extruder").get_status(now)
            if heater["can_extrude"] is True and abs(heater["temperature"] - self.target) <= 5:
                if stable is None:
                    stable = now
                elif now - stable >= 2:
                    self.hot = True
                    return
            else:
                stable = None
            previous = now
            c.reactor.pause(now + 0.2)

    def finish(self):
        c = self.c
        c.phase = "box_return"
        self.deadline = c.reactor.monotonic() + 300
        c.lookup("heaters").turn_off_all_heaters()
        self.target, self.hot = 0, False
        runout.travel(c.tool, self.points[::-1], self.check)
        runout.at(c.tool, self.points[0])
        self.check()
        self.restore()
        c.phase = "box_done"
        self.deadline = c.reactor.monotonic() + 30

    def restore(self):
        c = self.c
        if self.saved and not c.printer.is_shutdown():
            c.gcode.run_script_from_command("RESTORE_GCODE_STATE NAME=PLUS4_BOX_SERVICE MOVE=0")
            del c.lookup("gcode_move").saved_states["PLUS4_BOX_SERVICE"]
            self.saved = False

    def feed(self):
        c = self.c
        c.phase = "box_feed"
        self.deadline = c.reactor.monotonic() + 1200
        self.edges = c.drive(self.slot, True)
        c.phase = "box_settle"
        self.deadline = c.reactor.monotonic() + 30

    def disarm(self):
        c = self.c
        require(
            c.guard.reason == "filament" and c.guard.lost_slot == self.slot,
            "Expected confirmed withdrawal",
        )
        c.gcode.run_script_from_command("PLUS_FOUR_BOX_DISARM")

    def replace(self):
        c = self.c
        # Retain the original inventory and counters through the cut. Rebase
        # only the one expected shared-path release, never the spool identity.
        self.disarm()
        c.guard._refresh(c.reactor.monotonic())
        self.epoch, self.armed = c.guard.epoch, False
        self.mapping = c.tools.mapping.copy()
        self.logical_tool = c.owner(self.requested)
        self.slot, self.loading = self.requested, True
        c.origin = c.dest = self.slot
        c.before += 1
        c.phase = "box_start"
        c.check_station()
        self.feed()

    def advance(self):
        c = self.c
        observed = self.check()
        now = c.reactor.monotonic()
        if c.phase == "box_eject_settle":
            require(observed, "Spool reinserted after ejection")
            if now - self.arrived >= 2:
                c.phase = "idle"
                c.station = None
        elif c.phase == "box_start":
            self.check_start(now)
            require(printing.idle(c.printer), "Printer started moving")
            if self.parked:
                self.eject_parked()
                return
            c.gcode.run_script_from_command("SAVE_GCODE_STATE NAME=PLUS4_BOX_SERVICE")
            self.saved = True
            self.deadline = now + 300
            runout.travel(c.tool, self.points, self.check)
            c.check_station()
            if self.loading:
                self.feed()
                return
            self.heat()
            c.phase = "box_cut"
            self.deadline = c.reactor.monotonic() + 180
            c.stroke("cut")
            c.phase = "box_withdraw"
            self.deadline = c.reactor.monotonic() + 1200
            self.edges = c.withdraw()
            c.lookup("heaters").turn_off_all_heaters()
            self.target, self.hot = 0, False
            self.clear = True
            c.phase = "box_clear"
            self.arrived = c.reactor.monotonic()
            self.deadline = self.arrived + 30
        elif c.phase == "box_settle":
            c.check_station()
            if c.guard._mode(now) != "idle" or now - c.guard.stable_since < 2:
                return
            c.tools.mapping[self.logical_tool] = self.slot
            self.mapping = c.tools.mapping.copy()
            c.arm()
            self.epoch, self.armed = c.guard.epoch, True
            self.heat()
            c.phase = "box_purge"
            self.deadline = c.reactor.monotonic() + 240
            c.stroke("purge")
            self.finish()
        elif c.phase == "box_clear":
            c.check_station()
            if now - self.arrived >= 2:
                if not self.previous:
                    self.finish()
                elif c.guard._mode(now) == "idle":
                    self.replace()
        elif c.phase == "box_done":
            runout.at(c.tool, self.points[0])
            if c.guard._mode(now) != "idle":
                return
            if not self.loading:
                self.disarm()
                c.unloaded_slot = self.slot
                if self.eject:
                    c.guard._refresh(c.reactor.monotonic())
                    self.epoch = c.guard.epoch
                    self.armed, self.parked = False, True
                    c.before += 1
                    self.eject_parked()
                    return
            c.phase = "idle"
            c.station = None


def insert_ready(c, now):
    guard = c.guard
    return (
        guard.slot is None
        and guard.reason is None
        and guard.last is not None
        and 0 <= now - guard.last <= 1
        and not guard.pause.pause_command_sent
        and c.sd.current_file is None
        and not c.tools.pending
        and c.devices.preparation["phase"] in ("idle", "complete", "started")
        and (not c.devices.loader or c.devices.loader.phase == "idle")
        and printing.idle(c.printer)
    )


class InsertWatch:
    """Only consider a single rising edge across consecutive cold idle samples."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.baseline = None

    def observe(self, c, now):
        if not insert_ready(c, now):
            self.reset()
            return
        try:
            _, paths, changes, _ = c.guard._observe(now, require_filament=False)
        except ValueError:
            self.reset()
            return
        monitor = c.lookup(BOX)
        box = monitor.get_status(now)
        if (
            paths
            or changes != [box["path_changes"]]
            or box["online"] is not True
            or monitor.changed is None
            or monitor.changed > now
            or c.lookup("filament_switch_sensor filament").get_status(now)["filament_detected"]
            is not False
        ):
            self.reset()
            return
        evidence = printing.box_evidence(box, c.tool.get_status(now)["print_time"], None)
        current = (evidence, c.guard.epoch, c.tools.mapping.copy())
        if self.baseline is None or not 0 <= now - self.last <= 0.75:
            self.since = now
        elif current != self.baseline:
            if self.last - self.since >= 2 and self.last <= monitor.changed:
                for slot in c.automatic["insert_mm"]:
                    lane = int(slot[-1])
                    if not evidence["present"][lane]:
                        continue
                    old = printing.box_evidence(box, evidence["print_time"], None)
                    old["present"][lane] = False
                    old["lane_changes"][lane] -= 1
                    if (old, *current[1:]) == self.baseline:
                        self.reset()
                        c.station = Insertion(c, slot, now, evidence)
                        return
            self.since = now
        self.last = now
        self.baseline = current


class Insertion:
    """Cold tip positioning only. No toolhead, heat or extrusion commands."""

    def __init__(self, c, slot, now, evidence):
        self.c, self.slot, self.evidence = c, slot, evidence
        self.epoch = c.guard.epoch
        self.mapping = c.tools.mapping.copy()
        self.edges = evidence["motion_edges"]
        self.started = self.last = now
        self.transitions = 0
        c.reset_start()
        c.file = None
        c.origin = c.dest = slot
        c.before = evidence["path_changes"]
        c.counters = evidence["lane_changes"]
        c.last = now
        c.phase = "box_insert_wait"

    def restore(self):
        # No G-code state was saved. Motor release belongs to position_tip.
        pass

    def check(self):
        c = self.c
        now = c.reactor.monotonic()
        require(
            not c.abort
            and 0 <= now - self.last < 2
            and now - self.started < 1200
            and c.guard.epoch is self.epoch
            and c.guard.slot is None
            and c.guard.reason is None
            and c.guard.last is not None
            and 0 <= now - c.guard.last <= 1
            and c.printer.get_state_message()[1] == "ready"
            and not c.guard.pause.is_paused
            and not c.guard.pause.pause_command_sent
            and c.guard.print_stats.get_status(now)["state"] in ("standby", "complete", "cancelled")
            and c.sd.current_file is None
            and not c.sd.is_active()
            and not c.tools.pending
            and c.tools.mapping == self.mapping
            and c.tools.m600.get_status(now)["pending"] is False
            and printing.cold(c.printer, now),
            "Box insertion interrupted or expired",
        )
        self.last = now
        data, path, inlet, changes = c.inputs(now)
        moving = c.phase in ("box_insert", "box_insert_back")
        require(
            not inlet
            and data["present"] == self.evidence["present"]
            and changes in (self.transitions, self.transitions + int(moving))
            and path == bool(changes % 2)
            and data["motion_edges"] >= self.edges
            and (moving or self.edges == data["motion_edges"]),
            "Unexpected filament movement during insertion",
        )
        self.edges = data["motion_edges"]
        self.transitions = changes
        return path

    def position_tip(self):
        c = self.c
        printing.check_insert(c.profile)
        lane = c.profile["lanes"][self.slot]
        motor = c.lookup("plus4_handover plus4_lane" + self.slot[-1])
        step = printing.mm(lane["step_mm"])
        gap = printing.mm(lane["gap_mm"])
        park = printing.mm(c.profile["park_mm"])
        position = 0

        def move(delta):
            nonlocal position
            position += delta
            motor.do_move(float(position), speed=4.0, accel=20.0, sync=True)
            c.tool.wait_moves()
            c.reactor.pause(c.reactor.monotonic() + 0.15)
            return self.check()

        def seek(forward, limit):
            c.phase = "box_insert" if forward else "box_insert_back"
            baseline = self.edges
            travel = last_edge = 0
            while travel < limit:
                amount = min(step, limit - travel)
                travel += amount
                require(travel - last_edge <= gap, "Insertion encoder stalled")
                previous = self.edges
                path = move(amount if forward else -amount)
                if self.edges > previous:
                    last_edge = travel
                if path == forward:
                    require(self.edges > baseline, "Insertion switch without motion")
                    return
            raise ValueError("Insertion travel limit reached")

        try:
            motor.do_set_position(0)
            self.check()
            for attempt in range(3):
                approach = lane["path_max_mm"] if attempt else c.automatic["insert_mm"][self.slot]
                seek(True, printing.mm(approach))
                seek(False, gap)
                remaining = park
                while remaining:
                    amount = min(remaining, step)
                    require(not move(-amount), "Path occupied during parking")
                    remaining -= amount
        finally:
            motor.do_enable(False)
        c.phase = "box_insert_settle"
        self.arrived = c.reactor.monotonic()

    def advance(self):
        c = self.c
        self.check()
        now = self.last
        if c.phase == "box_insert_settle":
            if now - self.arrived >= 2:
                c.phase = "idle"
                c.station = None
            return
        self.check_start()
        if now - self.started < 2:
            return
        if c.devices.tags:
            c.devices.tags.inserted(self, now)
            self.check()
            self.check_start()
        self.position_tip()

    def check_start(self):
        c = self.c
        require(
            self.last - self.started < 5
            and insert_ready(c, self.last)
            and c.tool.get_status(self.last)["print_time"] == self.evidence["print_time"],
            "Printer changed before insertion",
        )
