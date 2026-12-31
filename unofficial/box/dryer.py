"""Offline Box thermal control replay. Simulation constants only, no I/O to a device."""

from __future__ import annotations

import argparse
import json
import sys

from . import status_report
from .inventory import unique_keys


def _within(value, low, high):
    return type(value) in (float, int) and low <= value <= high


class Dryer:
    """Rehearse one isolated cycle. A fault or power loss cannot restart it."""

    def __init__(self, box, target, seconds):
        if type(box) is not int or not 1 <= box <= 4:
            raise ValueError("Choose Box 1 through 4")
        if not _within(target, 30, 50) or not _within(seconds, 1, 86400):
            raise ValueError("Expected a simulated target of 30–50 C and 1–86400 seconds")
        self.box, self.target, self.seconds = box, target, seconds
        self.phase = "idle"
        self.reason = self.last = self.last_sample = None
        self.fans = self.heat = False
        self.deadline = self.baseline = self.since = None
        self.cool_since = None
        self.warmup_deadline = None

    def report(self):
        return {
            "dry_run": True,
            "box": self.box,
            "phase": self.phase,
            "heat": self.heat,
            "fans": self.fans,
            "reason": self.reason,
        }

    def _fault(self, reason):
        if self.phase != "fault":
            self.phase, self.reason = "fault", reason
        self.heat, self.fans = False, True
        return self.report()

    def power_lost(self):
        result = self._fault("power_lost")
        # With no power we cannot assert even a simulated fan output.
        self.fans = False
        return {**result, "fans": False}

    def check(self, now):
        if self.phase in ("fault", "complete"):
            return self.report()
        if (
            not _within(now, 0, 1e12)
            or (self.last is not None and now < self.last)
            or (self.last_sample is not None and now - self.last_sample >= 3)
        ):
            return self._fault("stale")
        self.last = now
        if self.deadline is not None and now >= self.deadline:
            self.phase, self.heat = "cooling", False
        if self.phase == "warming" and now >= self.warmup_deadline:
            return self._fault("warmup_timeout")
        return self.report()

    def step(self, status, *, sampled_at, now, airflow, action="observe"):
        self.check(now)
        if self.phase in ("fault", "complete"):
            return self.report()
        if (
            not _within(sampled_at, 0, now)
            or now - sampled_at >= 3
            or (self.last_sample is not None and sampled_at <= self.last_sample)
        ):
            return self._fault("stale")
        self.last_sample = sampled_at
        if not isinstance(status, dict):
            return self._fault("telemetry")

        def obj(key):
            data = status.get(key)
            return data if isinstance(data, dict) else {}

        if (
            obj("webhooks").get("state") != "ready"
            or obj("print_stats").get("state") not in ("standby", "complete", "cancelled")
            or obj("pause_resume").get("is_paused") is not False
            or obj("virtual_sdcard").get("is_active") is not False
        ):
            return self._fault("printer_busy")
        report = status_report(status)
        box = next((b for b in report["boxes"] if b["box"] == self.box), None)
        if (
            report["backend"] != "independent"
            or report["issues"]
            or not box
            or box["path_occupied"] is not False
            or box["auto_insert"] is not False
        ):
            return self._fault("box_unavailable")
        ambient = box["temperature"]
        a, b = box["heater_probes"]
        if not (
            _within(ambient, 1, 60)
            and _within(box["humidity"], 0, 100)
            and _within(a, 1, 75)
            and _within(b, 1, 75)
        ):
            return self._fault("sensor_range")
        if abs(a - b) > 8 or max(a, b) > self.target + 15 or ambient > self.target + 4:
            return self._fault("thermal_limit")
        if action == "start" and self.phase == "idle":
            self.phase, self.fans, self.since = "airflow", True, now
            return self.report()
        if action == "stop" and self.fans:
            self.phase, self.heat = "cooling", False
        elif action != "observe":
            return self._fault("unexpected_request")
        if self.phase == "idle":
            return self.report()
        if self.phase == "airflow" and now - self.since < 2:
            return self.report()
        if airflow is not True:
            return self._fault("airflow")
        if self.phase == "cooling":
            if max(a, b, ambient) > 30:
                self.cool_since = None
            elif self.cool_since is None:
                self.cool_since = now
            elif now - self.cool_since >= 5:
                self.fans, self.phase = False, "complete"
            return self.report()
        if self.phase == "airflow":
            self.phase = "warming"
            self.warmup_deadline = now + 900
            self.since, self.baseline = now, ambient
        if ambient >= self.target:
            self.heat = False
            if self.deadline is None:
                self.deadline = now + self.seconds
                self.phase = "holding"
        elif (self.phase == "warming" or ambient <= self.target - 1) and not self.heat:
            self.heat = True
            self.since, self.baseline = now, ambient
        if self.heat and now - self.since >= 60:
            if ambient < self.baseline + 0.5:
                return self._fault("no_rise")
            self.since, self.baseline = now, ambient
        return self.report()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--box", required=True, type=int)
    parser.add_argument("--target", required=True, type=float)
    parser.add_argument("--seconds", required=True, type=float)
    try:
        model = Dryer(**vars(parser.parse_args(argv)))
        for line in sys.stdin:
            row = json.loads(line, object_pairs_hook=unique_keys)
            if row == {"action": "power_lost"}:
                result = model.power_lost()
            elif isinstance(row, dict) and row.keys() == {"now"}:
                result = model.check(row["now"])
            elif isinstance(row, dict) and row.keys() in (
                {"status", "sampled_at", "now", "airflow"},
                {"status", "sampled_at", "now", "airflow", "action"},
            ):
                result = model.step(**row)
            else:
                raise ValueError("Expected a dryer replay record")
            print(json.dumps(result, allow_nan=False))
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
