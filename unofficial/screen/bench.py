"""Explicitly enabled, status-only refreshes on a dedicated Linux bench panel."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from time import monotonic

from unofficial import moonraker

from .protocol import END, PAGE_QUERY, check_versions
from .status import (
    PANEL_213_OBJECTS,
    PANEL_OBJECTS,
    active_tool_label,
    next_change_label,
    pause_prompt,
    render,
)

# Preview and monitor stop on any incoming event. Extra status pages require
# the session's page tracking and the independently identified 2.1.3 layout.
_LIVE_PAGES = {"2.1.1": (3, 17), "2.1.3": (3, 17, 35)}
_SESSION_PAGES = {"2.1.1": (), "2.1.3": (53, 99, 100, 135)}
_REQUIRED = {
    3: {b"n0", b"n1", b"n2"},
    17: {b"n0", b"n1", b"n2", b"t7", b"t8", b"t9", b"t10"},
    35: {f"n{i}".encode("ascii") for i in range(9)},
    99: {b"t11", b"t13"},
    100: {b"t11", b"t13"},
    135: {b"t0", b"t1"},
}
_MAX_AGE = 2.0
_CLEAR_TITLE = b't5.txt=""' + END
_TTY = "/dev/ttyS1"
_PROC = Path("/proc")


def _check_descriptors(own_fd: int | None) -> None:
    # hidepid can silently omit other users' processes from directory listings.
    mounts = (_PROC / "self" / "mounts").read_bytes().splitlines()
    for line in mounts:
        _, path, kind, options, *_ = line.split()
        if path == b"/proc" and kind == b"proc":
            if any(
                opt.startswith(b"hidepid=") and opt not in (b"hidepid=0", b"hidepid=off")
                for opt in options.split(b",")
            ):
                raise ValueError("Cannot verify UART ownership with /proc hidepid enabled")
            break
    else:
        raise ValueError("Cannot verify the /proc mount")

    uart = os.stat(_TTY)
    if not stat.S_ISCHR(uart.st_mode):
        raise ValueError(f"{_TTY} is not a character device")
    own_pid = str(os.getpid())
    found_own = False
    for proc in _PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if (proc / "comm").read_bytes().strip() in {b"xindi", b"uart"}:
                raise ValueError("The stock UI or panel updater is running")
            for fd in (proc / "fd").iterdir():
                try:
                    device = os.stat(fd)
                except (FileNotFoundError, ProcessLookupError):
                    continue  # Descriptor closed during enumeration.
                if stat.S_ISCHR(device.st_mode) and device.st_rdev == uart.st_rdev:
                    if proc.name != own_pid or int(fd.name) != own_fd:
                        raise ValueError(f"{_TTY} is already open by process {proc.name}")
                    found_own = True
        except (FileNotFoundError, ProcessLookupError):
            continue  # Process exited during enumeration.
    if own_fd is not None and not found_own:
        raise ValueError(f"Cannot confirm the open descriptor for {_TTY}")


def _check_owner(own_fd: int | None = None) -> None:
    """Check the service and existing users. TIOCEXCL only blocks later opens."""
    service = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", "makerbase-client.service"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if service.returncode or service.stdout.strip() != "inactive":
        raise ValueError("Cannot confirm makerbase-client is inactive")
    try:
        _check_descriptors(own_fd)
    except PermissionError as exc:
        raise ValueError(
            f"Checking {_TTY} requires access to every process's /proc descriptors"
        ) from exc


class _Traffic(ValueError):
    """Extra bytes invalidate a page confirmation, even partway through a batch."""

    def __init__(self, *, prefix=b""):
        super().__init__("Unexpected panel traffic")
        self.prefix = prefix


def _refresh(
    port,
    panel: str,
    status: dict,
    *,
    deadline=None,
    stop=None,
    seen=None,
    session=None,
    navigate=None,
    follow=None,
) -> tuple[int, int]:
    def check():
        if stop is not None and stop.is_set():
            raise InterruptedError("Panel monitor cancelled")
        if deadline is not None and monotonic() >= deadline:
            raise ValueError("Stale Moonraker sample")
        if port.in_waiting:
            raise _Traffic()

    if panel not in _LIVE_PAGES:
        raise ValueError("Unknown panel profile")
    webhooks = status.get("webhooks")
    if not isinstance(webhooks, dict) or webhooks.get("state") != "ready":
        raise ValueError("Missing ready state")
    check()
    if navigate is not None:
        if (
            panel != "2.1.3"
            or session is None
            or not session.controls
            or navigate not in (3, 17, 35, 53)
        ):
            raise ValueError("Unsupported navigation")
        frame = f"page {navigate}".encode("ascii") + END
        if port.write(frame) != len(frame):
            raise OSError("Short navigation write")
        check()
    if port.write(PAGE_QUERY) != len(PAGE_QUERY):
        raise OSError("Short page query")
    reply = port.read(5)
    if len(reply) != 5 or reply[0] != 0x66 or reply[2:] != END:
        if reply:
            raise _Traffic(prefix=reply)
        raise ValueError("Expected one fresh page report")
    page = reply[1]
    if navigate is not None and page != navigate:
        raise ValueError("Unconfirmed destination page")
    if page not in _LIVE_PAGES[panel] and (session is None or page not in _SESSION_PAGES[panel]):
        raise ValueError(f"Unsupported preview page {page}")
    if follow is not None and page == session.page:
        # Reconfirm the source first. Never override a page chosen meanwhile.
        fields = {f.split(b".", 1)[0] for f in render(status, follow, panel=panel)}
        if not _REQUIRED[follow] <= fields:
            raise ValueError("Incomplete status for job navigation")
        seen.pop(17, None)
        return _refresh(
            port,
            panel,
            status,
            deadline=deadline,
            stop=stop,
            seen=seen,
            session=session,
            navigate=follow,
        )
    box = session.confirm(page, status) if session is not None else None
    check()
    if page == 53 or (page == 135 and box is None):
        return page, 0
    previous, previous_job = seen[page] if seen is not None and page in seen else (set(), None)

    def refuse(reason):
        # Only erase a prompt or tool label we displayed, after page re-confirmation.
        if previous_job is not None:
            check()
            if port.write(_CLEAR_TITLE) != len(_CLEAR_TITLE):
                raise OSError("Short title reset")
        raise ValueError(reason)

    job = status.get("print_stats")
    if page == 17 and (not isinstance(job, dict) or job.get("state") not in ("printing", "paused")):
        refuse("Printing page without an active job")
    annotated_job = None
    if page == 17 and panel == "2.1.3":
        prompt = pause_prompt(status)
        if prompt or active_tool_label(status) or next_change_label(status):
            annotated_job = job.get("filename") if isinstance(job.get("filename"), str) else ""
        if prompt and previous_job is not None and annotated_job != previous_job:
            refuse("Job changed during a manual pause")
    frames = render(status, page, box=box, panel=panel)
    if page == 17 and panel == "2.1.3":
        # Optional text from an earlier print can be erased without inventing
        # a measurement. Keep malformed readings and numeric widgets strict.
        if b"t0" in previous and job.get("print_duration") is None:
            frames += (b't0.txt=""' + END,)
        move = status.get("gcode_move", {})
        if b"t2" in previous and isinstance(move, dict) and move.get("extrude_factor") is None:
            frames += (b't2.txt=""' + END,)
    fields = {frame.split(b".", 1)[0] for frame in frames}
    if not _REQUIRED[page] <= fields or not previous <= fields:
        refuse("Incomplete status for this page")
    if seen is not None:
        seen[page] = fields, previous_job
    # Each property is page-local. Stop on event traffic, including startup,
    # instead of assuming a touch's originating page is still in view.
    for frame in frames:
        check()
        if port.write(frame) != len(frame):
            raise OSError("Short status write")
        if seen is not None and frame.startswith(b"t5."):
            seen[page] = fields, None if frame == _CLEAR_TITLE else annotated_job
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
    with serial.Serial(_TTY, 115200, timeout=0.35, write_timeout=0.35, exclusive=True) as port:
        fcntl.ioctl(port.fileno(), termios.TIOCEXCL)
        try:
            yield port
        finally:
            fcntl.ioctl(port.fileno(), termios.TIOCNXCL)


def _check_sample_time(stamp, previous, now, started):
    if not previous < stamp <= now or now - min(started, stamp) >= _MAX_AGE:
        raise ValueError("Stale or out-of-order Moonraker sample")


def _sample(port, previous: float = -1, objects=PANEL_OBJECTS) -> tuple[float, dict]:
    # This is strictly localhost. Klipper's eventtime shares the host's
    # monotonic clock. Do not compare a remote printer's uptime to this one.
    _check_owner(port.fileno())
    started = monotonic()
    stamp, status = moonraker.query_timed(objects, timeout=0.75)
    _check_sample_time(stamp, previous, monotonic(), started)
    return stamp, status


def preview(panel: str, *, host_ui: str, write_status: bool = False) -> tuple[int, int]:
    """Query local status and refresh the current page once."""
    with _exclusive_port(panel, host_ui, write_status) as port:
        stamp, status = _sample(
            port, objects=PANEL_213_OBJECTS if panel == "2.1.3" else PANEL_OBJECTS
        )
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
    seen = {}
    stamp = -1
    objects = PANEL_213_OBJECTS if panel == "2.1.3" else PANEL_OBJECTS

    def update(port, stop):
        nonlocal stamp
        stamp, status = _sample(port, stamp, objects)
        _refresh(port, panel, status, deadline=stamp + _MAX_AGE, stop=stop, seen=seen)
        return True

    return _watch(panel, host_ui, write_status, interval, stop, update)


def _watch(panel, host_ui, write_status, interval, stop, update):
    if type(interval) not in (float, int) or not 1 <= interval <= 10:
        raise ValueError("Refresh interval must be between 1 and 10 seconds")
    if stop is None:
        stop = Event()
    count = 0
    with _exclusive_port(panel, host_ui, write_status) as port:
        while not stop.is_set():
            try:
                if update(port, stop):
                    count += 1
            except InterruptedError:
                if stop.is_set():
                    break
                raise
            if stop.wait(interval):
                break
    return count
