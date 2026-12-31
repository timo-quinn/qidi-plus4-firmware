"""Optional extrusion history check for the manually armed Plus4 Box."""

from __future__ import annotations

import logging
import math

LOGGER = logging.getLogger(__name__)


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_motion_distance(value):
    """No assumed distance per encoder pulse. The operator supplies the limit."""
    if value is None:
        return None
    if not _finite(value) or value <= 0:
        raise ValueError("Box motion distance must be positive and finite in mm")
    return float(value)


class EncoderWatch:
    def __init__(self, distance):
        self.distance = distance
        self.reset()

    def connect(self, printer):
        self.mcu = printer.lookup_object("mcu")
        self.extruder = printer.lookup_object("extruder")
        # The pinned extruder otherwise returns a constant zero position.
        if self.extruder.extruder_stepper is None:
            raise printer.config_error("Box motion monitoring requires an extruder stepper")

    def reset(self, edges=None):
        self.edges = edges
        self.stalled = self.invalid = False
        self.recovery_edges = None
        self._reset_observation()
        self.stop()

    def _reset_observation(self):
        self.observation = {
            "samples": 0,
            "edges": 0,
            "multiple_edge_samples": 0,
            "max_advance": 0.0,
        }

    def stop(self):
        self.worker = self.job = self.print_time = None
        self.anchor = self.peak = None
        if not self.stalled:
            self.advance = 0.0

    def _position(self, now):
        # Never use queued E or a slicer coordinate adjusted by G92.
        print_time = self.mcu.estimated_print_time(now)
        if not _finite(print_time) or print_time < 0:
            raise ValueError("Invalid print time")
        position = self.extruder.find_past_position(print_time)
        if not _finite(position):
            raise ValueError("Invalid extrusion history")
        return print_time, float(position)

    def check(self, now, edges, worker, job):
        """Observe the selected Box only. Return a guard fault, never send a command."""
        previous, self.edges = self.edges, edges
        if edges < previous:
            return "offline"
        try:
            # A detached or reassigned stepper can return a flat history.
            stepper = self.extruder.extruder_stepper
            if stepper is None:
                return "offline"
            queue = stepper.stepper.get_trapq()
            if queue is None or queue is not self.extruder.get_trapq():
                return "offline"
            if worker is None:
                self.stop()
                return None
            print_time, position = self._position(now)
        except Exception:
            # A failed MCU/stepper query must not silently disable supervision.
            LOGGER.exception("Could not read scheduled Box extrusion")
            return "offline"
        if self.worker is not worker or self.job != job:
            self.worker, self.job = worker, job
            self.anchor = self.peak = position
            # Ignore encoder changes before the first position in this interval.
            previous = edges
            self._reset_observation()
        elif print_time < self.print_time:
            return "offline"
        self.print_time = print_time
        self.peak = max(self.peak, position)
        if edges > previous:
            # An edge during retraction cannot turn the re-prime into new travel.
            self.anchor = self.peak
        distance = position - self.anchor
        if not math.isfinite(distance):
            return "offline"
        self.advance = max(0.0, distance)
        if self.distance is None:
            counts = self.observation
            counts["samples"] += 1
            counts["edges"] += edges - previous
            counts["multiple_edge_samples"] += int(edges - previous > 1)
            counts["max_advance"] = max(counts["max_advance"], self.advance)
        elif self.advance >= self.distance:
            self.stalled = True
            return "motion_stall"
        return None

    def observe_pause(self, edges):
        # Each uninterrupted, settled pause needs its own fresh edge.
        if edges is None:
            self.recovery_edges = None
            return
        if edges < self.edges:
            self.invalid = True
        self.edges = edges
        if self.recovery_edges is None:
            self.recovery_edges = edges

    def validate_recovery(self, gcmd, slot, lost_slot):
        if self.invalid:
            raise gcmd.error("Box motion evidence invalid. Cancel the job and inspect the sensors.")
        if self.stalled and (
            slot != lost_slot or self.recovery_edges is None or self.edges <= self.recovery_edges
        ):
            raise gcmd.error(
                "Inspect the original lane and verify a fresh Box encoder edge after motion settles"
            )
