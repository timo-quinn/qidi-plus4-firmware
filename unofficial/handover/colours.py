"""Supervised and automatic SD tool changes for a calibrated Plus4 service station."""

import contextlib
import json
import logging
import re
import uuid
from typing import NamedTuple

from unofficial.printer.service import ServicePath

if __package__:
    from . import printing, reload_store, runout, station
else:
    import printing
    import reload_store
    import runout
    import station

BOX = "plus4_box box1"
SWITCH = "filament_switch_sensor filament"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def paired_move(motor, tool, target, amount):
    """Start both queues at the same planner time and drain both before sampling."""
    motor.do_move(target, speed=1.0, accel=20.0, sync=False)
    pos = tool.get_position()
    tool.manual_move([*pos[:3], pos[3] + amount], 1.0)
    motor.sync_print_time()


def exchange(motor, tool, reactor, observe, limits, park, loading, automatic=None):
    """One drive at a time. Require a separate encoder-backed transition at each switch."""
    direction = 1 if loading else -1
    increment = printing.mm(limits["step_mm"])
    gap = printing.mm(limits["gap_mm"])
    maximum = printing.mm(limits["total_max_mm"])
    reserve = printing.mm((automatic["engage_mm"] if automatic else 0) if loading else park)
    last_edge = travel = 0
    second = False
    previous = reactor.monotonic()

    def advance(target):
        nonlocal previous
        if automatic and not loading and not second:
            require(
                target <= printing.mm(automatic["release_mm"]), "Inlet did not release after cut"
            )
            paired_move(motor, tool, -float(target), float(travel - target))
        else:
            motor.do_move(direction * float(target), speed=4.0, accel=20.0, sync=True)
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
            target = travel + increment
            require(target + reserve <= maximum, "Exceeded total lane travel")
            if loading and not second:
                require(target <= printing.mm(limits["path_max_mm"]), "Exceeded shared path travel")
            require(target - last_edge <= gap, "Encoder stalled")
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
            remaining = reserve
            while remaining > 0:
                step = min(remaining, increment)
                travel += step
                path, inlet, count = advance(travel)
                require(count >= edges, "Encoder reset")
                edges = count
                require(not path and not inlet, "Path occupied while parking")
                remaining -= step
        return edges
    finally:
        motor.do_enable(False)


def engage(motor, tool, reactor, observe, limits, distance):
    """Carry a new tip past the inlet in small, measured increments."""
    travel = last_edge = 0
    try:
        motor.do_set_position(0)
        previous = reactor.monotonic()
        baseline = edges = observe()[2]
        distance = printing.mm(distance)
        increment = printing.mm(limits["step_mm"])
        gap = printing.mm(limits["gap_mm"])
        while travel < distance:
            step = min(distance - travel, increment)
            travel += step
            require(travel - last_edge <= gap, "Engagement stalled")
            paired_move(motor, tool, float(travel), float(step))
            tool.wait_moves()
            reactor.pause(reactor.monotonic() + 0.15)
            now = reactor.monotonic()
            require(0 <= now - previous < 2, "Lost supervision during engagement")
            previous = now
            count = observe()[2]
            require(count >= edges, "Encoder reset")
            if count > edges:
                last_edge, edges = travel, count
        require(edges > baseline, "No motion during engagement")
    finally:
        motor.do_enable(False)


@contextlib.contextmanager
def expected_withdrawal(helper):
    """Keep switch sampling active while exchange owns the expected falling edge."""
    callback = helper.runout_gcode
    require(
        callback is not None and helper.sensor_enabled and helper.filament_present,
        "Missing live inlet before withdrawal",
    )
    try:
        helper.runout_gcode = None
        yield
    finally:
        helper.runout_gcode = callback


def check_material_command(code, target):
    from extras.plus4_job_check import _params

    upper = code.upper()
    if re.match(r"M10[49](?![0-9])", upper):
        value = _params(upper[:4], code[4:]).get("S")
    elif upper.startswith("SET_HEATER_TEMPERATURE"):
        params = _params("SET_HEATER_TEMPERATURE", code[len("SET_HEATER_TEMPERATURE") :])
        if params.get("HEATER") != "extruder":
            return
        value = params.get("TARGET")
    else:
        require(not upper.startswith("TURN_OFF_HEATERS"), "Unexpected material heater shutdown")
        return
    require(value is not None and float(value) == target, "Unexpected material target")


def automatic_job(lines, mapping, chamber, hotend, materials=None):
    from extras.plus4_job_check import _params, inspect_job

    terminal = None

    def checked():
        nonlocal terminal
        first = True
        offset = 0
        tool = None
        before_motion = True
        opening = None
        for line in lines:
            start = offset
            offset += len(line.encode("utf-8"))
            code = line.partition(";")[0].strip()
            if code:
                name = code.split()[0].upper()
                require(terminal is None, "Commands after print end")
                if first:
                    require(name == "PRINT_START", "Missing print start")
                    params = _params(name, code[len(name) :])
                    opening = float(params.get("HOTEND", -1))
                    if materials is None:
                        require(opening == hotend, "Check change temperature")
                    first = False
                else:
                    require(name != "PRINT_START", "Repeated print start")
                    if materials is not None:
                        check_material_command(code, materials[tool]["hotend"] if tool else opening)
                if re.fullmatch(r"T[0-3]", name):
                    require(
                        tool or name == "T0" or before_motion,
                        "Select the initial nonzero tool before motion",
                    )
                    if materials is not None:
                        require(
                            name in materials
                            and (tool is not None or opening == materials[name]["hotend"]),
                            "Check initial tool material and temperature",
                        )
                    tool = name
                elif tool is None and name not in (
                    "PRINT_START",
                    "SET_PRINT_STATS_INFO",
                    "G90",
                    "M82",
                    "M83",
                    "M73",
                ):
                    before_motion = False
                if name in ("PRINT_END", "END_PRINT"):
                    require(code.upper() == name, "Unexpected print end parameters")
                    terminal = (start, offset, name, tool)
            yield line
        require(terminal is not None, "Missing print end")

    report = inspect_job(checked(), mapping, chamber=chamber)
    require(
        report["ok"] and report["initial_tool"] in mapping and not report["m600_count"],
        "Select a mapped initial tool and omit manual filament changes",
    )
    return list(report["tool_counts"]), terminal


def inventory(box):
    """Capture identity evidence for parked spools before the first motor step."""
    present = box["present"]
    counters = box["lane_changes"]
    require(
        box["online"] is True
        and len(present) == len(counters) == 4
        and all(type(p) is bool for p in present)
        and all(type(c) is int and c >= 0 for c in counters),
        "Invalid Box inventory",
    )
    return {f"slot{i}": (present[i], counters[i]) for i in range(4)}


def route(tool, profile, mapping, initial, current):
    """Advance only to an unchanged spool later in the commissioned order."""
    order = printing.lane_order(profile, tool)
    selected = mapping[tool]
    require(selected in order, "Tool mapping changed")
    for slot in order[order.index(selected) :]:
        present, counter = current[slot]
        if present:
            require(initial[slot] == current[slot], "Selected spool changed")
            return slot
        was_present, before = initial[slot]
        require(counter == before + int(was_present), "Spool identity changed")
    raise ValueError("Missing lane without an available spare")


class FeedPlan(NamedTuple):
    terminal: tuple
    inventory: dict
    mapping: dict
    lanes: list
    path_changes: int
    lane_changes: list


class Colours:
    automatic = recovery = transit = None
    checkpoint_barrier = continuation_route = None
    origin = dest = None
    finishing = False
    unloaded_slot = None
    recoveries = 0
    reload_override = None
    preference = None
    station = None
    insertion = None
    resuming = False
    fault_id = fault_phase = fault_slot = None

    def __init__(self, config, devices):
        self.devices = devices
        self.profile = json.loads(config.get("colours"))
        self.path = ServicePath(self.profile["service"])
        self.automatic = self.profile.get("automatic")
        if self.automatic and "insert_mm" in self.automatic:
            printing.check_insert(self.profile)
            self.insertion = station.InsertWatch()
        if self.automatic and "eject_mm" in self.automatic:
            printing.check_eject(self.profile)
        if self.automatic and "standalone" in self.automatic:
            printing.check_transit(self.automatic["standalone"], self.profile["service"])
        if self.automatic and "purge_by_tool_mm" in self.automatic:
            printing.colour_lanes(self.profile)
            printing.check_purges(self.profile)
        if self.automatic and "materials" in self.automatic:
            printing.colour_lanes(self.profile)
            printing.check_materials(self.profile)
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
        if self.automatic:
            self.native_start = self.gcode.register_command("PRINT_START", None)
            self.gcode.register_command("PRINT_START", self.print_start)
            if "end_unload" in self.automatic:
                self.native_end = self.gcode.register_command("PRINT_END", None)
                self.gcode.register_command("END_PRINT", None)
                for name in ("PRINT_END", "END_PRINT"):
                    self.gcode.register_command(name, self.print_end)
            if "runout" in self.automatic or "transit" in self.automatic:
                self.native_resume = self.gcode.register_command("RESUME", None)
                self.gcode.register_command("RESUME", self.resume)
        self.reactor.register_timer(self.poll, self.reactor.NOW)

    @property
    def trip(self):
        return self.recovery or self.transit

    def resume(self, gcmd):
        if self.trip and not self.resuming:
            raise gcmd.error("Automatic recovery owns the paused job")
        self.native_resume(gcmd)

    def operation_slot(self):
        if self.station:
            return self.station.requested if self.phase == "box_start" else self.station.slot
        # A motor operation and an armed, loaded path have separate lifetimes.
        if self.phase in (
            "cutting",
            "check_cut",
            "unloading",
            "end_cutting",
            "end_withdrawing",
            "draining",
        ):
            return self.origin
        if self.phase in (
            "initial_feed",
            "initial_stable",
            "priming",
            "loading",
            "stabilizing",
            "check_load",
            "material_wait",
            "purging",
        ):
            return self.dest
        return None

    def restore_reload(self, profile, directory=reload_store.DIRECTORY):
        if self.auto_reload is not None:
            self.preference = reload_store.Preference(directory, profile)
            self.reload_override = self.preference.read()

    @property
    def auto_reload(self):
        if not self.automatic or not self.automatic.get("spares"):
            return None
        if self.reload_override is not None:
            return self.reload_override
        return self.automatic.get("auto_reload", True)

    def select_lane(self, tool, mapping, initial, current):
        selected = route(tool, self.profile, mapping, initial, current)
        require(
            self.auto_reload is True or selected == self.profile["tools"][tool],
            "Primary lane unavailable with automatic reload disabled",
        )
        return selected

    def set_reload(self, value, now):
        require(
            self.auto_reload is not None and value in ("0", "1"),
            "Expected a commissioned spare plan and ENABLE=0 or 1",
        )
        require(
            self.phase in ("idle", "ended")
            and self.sd.current_file is None
            and not self.tools.pending
            and not self.guard.pause.pause_command_sent
            and self.devices.preparation["phase"] not in ("running", "dispatching")
            and printing.idle(self.printer),
            "Expected a cold idle printer with no selected print",
        )
        self.clear_supply(now)
        require(self.preference is not None, "Box preferences unavailable")
        enabled = value == "1"
        try:
            self.preference.write(enabled)
        except OSError as exc:
            self.reload_override = False
            raise ValueError("Check Box preference storage before restarting") from exc
        self.reload_override = enabled

    def status(self):
        return {
            "phase": self.phase,
            "auto_reload": self.auto_reload,
            "standalone": "standalone" in (self.automatic or {}),
            "insert_slots": sorted((self.automatic or {}).get("insert_mm", {})),
            "eject_slots": sorted((self.automatic or {}).get("eject_mm", {})),
            "operation_slot": self.operation_slot(),
            "automatic": bool(self.automatic),
            "materials": {
                tool: {"filament_id": row["filament_id"], "hotend": row["hotend"]}
                for tool, row in (self.automatic or {}).get("materials", {}).items()
            },
            "ticket": self.ticket,
            "changes": self.completed,
            "end_unload": bool(self.automatic and "end_unload" in self.automatic),
            "unloaded_slot": self.unloaded_slot,
            "runouts_recovered": self.recoveries,
            "pending_spare": self.recovery.destination
            if self.phase == "runout_wait" and self.recovery and not self.recovery.commanded
            else None,
            "reason": self.reason,
            "fault_id": self.fault_id,
            "fault_phase": self.fault_phase,
            "fault_slot": self.fault_slot,
            "using_spares": {
                k: v for k, v in self.tools.mapping.items() if self.profile["tools"][k] != v
            }
            if self.automatic
            else {},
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
            if self.station:
                self.lookup("heaters").turn_off_all_heaters()
            req.send(self.status())
            return
        mutex = self.gcode.get_mutex()
        if mutex.test():
            raise req.error("Command in progress")
        with mutex:
            if action in (
                "box-load",
                "box-unload",
                "box-eject",
                "panel-box-load",
                "panel-box-unload",
                "panel-box-eject",
            ):
                panel = action.startswith("panel-")
                if req.get_client_connection().is_closed():
                    raise req.error("Box service client disconnected")
                try:
                    self.station = station.Station(
                        self,
                        req.get_str("slot"),
                        action in ("box-load", "panel-box-load"),
                        req.get_float("print_time"),
                        now,
                        eject=action in ("box-eject", "panel-box-eject"),
                        panel=req.get_str("panel") if panel else None,
                        evidence=req.get_dict("evidence") if panel else None,
                    )
                except ValueError as exc:
                    raise req.error(str(exc)) from exc
            elif action in ("auto-reload", "panel-reload"):
                try:
                    enable = req.get_str("enable")
                    if action == "panel-reload":
                        station.check_panel(self, req.get_str("panel"), now)
                        require(
                            self.auto_reload is (enable == "0"), "Panel reload preference changed"
                        )
                    self.set_reload(enable, now)
                except ValueError as exc:
                    raise req.error(str(exc)) from exc
            elif action == "reset-colour":
                if (
                    self.phase != "fault"
                    or not self.fault_id
                    or req.get_str("ticket") != self.fault_id
                ):
                    raise req.error("Expected the current colour fault")
                try:
                    self.reset_fault(req.get_client_connection())
                except ValueError as exc:
                    raise req.error(str(exc)) from exc
            elif action in ("start-colour", "start-auto"):
                name = req.get_str("filename")
                if (
                    not re.fullmatch(r"tmp[a-z0-9_]+\.gcode", name)
                    or self.sd.current_file is not None
                    or self.phase not in ("idle", "ended")
                    or (action == "start-auto") != bool(self.automatic)
                    or self.guard.slot != (None if self.automatic else self.profile["tools"]["T0"])
                ):
                    raise req.error("Check the staged job and initial tool")
                self.reset_start()
                if self.automatic:
                    try:
                        self.initial_load(name, req.get_client_connection())
                    except Exception as exc:
                        self.fail(exc)
                        raise req.error("Automatic start refused. Inspect the printer.") from exc
                else:
                    self.gcode.run_script_from_command("SDCARD_PRINT_FILE FILENAME=" + name)
                    self.file = self.job.selected
                    self.phase = "printing"
            else:
                expected = {"check_cut": "transfer", "check_load": "purge"}.get(self.phase)
                if (
                    self.automatic
                    or not expected
                    or action != expected
                    or req.get_str("ticket") != self.ticket
                ):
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

    def checkpoint(self, now):
        slot = self.devices.slot
        require(
            self.phase == "printing"
            and not self.abort
            and not self.trip
            and not self.tools.pending
            and self.sd.current_file is self.file is self.job.selected
            and self.tools.mapping.get(self.owner(slot)) == slot
            and self.lookup("extruder").get_status(now)["target"] == self.temperature(slot),
            "Unstable tool selection",
        )
        return {
            "tool": self.owner(slot),
            "mapping": self.tools.mapping.copy(),
            "present": list(self.lookup(BOX).get_status(now)["present"]),
            "auto_reload": self.auto_reload,
        }

    def recovery_route(self, point):
        plan = self.automatic["transit"]
        entry = (*self.path.points["entry"], self.path.z)
        require(point["xyz"][2] + 5 <= plan["travel_z"], "Insufficient recovery clearance")
        # The SD preamble takes over at clearance and descends under bed mesh.
        return tuple(reversed(runout.itinerary(plan, tuple(point["xyz"]), entry)[1:]))

    def recovery_ready(self, point, now):
        box = point["box"]
        lanes = box["mapping"]
        require(
            self.phase in ("idle", "ended")
            and not self.station
            and not self.abort
            and self.auto_reload is box["auto_reload"]
            and set(lanes) == set(self.profile["tools"])
            and all(
                slot in printing.lane_order(self.profile, tool)
                and (self.auto_reload is True or slot == self.profile["tools"][tool])
                for tool, slot in lanes.items()
            )
            and self.temperature(lanes[box["tool"]]) == point["hotend"],
            "Recovery material or lane unavailable",
        )
        self.at(self.path.points["entry"])
        self.recovery_route(point)
        sample = self.clear_supply(now)
        require(
            self.lookup(BOX).get_status(now)["present"] == box["present"],
            "Changed recovery inventory",
        )
        return sample

    def reset_start(self):
        self.continuation_route = None
        self.abort = False
        self.reason = self.unloaded_slot = None
        self.completed = self.recoveries = 0
        self.recovery = self.transit = None

    def initial_load(self, name, client, continuation=None):
        from extras.plus4_job import _stamp

        now = self.reactor.monotonic()
        box = self.lookup(BOX)
        require(
            printing.idle(self.printer)
            and self.guard.reason is None
            and box.changed is not None
            and now - box.changed >= 2,
            "Expected a cold, stable, disarmed printer",
        )
        self.at(self.path.points["entry"])
        self.gcode.run_script_from_command("M23 " + name)
        self.file = self.sd.current_file
        original = _stamp(self.file)
        if continuation:
            point, evidence = continuation
            plan = self.scan_selection(self.file, original, point["box"])
            require(
                self.recovery_ready(point, self.reactor.monotonic()) == evidence,
                "Supply changed during recovery scan",
            )
            self.continuation_route = self.recovery_route(point)
        else:
            plan = self.scan_selection(self.file, original)
        self.begin_feed(self.file, original, plan, client)

    def scan_selection(self, selected, original, saved=None):
        try:
            required, terminal = automatic_job(
                self.job._lines(selected, original[-1]),
                self.profile["tools"],
                self.job.chamber,
                self.profile["hotend"],
                self.automatic.get("materials"),
            )
        finally:
            selected.seek(0)
        box = self.lookup(BOX)
        data = box.get_status(self.reactor.monotonic())
        require(
            box.changed is not None and self.reactor.monotonic() - box.changed >= 2,
            "Box inputs changed during preflight",
        )
        initial = inventory(data)
        mapping = self.profile["tools"].copy()
        if saved:
            mapping = saved["mapping"].copy()
            require(
                required[0] == saved["tool"] and all(initial[mapping[t]][0] for t in required),
                "Missing recovery spool",
            )
        lanes = []
        # Preserve first-use order even when the initial tool needs a spare.
        for tool in required:
            mapping[tool] = self.select_lane(tool, mapping, initial, initial)
            lanes.append(mapping[tool])
        return FeedPlan(
            terminal, initial, mapping, lanes, data["path_changes"], list(data["lane_changes"])
        )

    def clear_supply(self, now):
        sample = self.guard._observe(now, require_filament=False)
        changed = self.lookup(BOX).changed
        require(
            not sample[1]
            and self.guard.slot is None
            and self.guard.reason is None
            and self.lookup(SWITCH).get_status(now)["filament_detected"] is False
            and changed is not None
            and now - changed >= 2,
            "Expected stable empty paths before preparation",
        )
        return sample

    def approach(self, check):
        plan = self.automatic["prepare"]
        entry = (*self.path.points["entry"], self.path.z)
        points = runout.itinerary(plan, tuple(self.tool.get_position()[:3]), entry)
        runout.travel(self.tool, points, check)
        self.at(self.path.points["entry"])

    def begin_feed(self, selected, original, plan, client):
        self.client = client
        self.file, self.original = selected, original
        self.terminal, self.initial, self.required = plan.terminal, plan.inventory, plan.lanes
        self.before, self.counters = plan.path_changes, plan.lane_changes
        # Publish one mapping to the pinned guard, SD preflight and touchscreen.
        self.tools.mapping = plan.mapping
        self.dest = self.origin = self.required[0]
        self.phase = "initial_feed"
        self.deadline = self.reactor.monotonic() + 1200
        try:
            exchange(
                self.lookup("plus4_handover plus4_lane" + self.dest[-1]),
                self.tool,
                self.reactor,
                self.initial_sample,
                self.profile["lanes"][self.dest],
                self.profile["park_mm"],
                True,
                self.automatic,
            )
        finally:
            self.client = None
        self.phase = "initial_stable"
        self.deadline = self.reactor.monotonic() + 30

    def initial_sample(self):
        from extras.plus4_job import _stamp

        stamp = _stamp(self.file)
        now = self.reactor.monotonic()
        mesh = self.lookup("bed_mesh").get_status(now)["mesh_matrix"]
        require(
            not self.abort
            and now < self.deadline
            and (self.client is None or not self.client.is_closed())
            and self.printer.get_state_message()[1] == "ready"
            and printing.cold(self.printer, now)
            and self.guard.slot is None
            and self.guard.reason is None
            and self.sd.current_file is self.file
            and not self.sd.is_active()
            and self.sd.file_position == 0
            and stamp == self.original
            and not self.guard.pause.is_paused
            and not self.guard.pause.pause_command_sent
            and self.tool.get_status(now)["homed_axes"] == "xyz"
            and self.lookup("z_tilt").get_status(now)["applied"] is True
            and mesh
            and mesh[0],
            "Initial feed interrupted",
        )
        self.at(self.path.points["entry"])
        box, path, inlet, changes = self.inputs(now)
        require(
            changes == int(path)
            and all(box["present"][int(s[-1])] for s in self.required)
            and (self.phase == "initial_feed" or (path and inlet)),
            "Initial supply changed",
        )
        return path, inlet, box["motion_edges"]

    def print_start(self, gcmd):
        # Keep the packaged heat and mesh checks under the SD worker mutex.
        if not (
            self.phase == "heating"
            and self.sd.is_cmd_from_sd()
            and self.sd.current_file is self.file is self.job.selected
        ):
            raise gcmd.error("Use start-auto with a verified selection")
        try:
            from extras.plus4_job import _stamp

            stamp = _stamp(self.file)
            require(
                not self.abort
                and self.sd.current_file is self.file is self.job.selected
                and self.sd.is_cmd_from_sd()
                and not self.sd.must_pause_work
                and stamp == self.original == self.job.stamp,
                "Initial selection changed",
            )
            self.at(self.path.points["entry"])
            self.native_start(gcmd)
            self.started = self.guard.print_stats.print_start_time
            self.phase = "priming"
            self.deadline = self.reactor.monotonic() + 240
            self.stroke("purge")
            if self.continuation_route:
                runout.travel(self.tool, self.continuation_route, self.check)
                self.continuation_route = None
            self.gcode.run_script_from_command("G92 E0")
            self.phase = "printing"
        except Exception as exc:
            # The virtual SD error handler runs CANCEL_PRINT after dispatch.
            self.latch(exc)
            self.lookup("heaters").turn_off_all_heaters()
            raise gcmd.error("Automatic prime stopped: " + self.reason) from exc

    def print_end(self, gcmd):
        # END_PRINT is an alias. Both dispatch the same native stop exactly once.
        if not self.sd.is_cmd_from_sd():
            raise gcmd.error("Automatic unloading requires the verified last SD command")
        try:
            require(
                self.phase == "printing"
                and not self.trip
                and not self.finishing
                and self.terminal[2] == gcmd.get_command(),
                "Unexpected final command",
            )
            while self.checkpoint_barrier and not self.checkpoint_barrier(self.reactor.monotonic()):
                self.reactor.pause(self.reactor.monotonic() + 0.05)
            self.finishing = True
            self.final_unload()
            self.native_end(gcmd)
            self.phase = "ended"
            self.file = None
        except Exception as exc:
            self.latch(exc)
            self.lookup("heaters").turn_off_all_heaters()
            raise gcmd.error("Automatic unload stopped: " + self.reason) from exc
        finally:
            self.finishing = False

    def verify_terminal(self, now):
        position, after, _, tool = self.terminal
        g = self.guard
        require(
            self.sd.work_timer is self.worker
            and self.worker is not None
            and self.sd.file_position == position
            and self.sd.next_file_position == after
            and self.started is not None
            and self.started == g.print_stats.print_start_time
            and g._mode(now) == "printing"
            and not self.tools.pending
            and self.tools.m600.get_status(now)["pending"] is False
            and self.devices.slot == self.origin == self.tools.mapping.get(tool)
            and g.epoch is self.active_epoch
            and not g.pause_requested
            and g.last is not None
            and 0 <= now - g.last <= 1
            and not g.motion.invalid
            and not g.motion.stalled,
            "Final job, lane or guard changed",
        )

    def final_unload(self):
        self.phase = "end_parking"
        self.worker = self.sd.work_timer
        self.deadline = self.reactor.monotonic() + 300
        self.tool.wait_moves()
        box = self.lookup(BOX).get_status(self.reactor.monotonic())
        self.origin = self.dest = self.devices.slot
        self.before = self.active_path
        self.counters = list(box["lane_changes"])
        require(
            self.origin in printing.lane_order(self.profile, self.terminal[3])
            and inventory(box)[self.origin] == self.initial[self.origin],
            "Final spool changed",
        )
        self.check()
        points = runout.itinerary(
            self.automatic["end_unload"],
            tuple(self.tool.get_position()[:3]),
            (*self.path.points["entry"], self.path.z),
        )
        runout.travel(self.tool, points, self.check)
        self.phase = "end_cutting"
        self.deadline = self.reactor.monotonic() + 180
        self.stroke("cut")
        self.phase = "end_withdrawing"
        self.deadline = self.reactor.monotonic() + 1200
        self.clear_edges = self.withdraw()
        self.phase = "end_clear"
        start = self.reactor.monotonic()
        self.deadline = start + 30
        while True:
            self.check_station()
            now = self.reactor.monotonic()
            if now - start >= 2:
                break
            self.reactor.pause(now + 0.2)
        self.phase = "end_return"
        self.deadline = self.reactor.monotonic() + 300
        runout.travel(self.tool, points[::-1], self.check)
        runout.at(self.tool, points[0])
        self.check()
        # The original guard saw the commanded withdrawal. Expire only that
        # epoch's queued pause, still under the final SD command mutex.
        self.guard._clear()
        self.unloaded_slot = self.origin
        self.devices.slot = self.profile["tools"]["T0"]
        self.tools.mapping = self.profile["tools"].copy()

    def withdraw(self):
        with expected_withdrawal(self.lookup(SWITCH).runout_helper):
            return self.drive(self.origin, False)

    def reset_fault(self, client):
        """Clear the latch without motor, heater, file selection or resume commands."""
        start = previous = self.reactor.monotonic()
        last = None
        while True:
            now = self.reactor.monotonic()
            require(
                not client.is_closed()
                and printing.idle(self.printer)
                and not self.tools.pending
                and self.sd.current_file is None
                and not self.guard.pause.pause_command_sent
                and 0 <= now - previous < 1,
                "Expected continuous idle, cold, unselected printer",
            )
            motors = self.lookup("stepper_enable").get_status(now)["steppers"]
            require(
                all(
                    motors.get("plus4_handover plus4_lane" + slot[-1]) is False
                    for slot in self.profile["lanes"]
                ),
                "Verify all Box drives are disabled",
            )
            sample = self.guard._observe(now, require_filament=False)
            require(
                not sample[1]
                and self.lookup(SWITCH).get_status(now)["filament_detected"] is False
                and (last is None or sample == last),
                "Expected stable clear paths",
            )
            if now - start >= 2:
                break
            previous, last = now, sample
            self.reactor.pause(now + 0.2)
        self.gcode.run_script_from_command("PLUS_FOUR_BOX_DISARM")
        self.fault_slot = None
        self.file = self.ticket = self.fault_id = self.fault_phase = self.reason = None
        self.abort = False
        self.completed = self.recoveries = 0
        self.recovery = self.transit = None
        self.phase = "idle"

    def latch(self, exc):
        self.fault_slot = self.station.slot if self.station else None
        self.fault_phase = self.phase
        self.fault_id = uuid.uuid4().hex
        self.reason = str(exc) if isinstance(exc, ValueError) else "Service operation failed"
        self.ticket = None
        self.phase = "fault"
        logging.getLogger(__name__).error(
            "Colour change stopped during %s: %s", self.fault_phase, exc
        )

    def fail(self, exc):
        self.latch(exc)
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
        if self.insertion:
            if self.phase == "box_insert_wait" and self.gcode.get_mutex().test():
                # A command overlapping the settling period invalidates the request.
                self.abort = True
            if self.phase not in ("idle", "ended") or self.gcode.get_mutex().test():
                self.insertion.reset()
            else:
                with self.gcode.get_mutex():
                    self.insertion.observe(self, now)
                return now + 0.2
        if self.phase in ("idle", "ended", "fault") or self.gcode.get_mutex().test():
            return now + 0.2
        if self.station:
            with self.gcode.get_mutex():
                try:
                    self.station.advance()
                except Exception as exc:  # noqa: BLE001 - fail closed on any reactor or motion error
                    self.latch(exc)
                    try:
                        self.lookup("heaters").turn_off_all_heaters()
                        self.station.restore()
                    finally:
                        self.station = None
            return self.reactor.monotonic() + 0.2
        if self.sd.current_file is not self.file or self.file is None:
            self.phase = "ended"
            self.ticket = self.file = None
            return now + 0.2
        if (
            self.phase == "printing"
            and not self.tools.pending
            and not self.abort
            and not (self.automatic and self.guard.reason)
        ):
            return now + 0.2
        with self.gcode.get_mutex():
            try:
                require(not self.abort, "Change interrupted")
                if self.phase == "printing":
                    if self.checkpoint_barrier and not self.checkpoint_barrier(now):
                        return now + 0.1
                    if self.automatic and self.guard.reason and not self.tools.pending:
                        self.detect_runout(now)
                    else:
                        self.phase = "settling"
                        if self.automatic and "transit" in self.automatic:
                            self.transit = runout.PauseRoute(
                                self, self.tools.pending, self.automatic["transit"]
                            )
                    self.deadline = now + 30
                require(now < self.deadline, "Change timed out")
                if self.phase == "settling" and self.automatic and self.guard.reason:
                    self.detect_runout(now)
                if self.phase == "initial_stable":
                    self.initial_sample()
                    now = self.reactor.monotonic()
                    if self.guard._mode(now) == "idle" and now - self.guard.stable_since >= 2:
                        self.arm()
                        self.phase = "heating"
                        self.gcode.run_script_from_command("M24")
                elif self.phase == "heating":
                    require(self.sd.is_active(), "Initial start interrupted")
                elif self.phase == "runout_wait":
                    if self.recovery.ready(now):
                        self.recovery.start()
                elif self.phase == "settling":
                    settled = (
                        self.transit.ready(now) if self.transit else self.tools._same_pause(now)
                    )
                    if settled:
                        self.begin()
                else:
                    self.check()
                    now = self.reactor.monotonic()
                    settled = self.tools._same_pause(now)
                    if self.phase == "spare_wait":
                        g = self.guard
                        if (
                            settled
                            and g.stable_since is not None
                            and now - max(self.transit.arrived, g.stable_since) >= 2
                            and g.signature == ("paused", g._observe(now, require_filament=True))
                        ):
                            self.cut()
                    elif (
                        self.phase == "stabilizing"
                        and settled
                        and self.tools.get_status(now)["change_stage"] == "confirm"
                    ):
                        if self.automatic:
                            self.purge()
                        else:
                            self.prompt("check_load")
                    elif self.phase == "returning" and settled:
                        self.check_station()
                        if self.trip:
                            self.trip.restore()
                        else:
                            self.finish()
                    elif self.phase == "restored" and settled:
                        self.trip.verify_position()
                        self.finish()
            except Exception as exc:  # noqa: BLE001 - never let a timer fault silently leave a hot paused job
                self.fail(exc)
        return self.reactor.monotonic() + 0.2

    def finish(self):
        self.resuming = True
        try:
            self.gcode.run_script_from_command("RESUME CONFIRM=FILAMENT_CHANGED")
        finally:
            self.resuming = False
        if not self.recovery or self.recovery.commanded:
            self.completed += 1
        if self.recovery:
            self.recoveries += 1
        self.recovery = self.transit = None
        self.phase = "printing"

    def detect_runout(self, now):
        g = self.guard
        require(
            self.auto_reload is True
            and "runout" in self.automatic
            and g.reason == "changed"
            and g.epoch is self.active_epoch
            and self.devices.slot == g.lost_slot,
            "Active filament path lost: " + str(g.reason),
        )
        source = g.lost_slot
        tools = [t for t, s in self.tools.mapping.items() if s == source]
        require(
            len(tools) == 1 and source in printing.lane_order(self.profile, tools[0])[:-1],
            "Active spare exhausted or tool changed",
        )
        tool = tools[0]
        box = self.lookup(BOX).get_status(now)
        current = inventory(box)
        dest = self.select_lane(tool, self.tools.mapping, self.initial, current)
        require(
            dest != source
            and box["path_changes"] == self.active_path
            and box["path_occupied"] is True
            and self.lookup(SWITCH).get_status(now)["filament_detected"] is True,
            "Runout requires an intact downstream path and designated spare",
        )
        counters = self.counters.copy()
        counters[int(source[-1])] += 1
        require(counters == box["lane_changes"], "Other lanes changed during runout")
        if self.tools.pending or self.transit:
            # The original tool still needs a verified spare for its next use.
            # Do not feed it just to cut it again for an already pending change.
            require(
                self.phase == "settling"
                and self.transit
                and "transit" in self.automatic
                and self.transit.tool == self.tools.pending != tool
                and self.transit.mapping == self.tools.mapping
                and self.transit.job == g.print_stats.print_start_time
                and self.transit.epoch is g.epoch,
                "Unrelated tool pause during runout",
            )
            tool = self.tools.pending
            dest = self.select_lane(tool, self.tools.mapping, self.initial, current)
            require(
                dest == self.tools.mapping[tool] and dest != source, "Requested lane unavailable"
            )
            self.transit.pin()
        self.counters = counters
        self.origin, self.dest = source, dest
        self.before = self.active_path
        self.recovery = runout.Recovery(self, tool, source, dest)
        self.transit = None
        self.phase = "runout_wait"

    def recheck_spare(self, now):
        """Allow one isolated loss of the unused spare before runout travel."""
        r = self.recovery
        box = self.lookup(BOX).get_status(now)
        current = inventory(box)
        require(
            self.phase == "runout_wait"
            and not r.commanded
            and self.tools.mapping == r.mapping
            and self.tools.mapping.get(r.tool) == self.origin == r.source
            and self.dest == r.destination
            and not current[self.origin][0]
            and box["path_changes"] == self.before
            and box["path_occupied"] is True
            and self.lookup(SWITCH).get_status(now)["filament_detected"] is True,
            "Runout path or mapping changed before travel",
        )
        if box["lane_changes"] == self.counters:
            require(current[self.dest][0], "Missing spare without a lane change")
            return
        counters = self.counters.copy()
        counters[int(self.dest[-1])] += 1
        require(
            r.reselected_at is None
            and counters == box["lane_changes"]
            and not current[self.dest][0],
            "Unexpected lane change during runout pause",
        )
        dest = self.select_lane(r.tool, self.tools.mapping, self.initial, current)
        require(dest not in (self.origin, self.dest), "Invalid runout spare")
        self.counters = counters
        self.dest = r.destination = dest
        r.reselected_at = now

    def prompt(self, phase):
        self.phase = phase
        self.ticket = uuid.uuid4().hex
        self.deadline = self.reactor.monotonic() + 120

    def begin(self):
        self.origin = self.tools.source_slot
        self.position = self.sd.file_position
        self.pause = self.guard.print_stats.last_pause_time
        box = self.lookup(BOX).get_status(self.reactor.monotonic())
        require(
            self.guard.slot == self.origin
            and self.guard.token is not None
            and self.guard.token[1][0] == self.tools.source_changes == box["path_changes"],
            "Original path changed before cutting",
        )
        tool = self.tools.pending
        self.dest = self.tools.mapping[tool]
        if self.automatic:
            self.dest = self.select_lane(tool, self.tools.mapping, self.initial, inventory(box))
            require(self.origin != self.dest, "Cannot feed from active lane")
            self.tools.mapping[tool] = self.dest
        self.counters = list(box["lane_changes"])
        self.before = box["path_changes"]
        if self.transit:
            self.transit.park()
            if self.transit.rerouted:
                self.phase = "spare_wait"
                self.transit.arrived = self.reactor.monotonic()
                self.deadline = self.transit.arrived + 30
                return
        self.cut()

    def cut(self):
        self.phase = "cutting"
        self.deadline = self.reactor.monotonic() + 180
        self.check_station()
        self.stroke("cut")
        if self.automatic:
            self.transfer()
        else:
            self.prompt("check_cut")

    def check(self):
        if self.station:
            return self.station.check()
        from extras.plus4_job import _stamp

        # Klipper's wrapped fileno() yields to the reactor. Guard polls,
        # cancellations and file selection can all change during that call.
        started = self.reactor.monotonic()
        if self.trip:
            self.trip.verify_service(started)
        if self.finishing:
            self.verify_terminal(started)
        stamp = _stamp(self.file)
        now = self.reactor.monotonic()
        if self.trip or self.finishing:
            require(0 <= now - started <= 1, "Lost supervision during SD check")
        require(
            not self.abort
            and (self.client is None or not self.client.is_closed())
            and now < self.deadline
            and self.printer.get_state_message()[1] == "ready",
            "Interrupted or expired change",
        )
        if self.phase == "priming" or self.finishing:
            require(
                self.sd.current_file is self.file is self.job.selected
                and self.sd.is_active()
                and self.sd.is_cmd_from_sd()
                and not self.sd.must_pause_work
                and not self.guard.pause.pause_command_sent
                and stamp == self.original == self.job.stamp,
                "Active SD job interrupted",
            )
            if self.finishing:
                self.verify_terminal(now)
        else:
            require(
                self.sd.current_file is self.file is self.job.selected
                and not self.sd.is_active()
                and self.sd.file_position == self.position
                and stamp == self.job.stamp
                and self.tools.job == self.guard.print_stats.print_start_time
                and self.tools.job is not None
                and self.pause is not None
                and self.pause == self.guard.print_stats.last_pause_time
                and self.guard.pause.is_paused is True
                and self.guard.pause.pause_command_sent is True
                and self.guard.pause.sd_paused is True
                and self.tools.mapping.get(self.tools.pending) == self.dest
                and self.tools.m600.get_status(now)["pending"] is True,
                "Paused job changed",
            )
        if self.trip:
            self.trip.verify_service(now)
            g = self.guard
            if self.recovery and self.recovery.commanded:
                self.recovery.verify_request(now)
            if self.recovery and self.phase not in (
                "material_wait",
                "purging",
                "returning",
                "restoring",
                "restored",
            ):
                require(
                    g.pause_requested is (not self.recovery.commanded)
                    and g.reason == "changed"
                    and g.lost_slot == self.origin,
                    "Runout ownership changed",
                )
        self.check_temperature(now)
        box, path, inlet, changes = self.inputs(now)
        if self.phase == "priming":
            require(
                changes == 1
                and path
                and inlet
                and self.guard.slot == self.dest
                and not self.guard.reason,
                "Initial path lost",
            )
        elif self.phase in ("end_clear", "end_return"):
            require(
                changes == 1
                and not path
                and not inlet
                and box["motion_edges"] == self.clear_edges
                and self.guard.reason == "filament"
                and self.guard.lost_slot == self.origin
                and self.lookup("stepper_enable")
                .get_status(now)["steppers"]
                .get("plus4_handover plus4_lane" + self.origin[-1])
                is False,
                "Final path or drive did not clear",
            )
        elif self.phase == "parking" and self.recovery:
            require(changes == 0 and path and inlet, "Lost tail while parking")
        elif self.phase == "draining":
            require(changes == int(not path), "Unexpected shared path during tail removal")
        elif self.phase == "cleared":
            require(changes == 1 and not path and not inlet, "Tail path reoccupied")
        elif self.phase in (
            "parking",
            "spare_wait",
            "cutting",
            "check_cut",
            "end_parking",
            "end_cutting",
        ):
            if self.phase == "spare_wait":
                self.at(self.path.points["entry"])
            require(
                path
                and inlet
                and changes == 0
                and self.guard.slot == self.origin
                and not self.guard.reason,
                "Original lane lost",
            )
        elif self.phase in ("unloading", "loading", "end_withdrawing"):
            self.at(self.path.points["entry"])
            if self.finishing:
                require(
                    (self.guard.slot == self.origin and self.guard.reason is None)
                    or (
                        not inlet
                        and self.guard.lost_slot == self.origin
                        and self.guard.reason == "filament"
                    ),
                    "Unexpected runout during final withdrawal",
                )
            expected = (2 if path else 1) if self.phase == "loading" else (0 if path else 1)
            require(
                changes == expected and self.guard.reason in (None, "changed", "path", "filament"),
                "Unexpected transition during exchange",
            )
        else:
            require(changes == 2 and path and inlet, "Replacement path lost")
            if self.phase in ("stabilizing", "check_load", "returning"):
                self.at(self.path.points["entry"])
            if self.phase in ("material_wait", "purging", "returning", "restoring", "restored"):
                require(
                    self.guard.slot == self.dest and not self.guard.reason, "Replacement guard lost"
                )
        return path, inlet, box["motion_edges"]

    def inputs(self, now):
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
            and box["present"][int(self.origin[-1])] is (self.recovery is None),
            "Box offline or spool changed",
        )
        if (
            self.phase == "parking"
            and self.transit
            and not self.transit.rerouted
            and not box["present"][int(self.dest[-1])]
            and path
            and inlet
            and changes == 0
            and self.guard.slot == self.origin
            and not self.guard.reason
        ):
            self.replace_parked(box)
        require(
            box["lane_changes"] == self.counters and box["present"][int(self.dest[-1])] is True,
            "Box offline or spool changed",
        )
        return box, path, inlet, changes

    def replace_parked(self, box):
        """Only the unused destination may disappear on the way to the cutter."""
        counters = self.counters.copy()
        counters[int(self.dest[-1])] += 1
        require(box["lane_changes"] == counters, "Ambiguous parked lane loss")
        tool = self.transit.tool
        spare = self.select_lane(tool, self.tools.mapping, self.initial, inventory(box))
        require(spare not in (self.origin, self.dest), "Invalid parked spare")
        self.tools.mapping[tool] = self.dest = spare
        self.counters = counters
        self.transit.rerouted = True

    def check_station(self):
        sample = self.check()
        self.at(self.path.points["entry"])
        return sample

    def at(self, xy):
        pos = self.tool.get_position()
        require(
            all(abs(a - b) < 0.001 for a, b in zip(pos[:3], (*xy, self.path.z))),
            "Expected the measured service position",
        )

    def owner(self, slot):
        # Spares keep their logical material even after a remap.
        for tool in self.profile["tools"]:
            if slot in printing.lane_order(self.profile, tool):
                return tool
        raise ValueError("Unknown material lane")

    def temperature(self, slot):
        if self.automatic and "materials" in self.automatic:
            return self.automatic["materials"][self.owner(slot)]["hotend"]
        return self.profile["hotend"]

    def check_temperature(self, now):
        heater = self.lookup("extruder").get_status(now)
        replacement = self.phase in (
            "material_wait",
            "purging",
            "returning",
            "restoring",
            "restored",
        )
        target = self.temperature(self.dest if replacement else self.origin)
        other = self.temperature(self.origin) if self.phase == "material_wait" else target
        require(
            self.tool.get_status(now)["homed_axes"] == "xyz"
            and heater["can_extrude"] is True
            and heater["target"] == target
            and type(heater["temperature"]) in (int, float)
            and min(other, target) - 5 <= heater["temperature"] <= max(other, target) + 5,
            "Check homing and hotend temperature",
        )

    def wait_for_material(self, edges):
        target = self.temperature(self.dest)
        if target == self.temperature(self.origin):
            return
        self.phase = "material_wait"
        epoch = self.guard.epoch
        previous = self.reactor.monotonic()
        self.deadline = previous + 180
        self.gcode.run_script_from_command("M104 S" + str(target))
        stable = None
        while True:
            # Recheck pause ownership, file, guard, switches and station
            # throughout both heating and cooling. The strand must stay still.
            require(self.check_station()[2] == edges, "Filament moved during material wait")
            now = self.reactor.monotonic()
            require(
                self.guard.epoch is epoch
                and self.guard.last is not None
                and 0 <= now - self.guard.last <= 1
                and 0 <= now - previous <= 1
                and now < self.deadline,
                "Material wait interrupted or expired",
            )
            temperature = self.lookup("extruder").get_status(now)["temperature"]
            if abs(temperature - target) <= 5:
                if stable is None:
                    stable = now
                elif now - stable >= 2:
                    return
            else:
                stable = None
            previous = now
            self.reactor.pause(now + 0.2)

    def purge_length(self, default):
        table = self.automatic.get("purge_by_tool_mm")
        materials = self.automatic.get("materials")
        if materials:
            default = materials[self.owner(self.dest)]["purge_mm"]
        if not table:
            return default
        source = self.station.previous if self.station and self.station.previous else self.origin
        return table.get(self.owner(source), {}).get(self.owner(self.dest), default)

    def stroke(self, stage):
        previous = self.path.points["entry"]
        for point, amount in self.path.route(stage):
            self.check()
            self.at(previous)
            if amount and self.automatic:
                (self.station or self).pull(point, self.purge_length(amount))
                previous = point
                continue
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

    def pull(self, point, amount):
        require(point == self.path.points["chute"], "Expected purge chute")
        limits = self.profile["lanes"][self.dest]

        def observe():
            self.at(point)
            return self.check()

        engage(
            self.lookup("plus4_handover plus4_lane" + self.dest[-1]),
            self.tool,
            self.reactor,
            observe,
            limits,
            self.automatic["engage_mm"],
        )
        # Discard late feed edges. Only the extruder runs during this test.
        baseline = observe()[2]
        started = self.reactor.monotonic()
        self.reactor.pause(started + 0.5)
        require(
            0.5 <= self.reactor.monotonic() - started < 2, "Lost supervision after drive release"
        )
        require(observe()[2] == baseline, "Motion after drive release")
        edges = baseline
        windows = 0
        travel = last = 0
        gap = printing.mm(limits["gap_mm"])
        amount = printing.mm(amount)
        while travel < amount:
            step = min(1, gap, amount - travel)
            require(travel + step - last <= gap, "Extruder pull stalled")
            started = self.reactor.monotonic()
            self.tool.manual_move(
                [*point, self.path.z, self.tool.get_position()[3] + float(step)], 1.0
            )
            self.tool.wait_moves()
            self.reactor.pause(self.reactor.monotonic() + 0.15)
            require(0 <= self.reactor.monotonic() - started < 2, "Lost supervision during pull")
            count = observe()[2]
            require(count >= edges, "Encoder reset")
            travel += step
            if count > edges:
                windows += 1
                edges, last = count, travel
        require(windows >= 2, "Missing independent extruder pull evidence")

    def drive(self, slot, loading):
        return exchange(
            self.lookup("plus4_handover plus4_lane" + slot[-1]),
            self.tool,
            self.reactor,
            self.check,
            self.profile["lanes"][slot],
            self.profile["park_mm"],
            loading,
            self.automatic,
        )

    def transfer(self):
        self.check_station()
        self.deadline = self.reactor.monotonic() + 2400
        drives = (
            ((self.dest, True),) if self.recovery else ((self.origin, False), (self.dest, True))
        )
        for slot, loading in drives:
            self.phase = "loading" if loading else "unloading"
            self.drive(slot, loading)
        self.phase = "stabilizing"
        self.deadline = self.reactor.monotonic() + 30

    def purge(self):
        sample = self.check_station()
        require(
            self.tools.get_status(self.reactor.monotonic())["change_stage"] == "confirm",
            "Unstable replacement",
        )
        self.arm()
        if self.trip:
            # The verified replacement is the only permitted guard change.
            self.trip.epoch = self.guard.epoch
        if self.automatic and "materials" in self.automatic:
            self.wait_for_material(sample[2])
        self.phase = "purging"
        self.deadline = self.reactor.monotonic() + 240
        self.stroke("purge")
        self.phase = "returning"
        self.deadline = self.reactor.monotonic() + 30

    def arm(self):
        self.arming = True
        try:
            self.gcode.run_script_from_command(
                "PLUS_FOUR_BOX_ARM SLOT=" + self.dest + " CONFIRM=LOADED"
            )
        finally:
            self.arming = False
        self.devices.slot = self.dest
        if self.automatic and ("runout" in self.automatic or "end_unload" in self.automatic):
            self.active_epoch = self.guard.epoch
            self.active_path = self.guard.token[1][0]
