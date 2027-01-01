"""Replay stock Box 1 drying requests without opening any device or G-code queue."""

import argparse
import json
import math
import re
import sys

from ..box.dryer import Dryer
from ..box.inventory import unique_keys
from . import box_view

START = re.compile(
    r"(?:ENABLE_BOX_DRY BOX=1 END_TIME=|"
    r"SAVE_VARIABLE VARIABLE=BOX_DRYING_ROLL_ENABLE VALUE=0\nBOX_START_DRYING BOX=1 TIME=)"
    r"([1-9]|1[0-9]|2[0-4]) TEMP=([34][0-9]|50)"
)
STOP = ("BOX_STOP_DRYING BOX=1", "DISABLE_BOX_DRY BOX=1")


class Session:
    """One stationary cycle. A second start cannot renew the timeout."""

    def __init__(self):
        self.model = None
        self.end = None
        self.remaining = 0
        self.identity = None

    @staticmethod
    def stationary(status):
        try:
            service = status["plus4_handover"]
            box = status["plus4_box box1"]
            instance = service.get("instance")
            if (
                not isinstance(instance, str)
                or not instance
                or box_view.busy(service)
                or not box_view.online(box)
                or status["virtual_sdcard"].get("file_path") is not None
                or status.get("plus4_box_guard", {}).get("state") not in (None, "disarmed")
            ):
                return None
            return (
                instance,
                tuple(box["lane_changes"]),
                tuple(box["present"]),
                box["motion_edges"],
                box.get("path_changes"),
            )
        except (AttributeError, KeyError, TypeError):
            return None

    def update(self, *, now, sampled_at, airflow, status, script=None):
        identity = self.stationary(status)
        action = "observe"
        if self.model is None:
            match = (
                START.fullmatch(script) if isinstance(script, str) and len(script) <= 128 else None
            )
            if not match or type(now) not in (int, float) or not 0 <= now <= 1e12:
                raise ValueError("Expected a stationary Box 1 start and a monotonic time")
            hours, target = map(int, match.groups())
            self.model = Dryer(1, target, 3600 * hours)
            self.end = now + 3600 * hours
            self.identity = identity
            action = "start"
        elif script is not None:
            # An unexpected command latches the model fault, even if it is a
            # repeated start. Do not execute any part of a supplied script.
            action = "stop" if script in STOP else "invalid"
        model = self.model
        # An intervening spool change or a restart invalidates the entire
        # telemetry sample, even if the switches are back where they began.
        valid = identity is not None and identity == self.identity
        model.step(
            status if valid else None,
            sampled_at=sampled_at,
            now=now,
            airflow=airflow,
            action=action,
        )
        # The client duration starts on submission. The standalone thermal
        # model normally counts only time spent at the requested temperature.
        if model.phase == "holding":
            model.deadline = self.end
        return self.check(now)

    def check(self, now):
        if self.model is None:
            raise ValueError("Missing drying start")
        state = self.model.check(now)
        active = state["phase"] in ("airflow", "warming", "holding")
        self.remaining = math.ceil((self.end - now) / 60) if active else 0
        return dict(state, box=self.fields())

    def power_lost(self):
        if self.model is None:
            raise ValueError("Missing drying start")
        self.remaining = 0
        return dict(self.model.power_lost(), box=self.fields())

    def fields(self):
        return {
            "dry_state": int(self.remaining > 0),
            "box_target_temp": self.model.target if self.remaining else 0,
            "end_time": self.remaining,
        }

    def decorate(self, status):
        """Project a sample through the same bounded client views as a live job."""
        if self.identity is None or self.stationary(status) != self.identity:
            raise ValueError("Different Box or service")
        service = status["plus4_handover"]
        activity = dict(service.get("box_activity") or {}, drying=self.fields())
        return dict(status, plus4_handover=dict(service, box_activity=activity))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    session = Session()
    try:
        for line in sys.stdin:
            row = json.loads(line, object_pairs_hook=unique_keys)
            if row == {"action": "power_lost"}:
                result = session.power_lost()
            elif isinstance(row, dict) and set(row) == {"now"}:
                result = session.check(row["now"])
            elif isinstance(row, dict):
                result = session.update(**row)
            else:
                raise ValueError("Expected a drying request or sample")
            print(json.dumps(result, allow_nan=False))
    except (ValueError, TypeError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
