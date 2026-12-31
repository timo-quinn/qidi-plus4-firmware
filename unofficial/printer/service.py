"""Validate measured service waypoints and rehearse cutter, purge and wipe travel offline."""

from __future__ import annotations

from itertools import pairwise
from math import dist

STATIONS = ("entry", "approach", "cut", "chute", "brush_start", "brush_end")


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


class ServicePath:
    """One pre-measured horizontal service plane. No transition from print coordinates."""

    def __init__(self, data):
        if not isinstance(data, dict) or set(data) != set(STATIONS) | {
            "z",
            "purge_mm",
            "wipes",
            "clearance",
        }:
            raise ValueError("Supply six XY stations, z, purge_mm, wipes and clearance")
        self.z, self.purge, self.wipes = data["z"], data["purge_mm"], data["wipes"]
        if not (
            _number(self.z, 0, 285)
            and _number(self.purge, 0.01, 100)
            and type(self.wipes) is int
            and 1 <= self.wipes <= 10
        ):
            raise ValueError("Invalid service height, purge length or wipe count")
        # All moves must stay inside one operator-supplied clear rectangle.
        # Its convexity keeps the segments inside when both endpoints are inside.
        area = data["clearance"]
        if (
            not isinstance(area, list)
            or len(area) != 4
            or not all(_number(v, low, 305) for v, low in zip(area, (-1.5, -2, -1.5, -2)))
            or area[0] >= area[2]
            or area[1] >= area[3]
        ):
            raise ValueError("Invalid service clearance rectangle")
        self.points = {}
        for name in STATIONS:
            xy = data[name]
            if (
                not isinstance(xy, list)
                or len(xy) != 2
                or not _number(xy[0], area[0], area[2])
                or not _number(xy[1], area[1], area[3])
            ):
                raise ValueError("Service station outside the declared clear area")
            self.points[name] = tuple(xy)
        if len(set(self.points.values())) != len(STATIONS):
            raise ValueError("Service stations must be distinct")
        for left, right in (("approach", "cut"), ("brush_start", "brush_end")):
            x, y = self.points[left]
            u, v = self.points[right]
            if x != u and y != v:
                raise ValueError("Cutter and brush strokes must each follow a single axis")

    def route(self, stage):
        """Return typed waypoints with relative extrusion for file-output simulation."""
        if stage == "cut":
            visits = ["approach", "cut", "approach", "entry"]
        elif stage == "purge":
            visits = (
                ["chute", "purge", "brush_start"]
                + ["brush_end", "brush_start"] * self.wipes
                + ["entry"]
            )
        else:
            raise ValueError("Unknown service stage")
        for name in visits:
            if name == "purge":
                yield self.points["chute"], self.purge
            else:
                yield self.points[name], 0.0

    def report(self):
        report = {"dry_run": True, "purge_mm": self.purge, "wipes": self.wipes}
        for stage in ("cut", "purge"):
            points = [self.points["entry"], *(xy for xy, _ in self.route(stage))]
            report[stage + "_travel_mm"] = round(sum(dist(a, b) for a, b in pairwise(points)), 3)
        return report
