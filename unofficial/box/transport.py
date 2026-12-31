"""Replay independent Box and printer sensor snapshots. No hardware or command interface."""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

from . import status_report
from .inventory import Inventory, read_tools, unique_keys

TRANSIT = {"entering_path", "reaching_filament", "clearing_filament", "clearing_path"}
LOCKED = {"fault", "runout"}


def _time(value):
    return type(value) in (int, float) and 0 <= value < math.inf


@dataclass(frozen=True)
class _Sample:
    when: float
    idle: bool
    filament: bool
    lanes: frozenset[str]
    paths: frozenset[int]
    edges: dict[int, int]
    changes: dict[str, int]
    path_counts: dict[int, int]


def _sample(status, when, *, track_spools):
    def obj(name):
        item = status.get(name) if isinstance(status, dict) else None
        if not isinstance(item, dict):
            raise TypeError(f"Missing {name}")
        return item

    if obj("webhooks").get("state") != "ready":
        raise ValueError("Klipper unavailable")
    state = obj("print_stats").get("state")
    paused = obj("pause_resume").get("is_paused")
    if (
        state not in ("standby", "complete", "cancelled", "paused", "printing")
        or type(paused) is not bool
    ):
        raise ValueError("Unknown print or pause state")
    switch = obj("filament_switch_sensor filament")
    filament = switch.get("filament_detected")
    if switch.get("enabled") is not True or type(filament) is not bool:
        raise ValueError("Missing or disabled printer filament switch")

    view = status_report(status)
    if view["backend"] != "independent" or not view["boxes"] or view["issues"]:
        raise ValueError("Require complete, online independent Box data")
    edges, paths, path_counts = {}, set(), {}
    for box in view["boxes"]:
        if box["motion_mode"] != "polling" or box["auto_insert"] is not False:
            raise ValueError("Require polling and disabled automatic insertion")
        if box["motion_edges"] is None or box["path_occupied"] is None:
            raise ValueError("Missing encoder or path sample")
        number = box["box"]
        raw = obj(f"plus4_box box{number}")
        if "path_changes" in raw:
            count = raw["path_changes"]
            if type(count) is not int or count < 0:
                raise ValueError("Invalid shared path counter")
            path_counts[number] = count
        edges[number] = box["motion_edges"]
        if box["path_occupied"]:
            paths.add(box["box"])
    if len(paths) > 1:
        raise ValueError("Multiple Box paths occupied")
    if path_counts and path_counts.keys() != edges.keys():
        raise ValueError("Incomplete shared path counters")
    lanes = frozenset(lane["slot"] for lane in view["slots"] if lane["present"])
    changes = {}
    if track_spools:
        names = {name for name in status if isinstance(name, str) and name.startswith("plus4_box ")}
        if names != {f"plus4_box box{i}" for i in edges}:
            raise ValueError("Unknown Box in tool replay")
        for number in edges:
            box = obj(f"plus4_box box{number}")
            for field in ("present", "lane_changes"):
                values = box.get(field)
                if not isinstance(values, list) or len(values) != 4:
                    raise ValueError(f"Expected four {field} values per Box")
        changes = {lane["slot"]: lane["presence_changes"] for lane in view["slots"]}
        if None in changes.values():
            raise ValueError("Tool replay requires all four lane change counters per Box")
    idle = not paused and state not in ("paused", "printing")
    return _Sample(when, idle, filament, lanes, frozenset(paths), edges, changes, path_counts)


class Transport:
    """Dry-run state machine. Every decision uses a complete timestamped snapshot."""

    def __init__(
        self, *, max_age: float, stall_timeout: float, operation_timeout: float, tools=None
    ):
        if not all(_time(t) and t > 0 for t in (max_age, stall_timeout, operation_timeout)):
            raise ValueError("Supply finite positive replay deadlines")
        if stall_timeout > operation_timeout:
            raise ValueError("Stall timeout must not exceed the operation timeout")
        self.max_age, self.stall, self.limit = max_age, stall_timeout, operation_timeout
        self.inventory = Inventory(tools) if tools is not None else None
        self.phase = "unverified"
        self.selected = self.loaded = self.target = None
        self.reason = None
        self.previous = None
        self.now = 0
        self.started = self.progress = self.baseline = None

    def _report(self, reason=None):
        report = {
            "dry_run": True,
            "phase": self.phase,
            "selected_slot": self.selected,
            "loaded_slot": self.loaded,
            "target_slot": self.target,
            "reason": self.reason or reason,
        }
        if self.inventory:
            report["tools"] = self.inventory.report()
            for role in ("selected", "loaded", "target"):
                report[f"{role}_tool"] = self.inventory.by_slot.get(report[f"{role}_slot"])
        return report

    def feed_request(self):
        """Return the signed direction for one simulated feed increment, or None."""
        if self.phase not in TRANSIT or not self.selected:
            return None
        direction = 1 if self.phase in ("entering_path", "reaching_filament") else -1
        return self.selected, direction

    def _stop(self, reason, phase="fault"):
        if phase == "runout" and self.inventory:
            reason += (
                f" during replay of {self.inventory.by_slot[self.selected]} on {self.selected}"
            )
        self.phase, self.reason = phase, reason
        self.selected = self.loaded = self.target = None
        if self.inventory:
            self.inventory.invalidate()
        return self._report()

    def power_lost(self):
        """A fresh planner also starts without ownership, even if the path is occupied."""
        self.previous = None
        return self._stop("Power or connection lost")

    def _box(self):
        return int(self.selected[4:]) // 4 + 1

    def _begin(self, phase, sample):
        self.phase = phase
        self.started = self.progress = sample.when
        self.baseline = sample.edges[self._box()]

    def check(self, now):
        """Advance the dry-run clock without pretending the sensors sent a new sample."""
        if not _time(now) or now < self.now:
            return self._stop("Invalid replay clock")
        self.now = now
        if self.previous is None or now - self.previous.when > self.max_age:
            return self._stop("Missing fresh sensor snapshot")
        if self.phase in TRANSIT:
            self._check_deadlines()
        return self._report()

    def _check_deadlines(self):
        if self.now - self.started >= self.limit:
            return self._stop("Operation timed out")
        if self.now - self.progress >= self.stall:
            return self._stop("Encoder stalled")

    def _advance(self, sample, moved):
        if not sample.idle:
            return self._stop("Print or pause interrupted transport")
        expired = self._check_deadlines()
        if expired:
            return expired
        if moved:
            self.progress = sample.when
        shared = bool(sample.paths)
        # Require distinct observations in the proposed physical path order.
        if self.phase == "entering_path":
            if sample.filament:
                return self._stop("Printer switch before confirmed Box path")
            reached, next_phase = shared, "reaching_filament"
        elif self.phase == "reaching_filament":
            if not shared:
                return self._stop("Lost Box path during load")
            reached, next_phase = sample.filament, "loaded"
        elif self.phase == "clearing_filament":
            if not shared:
                return self._stop("Box path cleared before printer switch")
            reached, next_phase = not sample.filament, "clearing_path"
        else:
            if sample.filament:
                return self._stop("Printer switch occupied again during unload")
            reached, next_phase = not shared, "selected" if self.target else "empty"
        if reached:
            edges = sample.edges[self._box()]
            if edges <= self.baseline:
                return self._stop("Sensor transition without encoder evidence")
            self.phase, self.baseline = next_phase, edges
            if next_phase == "loaded":
                self.loaded = self.selected
            elif next_phase == "clearing_path":
                self.loaded = None
            elif next_phase in ("selected", "empty"):
                # Never start another load implicitly, even during a change.
                self.selected, self.target = self.target, None
        return self._report()

    def step(self, status, *, sampled_at, now, action="observe", slot=None, tool=None):
        """Observe or request one transition. Times must share a monotonic clock."""
        if not _time(now) or not _time(sampled_at) or now < self.now or sampled_at > now:
            return self._stop("Invalid replay clock")
        self.now = now
        previous = self.previous
        if now - sampled_at > self.max_age or (previous and sampled_at <= previous.when):
            return self._stop("Stale or replayed snapshot")
        try:
            sample = _sample(status, sampled_at, track_spools=bool(self.inventory))
            changed = set()
            if self.inventory:
                changed = self.inventory.observe(sample, None if self.phase in LOCKED else previous)
        except (TypeError, ValueError) as exc:
            return self._stop(str(exc))
        self.previous = sample
        if action == "reset" and self.phase in LOCKED and slot is None and tool is None:
            if not sample.idle or sample.paths or sample.filament:
                return self._report()
            self.phase, self.reason = "empty", None
            return self._report()
        if self.phase in LOCKED:
            return self._report()

        moved = set()
        if previous:
            if sampled_at - previous.when > self.max_age:
                return self._stop("Gap in sensor observations")
            if sample.edges.keys() != previous.edges.keys():
                return self._stop("Box membership changed")
            if sample.path_counts.keys() != previous.path_counts.keys():
                return self._stop("Shared path counters changed availability")
            for number, count in sample.path_counts.items():
                changed_path = (number in sample.paths) != (number in previous.paths)
                if count - previous.path_counts[number] != int(changed_path):
                    return self._stop("Unobserved shared path transition or counter reset")
            for number, edge in sample.edges.items():
                if edge < previous.edges[number]:
                    return self._stop("Encoder counter reset")
                if edge > previous.edges[number]:
                    moved.add(number)
        owner = {self._box()} if self.selected else set()
        if moved - owner or sample.paths - owner:
            return self._stop("Uncommanded Box activity")
        lost = self.selected not in sample.lanes or self.selected in changed
        if (self.phase in TRANSIT or self.phase == "loaded") and lost:
            reason = (
                "Active lane changed" if self.selected in sample.lanes else "Active lane depleted"
            )
            return self._stop(reason, "runout")
        if self.phase in TRANSIT:
            if action != "observe":
                return self._stop("Request during pending operation")
            if previous.lanes != sample.lanes or changed:
                return self._stop("Lane membership changed during transport")
            return self._advance(sample, moved)
        if self.phase == "loaded":
            if not sample.filament:
                return self._stop("Printer filament lost", "runout")
            if not sample.paths:
                return self._stop("Loaded printer without a Box path")
        else:
            if sample.paths or sample.filament or moved:
                return self._stop("Uncommanded path or encoder activity")
            if lost:
                self.selected, self.phase = None, "empty"

        if action == "observe":
            return self._report()
        if not sample.idle:
            return self._report("Printer is paused or printing")
        if self.inventory and action in ("select", "change", "confirm"):
            if slot is not None:
                return self._report("Use a mapped tool instead of a raw lane")
            if action == "confirm" and self.phase not in ("empty", "selected"):
                return self._report("Confirm only with both paths clear")
            try:
                slot = self.inventory.resolve(tool, confirm=action == "confirm")
            except ValueError as exc:
                return self._report(str(exc))
            if action == "confirm":
                return self._report()
        elif tool is not None:
            return self._report("Unexpected tool argument")
        if action in ("select", "change"):
            if not isinstance(slot, str) or slot not in sample.lanes:
                return self._report("Target lane unavailable")
        elif slot is not None:
            return self._report("Unexpected slot argument")

        if action == "select" and self.phase in ("empty", "selected"):
            self.phase, self.selected = "selected", slot
        elif action == "load" and self.phase == "selected":
            self._begin("entering_path", sample)
        elif action in ("unload", "change") and self.phase == "loaded":
            if action == "change":
                if slot == self.loaded:
                    return self._report("Target already loaded")
                self.target = slot
            self._begin("clearing_filament", sample)
        else:
            return self._report("Request incompatible with current state")
        return self._report()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--max-age", "--stall-timeout", "--operation-timeout"):
        parser.add_argument(option, type=float, required=True, metavar="SECONDS")
    parser.add_argument("--tools", type=Path, help="JSON map of slicer tools to labeled lanes")
    args = parser.parse_args(argv)
    try:
        if args.tools is not None:
            args.tools = read_tools(args.tools)
        planner = Transport(**vars(args))
        for line in sys.stdin:
            row = json.loads(line, object_pairs_hook=unique_keys)
            if row == {"action": "power_lost"}:
                report = planner.power_lost()
            elif isinstance(row, dict) and row.keys() == {"now"}:
                report = planner.check(row["now"])
            else:
                report = planner.step(**row)
            print(json.dumps(report, allow_nan=False))
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
