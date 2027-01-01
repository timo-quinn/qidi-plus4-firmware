"""Bounded private record of native SD runs, independent of bridge uptime."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import NamedTuple

LIMIT = 128
MAX_BYTES = 64 * 1024
OUTCOMES = {"complete": "completed", "cancelled": "cancelled", "error": "error"}
LOGGER = logging.getLogger(__name__)


class Run(NamedTuple):
    instance: str
    source: str
    outcome: str
    started: float
    elapsed: float
    duration: float
    filament: float
    size: int | None = None


def valid_size(size):
    return type(size) is int and 0 < size < 2**53


def decode(rows):
    if not isinstance(rows, list) or len(rows) > LIMIT:
        raise ValueError("Invalid history window")
    seen = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) not in (7, 8):
            raise ValueError("Invalid print record")
        run = Run(*row)
        if (
            not isinstance(run.instance, str)
            or not re.fullmatch("[0-9a-f]{32}", run.instance)
            or not isinstance(run.source, str)
            or not re.fullmatch(r"tmp[a-z0-9_]{8}\.gcode", run.source)
            or run.outcome
            not in (*OUTCOMES.values(), "klippy_shutdown", "interrupted", "in_progress")
            or not all(type(n) in (int, float) and 0 <= n < 1e12 for n in run[3:7])
            or (run.size is not None and not valid_size(run.size))
            or run.duration > run.elapsed
            or run[:2] in seen
        ):
            raise ValueError("Invalid print record")
        seen.add(run[:2])
        yield run


class RunLog:
    def __init__(self, instance, profile=None, directory=Path("/var/lib/plus4-box")):
        self.instance = instance
        self.recent = deque(maxlen=LIMIT)
        self.version = 0
        self.storage = "memory"
        self.writer = None
        if profile is None:
            return
        try:
            info = directory.lstat()
            if not (
                stat.S_ISDIR(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o700
                and info.st_uid == os.geteuid()
                and re.fullmatch("[a-f0-9]{64}", profile)
            ):
                raise ValueError("Invalid service directory or profile")
            self.path = directory / (profile + ".runs")
            # No old active run survives a service restart. Preserve the
            # unknown finish time instead of treating a reboot as completion.
            for row in self.read():
                if row.outcome == "in_progress":
                    row = row._replace(outcome="interrupted")
                self.recent.append(row)
            self.storage = "ready"
            self.changed = threading.Event()
            self.stopping = False
            self.writer = threading.Thread(target=self.persist, daemon=True, name="plus4-history")
            self.writer.start()
        except (OSError, ValueError, RecursionError, RuntimeError):
            self.writer = None
            self.storage = "fault"
            LOGGER.warning("Private run log unavailable. Keeping new records in memory")

    def read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if not (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_size <= MAX_BYTES
            ):
                raise ValueError("Invalid run log")
            return list(decode(json.loads(source.read(MAX_BYTES + 1))))

    def write(self, rows):
        data = json.dumps(rows, separators=(",", ":"), allow_nan=False).encode()
        if len(data) > MAX_BYTES:
            raise ValueError("Oversized run log")
        with tempfile.TemporaryDirectory(dir=self.path.parent) as tmp:
            path = Path(tmp) / "records"
            with path.open("xb") as target:
                os.fchmod(target.fileno(), 0o600)
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
            os.replace(path, self.path)
        fd = os.open(self.path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def persist(self):
        while self.changed.wait():
            self.changed.clear()
            closing = self.stopping
            if closing and not self.version:
                return
            try:
                self.write(list(self.recent))
                self.storage = "ready"
            except (ValueError, OSError):
                self.storage = "fault"
                LOGGER.warning("Run log write failed. Keeping records in memory")
            if closing:
                return

    def close(self):
        if self.writer:
            self.stopping = True
            self.changed.set()
            self.writer.join(timeout=2)

    def get_status(self, eventtime):
        return {"version": self.version, "storage": self.storage, "recent": list(self.recent)}

    def save(self, row):
        if self.recent and self.recent[-1][:2] == row[:2]:
            if self.recent[-1].outcome != "in_progress":
                return
            self.recent[-1] = row
        else:
            if self.recent and self.recent[-1].outcome == "in_progress":
                self.recent[-1] = self.recent[-1]._replace(outcome="interrupted")
            self.recent.append(row)
        self.version += 1
        if self.writer:
            self.changed.set()

    def start(self, source, size=None):
        if (
            isinstance(source, str)
            and re.fullmatch(r"tmp[a-z0-9_]{8}\.gcode", source)
            and not any(
                row.instance == self.instance and row.source == source for row in self.recent
            )
        ):
            self.save(
                Run(
                    self.instance,
                    source,
                    "in_progress",
                    time.time(),
                    0,
                    0,
                    0,
                    size if valid_size(size) else None,
                )
            )

    def finish(self, stats, outcome):
        if not self.recent or self.recent[-1].outcome != "in_progress":
            return
        row = self.recent[-1]
        if stats["filename"] != row.source:
            return
        elapsed, duration, filament = (
            float(stats[k]) for k in ("total_duration", "print_duration", "filament_used")
        )
        if not all(math.isfinite(n) and abs(n) < 1e12 for n in (elapsed, duration, filament)):
            return
        self.save(
            row._replace(
                outcome=outcome,
                elapsed=max(0, elapsed),
                duration=max(0, min(elapsed, duration)),
                filament=max(0, filament),
            )
        )


def install(printer, instance, profile=None, directory=Path("/var/lib/plus4-box")):
    """Observe the pinned PrintStats lifecycle. Never dispatch printer commands."""
    stats = printer.lookup_object("print_stats")
    reactor = printer.get_reactor()
    log = RunLog(instance, profile, directory)
    start = stats.note_start
    finish = stats._note_finish

    def note_start():
        fresh = stats.print_start_time is None
        start()
        if fresh:
            try:
                try:
                    size = printer.lookup_object("virtual_sdcard").file_size
                except (KeyError, AttributeError):
                    size = None
                log.start(stats.filename, size)
            except Exception:
                LOGGER.exception("Could not record print start")

    def capture(outcome):
        if stats.print_start_time is not None:
            try:
                # The native finish clears print_start_time. Sample before
                # that transition to include the final extrusion and pause.
                log.finish(stats.get_status(reactor.monotonic()), outcome)
            except Exception:  # Telemetry must not block cancellation.
                LOGGER.exception("Could not sample print duration")

    def note_finish(state, error_message=""):
        if state in OUTCOMES:
            capture(OUTCOMES[state])
        return finish(state, error_message)

    stats.note_start = note_start
    stats._note_finish = note_finish
    printer.add_object("plus4_run_log", log)
    printer.register_event_handler("klippy:shutdown", lambda: capture("klippy_shutdown"))
    printer.register_event_handler("klippy:disconnect", log.close)
    return log
