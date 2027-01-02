"""Guarded service travel for slicer changes and early lane runout."""

import copy
import math
from itertools import pairwise

if __package__:
    from .printing import mm, require
else:
    from printing import mm, require


def at(tool, point):
    xyz = tool.get_position()[:3]
    require(
        len(xyz) == 3 and all(abs(a - b) < 0.001 for a, b in zip(xyz, point)),
        "Runout waypoint changed",
    )


def itinerary(plan, start, entry):
    x, y, z = start
    left, front, right, back = plan["area"]
    top = plan["travel_z"]
    require(
        left <= x <= right and front <= y <= back and 0 <= z <= top - 1,
        "Pause outside measured travel area or lift clearance",
    )
    return (start, (x, y, top), (*entry[:2], top), entry)


def travel(tool, points, check):
    """Sample between short segments, including on the reverse route."""
    for start, end in pairwise(points):
        at(tool, start)
        count = math.ceil(math.dist(start, end) / 5)
        for i in range(1, count + 1):
            check()
            target = [a + (b - a) * i / count for a, b in zip(start, end)]
            tool.manual_move([*target, tool.get_position()[3]], 5.0)
            tool.wait_moves()
            check()
            at(tool, target)


def clear_tail(plan, limits, observe, advance):
    """Pull with the extruder only. Never drive an empty lane or push against a tail."""
    path, inlet, baseline = observe()
    require(path and inlet, "Missing tail at runout")
    travel_mm = last_edge = 0
    edges = baseline
    step = mm(limits["step_mm"])
    gap = mm(limits["gap_mm"])
    while path:
        travel_mm += step
        require(travel_mm <= mm(plan["path_max_mm"]), "Shared path did not clear")
        require(travel_mm - last_edge <= gap, "Runout encoder stalled")
        advance(float(step))
        path, inlet, count = observe()
        require(inlet, "Inlet cleared before or with shared path")
        require(count >= edges, "Runout encoder reset")
        if count > edges:
            edges, last_edge = count, travel_mm
    require(edges > baseline, "No motion before shared path cleared")
    # Downstream of the shared switch only the printer inlet can see the tail.
    tail = 0
    while inlet:
        tail += step
        require(tail <= mm(plan["tail_max_mm"]), "Tail did not clear inlet")
        advance(float(step))
        path, inlet, count = observe()
        require(not path and count == edges, "Unexpected motion at cleared Box")
    require(tail >= mm(plan["tail_min_mm"]), "Inlet cleared too early")
    return float(travel_mm + tail)


class PauseRoute:
    """Hold one native SD pause from the initial lift until the reverse trip."""

    def __init__(self, change, tool, plan):
        self.change = change
        self.tool = tool
        self.plan = plan
        self.job = change.guard.print_stats.print_start_time
        self.epoch = change.guard.epoch
        self.state = None
        self.rerouted = False
        self.mapping = change.tools.mapping.copy()

    def pin(self):
        c = self.change
        g = c.guard
        # Pin the native pause as soon as it exists, before waiting for the
        # queued moves and sensor transitions to settle.
        if self.state is None:
            self.state = copy.deepcopy(self.saved())
            self.position = c.sd.file_position
            self.pause = g.print_stats.last_pause_time
            self.start_position = tuple(c.tool.get_position())
        self.verify_pause()
        require(
            self.position == c.sd.file_position
            and self.pause is not None
            and self.pause == g.print_stats.last_pause_time
            and self.start_position == tuple(c.tool.get_position())
            and self.state["last_position"] == list(c.lookup("gcode_move").last_position),
            "SD pause moved while settling",
        )

    def ready(self, now):
        c = self.change
        g = c.guard
        require(
            g.epoch is self.epoch
            and not g.reason
            and g.print_stats.print_start_time == self.job
            and self.job is not None
            and c.tools.pending == self.tool
            and c.tools.job == self.job
            and g.pause.is_paused
            and c.tools.m600.get_status(now)["pending"] is True,
            "Tool change pause interrupted",
        )
        if c.sd.is_active():
            return False
        self.pin()
        return c.tools._same_pause(now)

    def saved(self):
        return self.change.lookup("gcode_move").saved_states.get("PAUSE_STATE")

    def verify_pause(self):
        require(self.state is not None and self.state == self.saved(), "Saved pause changed")

    def verify_service(self, now):
        self.verify_pause()
        c = self.change
        guard = c.guard
        require(guard.epoch is self.epoch, "Box guard changed during service")
        age = None if guard.last is None else now - guard.last
        require(age is not None and 0 <= age <= 1, f"Stale Box guard during service (age={age})")
        require(
            c.tools.pending == self.tool and c.tools.job == self.job and c.job.stamp == c.original,
            "Service job changed",
        )
        require(not guard.motion.invalid, "Invalid Box motion evidence during service")
        require(not guard.motion.stalled, "Box motion stalled during service")

    def verify_position(self):
        self.verify_pause()
        at(self.change.tool, self.points[0])
        move = self.change.lookup("gcode_move")
        require(
            all(
                abs(a - b) < 0.001
                for a, b in zip(move.last_position[:3], self.state["last_position"][:3])
            ),
            "Pause transform changed",
        )

    def prepare(self):
        c = self.change
        entry = (*c.path.points["entry"], c.path.z)
        self.points = itinerary(self.plan, self.start_position[:3], entry)
        self.verify_position()
        c.position = self.position
        c.pause = self.pause

    def park(self):
        self.prepare()
        c = self.change
        c.phase = "parking"
        c.deadline = c.reactor.monotonic() + 300
        travel(c.tool, self.points, c.check)

    def restore(self):
        c = self.change
        c.phase = "restoring"
        c.deadline = c.reactor.monotonic() + 300
        travel(c.tool, self.points[::-1], c.check)
        self.verify_position()
        c.phase = "restored"
        c.deadline = c.reactor.monotonic() + 30


class Recovery(PauseRoute):
    def __init__(self, change, tool, source, destination):
        super().__init__(change, tool, change.automatic["runout"])
        self.source = source
        self.destination = destination
        self.reselected_at = None
        self.commanded = change.transit is not None
        if self.commanded:
            self.pin()

    def verify_request(self, now):
        c = self.change
        g = c.guard
        require(
            g.pause_requested is False
            and c.tools.mapping == self.mapping
            and g.pause.is_paused
            and g.pause.sd_paused
            and g.pause.pause_command_sent
            and not c.sd.is_active()
            and c.tools.job == self.job
            and c.tools.pending == self.tool
            and c.tools.source_slot == self.source
            and c.tools.source_changes == c.before
            and c.tools.mapping.get(self.tool) == self.destination
            and c.tools.m600.get_status(now)["pending"] is True,
            "Pending colour change no longer owns the pause",
        )

    def ready(self, now):
        c = self.change
        g = c.guard
        require(
            g.epoch is self.epoch
            and g.reason == "changed"
            and g.lost_slot == self.source
            and self.job is not None
            and g.print_stats.print_start_time == self.job
            and not g.motion.invalid
            and not g.motion.stalled,
            "Runout pause identity changed",
        )
        if self.commanded:
            self.verify_request(now)
        else:
            require(
                not c.tools.pending and c.tools.m600.get_status(now)["pending"] is False,
                "Unexpected tool change during runout",
            )
            # Never take over a manual pause.
            if not g.pause_requested or not g.pause.is_paused:
                return False
        require(g.last is not None and 0 <= now - g.last <= 1, "Stale runout guard")
        self.pin()
        if not self.commanded:
            c.recheck_spare(now)
        return (
            (self.reselected_at is None or now - self.reselected_at >= 2)
            and g._mode(now) == "paused"
            and now - g.stable_since >= 2
            and g.signature
            == (
                "paused",
                g._observe(now, require_filament=True),
            )
        )

    def start(self):
        c = self.change
        self.prepare()
        entry = self.points[-1]
        if self.commanded:
            # Honour the existing T command without issuing a second M600.
            self.verify_request(c.reactor.monotonic())
            itinerary(c.automatic["transit"], self.points[0], entry)
        else:
            # Record a same-tool transfer on the guard pause. Native arm and
            # resume still require a real path release and reload.
            c.tools.source_slot = self.source
            c.tools.source_changes = c.before
            c.tools.job = self.job
            c.tools.pending = self.tool
            c.tools.mapping[self.tool] = self.destination
            c.gcode.run_script_from_command(
                "SET_GCODE_VARIABLE MACRO=M600 VARIABLE=pending VALUE=True"
            )
        c.phase = "parking"
        c.deadline = c.reactor.monotonic() + 300
        chute = (*c.path.points["chute"], c.path.z)
        travel(c.tool, (*self.points, chute), c.check)
        c.phase = "draining"
        c.deadline = c.reactor.monotonic() + 3600

        def advance(step):
            at(c.tool, chute)
            now = c.reactor.monotonic()
            c.tool.manual_move([*chute, c.tool.get_position()[3] + step], 1.0)
            c.tool.wait_moves()
            c.reactor.pause(c.reactor.monotonic() + 0.15)
            require(0 <= c.reactor.monotonic() - now < 2, "Lost supervision clearing tail")
            at(c.tool, chute)

        clear_tail(self.plan, c.profile["lanes"][self.source], c.check, advance)
        c.phase = "cleared"
        c.deadline = c.reactor.monotonic() + 120
        travel(c.tool, (chute, entry), c.check)
        c.transfer()
