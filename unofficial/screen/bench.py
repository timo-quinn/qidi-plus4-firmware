"""Explicitly enabled, status-only refreshes on a dedicated Linux bench panel."""

from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from time import monotonic

from unofficial import moonraker

from .protocol import END, PAGE_QUERY, check_versions
from .status import PANEL_OBJECTS, render

# Only these state pages are enabled for hardware writes. Other page
# layouts, selections, dialogs and startup transitions remain offline.
_LIVE_PAGES = {"2.1.1": (3, 17), "2.1.3": (3, 17, 35)}
_REQUIRED = {
    3: {b"n0", b"n1", b"n2"},
    17: {b"n0", b"n1", b"n2", b"t7", b"t8", b"t9", b"t10"},
    35: {f"n{i}".encode("ascii") for i in range(9)},
}
_MAX_AGE = 2.0


def _check_owner() -> None:
    """Check the service and the process. flock by itself cannot detect xindi."""
    service = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", "makerbase-client.service"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if service.returncode or service.stdout.strip() != "inactive":
        raise ValueError("Cannot confirm makerbase-client is inactive")
    for proc in Path("/proc").glob("[0-9]*/comm"):
        try:
            if proc.read_bytes().strip() in {b"xindi", b"uart"}:
                raise ValueError("The stock UI or panel updater is running")
        except FileNotFoundError:
            # Processes can disappear while enumerating /proc.
            continue


def _refresh(
    port, panel: str, status: dict, *, deadline=None, stop=None, seen=None
) -> tuple[int, int]:
    def check():
        if stop is not None and stop.is_set():
            raise InterruptedError("Panel monitor cancelled")
        if deadline is not None and monotonic() >= deadline:
            raise ValueError("Stale Moonraker sample")
        if port.in_waiting:
            raise ValueError("Unexpected panel traffic")

    if panel not in _LIVE_PAGES:
        raise ValueError("Unknown panel profile")
    webhooks = status.get("webhooks")
    if not isinstance(webhooks, dict) or webhooks.get("state") != "ready":
        raise ValueError("Missing ready state")
    check()
    if port.write(PAGE_QUERY) != len(PAGE_QUERY):
        raise OSError("Short page query")
    reply = port.read(5)
    check()
    if len(reply) != 5 or reply[0] != 0x66 or reply[2:] != END:
        raise ValueError("Expected one fresh page report")
    page = reply[1]
    if page not in _LIVE_PAGES[panel]:
        raise ValueError(f"Unsupported preview page {page}")
    job = status.get("print_stats")
    if page == 17 and (not isinstance(job, dict) or job.get("state") not in ("printing", "paused")):
        raise ValueError("Printing page without an active job")
    frames = render(status, page)
    fields = {frame.split(b".", 1)[0] for frame in frames}
    if not _REQUIRED[page] <= fields or (seen is not None and not seen.get(page, set()) <= fields):
        raise ValueError("Incomplete status for this page")
    # Each property is page-local. Stop on event traffic, including startup,
    # instead of assuming a touch's originating page is still in view.
    for frame in frames:
        check()
        if port.write(frame) != len(frame):
            raise OSError("Short status write")
    if seen is not None:
        seen[page] = fields
    return page, len(frames)


@contextmanager
def _exclusive_port(panel: str, host_ui: str, write_status: bool):
    check_versions(panel, host_ui)
    if not write_status or sys.platform != "linux":
        raise ValueError("A supported profile, Linux and --write-status are required")
    import fcntl
    import termios

    try:
        import serial
    except ImportError as exc:
        raise ValueError("The optional bench command needs pyserial") from exc

    _check_owner()
    with serial.Serial(
        "/dev/ttyS1", 115200, timeout=0.35, write_timeout=0.35, exclusive=True
    ) as port:
        fcntl.ioctl(port.fileno(), termios.TIOCEXCL)
        try:
            yield port
        finally:
            fcntl.ioctl(port.fileno(), termios.TIOCNXCL)


def _sample(previous: float = -1) -> tuple[float, dict]:
    # This is strictly localhost. Klipper's eventtime shares the host's
    # monotonic clock. Do not compare a remote printer's uptime to this one.
    _check_owner()
    started = monotonic()
    stamp, status = moonraker.query_timed(PANEL_OBJECTS, timeout=0.75)
    now = monotonic()
    if not previous < stamp <= now or now - min(started, stamp) >= _MAX_AGE:
        raise ValueError("Stale or out-of-order Moonraker sample")
    return stamp, status


def preview(panel: str, *, host_ui: str, write_status: bool = False) -> tuple[int, int]:
    """Query local status and refresh the current page once."""
    with _exclusive_port(panel, host_ui, write_status) as port:
        stamp, status = _sample()
        return _refresh(port, panel, status, deadline=stamp + _MAX_AGE)


def monitor(
    panel: str,
    *,
    host_ui: str,
    write_status: bool = False,
    interval: float = 1.0,
    stop: Event | None = None,
) -> int:
    """Keep a dedicated connection until cancelled or a status/transport check fails."""
    if type(interval) not in (float, int) or not 1 <= interval <= 10:
        raise ValueError("Refresh interval must be between 1 and 10 seconds")
    if stop is None:
        stop = Event()
    count = 0
    seen = {}
    stamp = -1
    with _exclusive_port(panel, host_ui, write_status) as port:
        while not stop.is_set():
            stamp, status = _sample(stamp)
            try:
                _refresh(port, panel, status, deadline=stamp + _MAX_AGE, stop=stop, seen=seen)
            except InterruptedError:
                if stop.is_set():
                    break
                raise
            count += 1
            if stop.wait(interval):
                break
    return count
