"""Optional commissioned hardware. Runs in the unprivileged Klippy process."""

import logging
import threading
import time
import uuid

if __package__:
    from . import printctl
else:
    import printctl


class Accessories:
    def __init__(self, config):
        self.instance = uuid.uuid4().hex
        self.slot = config.get("slot", None)
        self.panel = config.get("panel", None)
        self.state = "starting" if self.panel else "disabled"
        self.stop = threading.Event()
        printer = config.get_printer()
        if self.slot:
            # Keep the packaged guard's stability, recovery and SD checks.
            gcode = printer.lookup_object("gcode")
            command = "PLUS_FOUR_BOX_ARM"
            arm = gcode.register_command(command, None)
            if arm is None or self.slot not in ("slot0", "slot1", "slot2", "slot3"):
                raise config.error("Expected a guarded lane on Box 1")

            def confirm(gcmd):
                if gcmd.get("SLOT") != self.slot:
                    raise gcmd.error("Check the commissioned Box lane")
                arm(gcmd)

            gcode.register_command(command, confirm)
        if self.panel:
            if self.panel != "2.1.3":
                raise config.error("Expected a confirmed 2.1.3 panel")
            for event in ("klippy:shutdown", "klippy:disconnect"):
                printer.register_event_handler(event, self.stop.set)

    def get_status(self, eventtime):
        return {"slot": self.slot, "panel": self.state, "instance": self.instance}

    def start(self):
        if self.panel:
            threading.Thread(target=self.watch, name="plus4-panel", daemon=True).start()

    def watch(self):
        import fcntl
        import termios

        try:
            import serial

            from unofficial.screen.session import _Session

            session = _Session(self.panel, self.panel, controls=True, initialize=True)
            # ExecStartPre checks for existing owners as root. Keep the UART
            # exclusive until disconnect and let ExecStartPost verify our PID.
            with serial.Serial(
                "/dev/ttyS1", 115200, timeout=0.35, write_timeout=0.35, exclusive=True
            ) as port:
                fcntl.ioctl(port.fileno(), termios.TIOCEXCL)
                try:
                    while not self.stop.is_set():
                        report = cycle(session, port, printctl.WORK, self.stop)
                        if report["properties"]:
                            self.state = "connected"
                        if self.stop.wait(1):
                            break
                finally:
                    fcntl.ioctl(port.fileno(), termios.TIOCNXCL)
        except Exception:
            # No reconnect or action retries. A fault before READY prevents
            # activation. Later faults must never terminate a running print.
            self.state = "fault"
            logging.getLogger(__name__).exception("Panel disconnected")


def cycle(session, port, work, stop):
    from unofficial.screen import bench
    from unofficial.screen.status import OBJECTS

    def sample(previous):
        # The pinned Klippy chelper timestamps samples and validates actions
        # against CLOCK_MONOTONIC_RAW. Session I/O deadlines use MONOTONIC.
        started = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        result = printctl.request(
            work,
            "objects/query",
            timeout=0.75,
            objects=dict.fromkeys((*OBJECTS, "plus4_panel", "output_pin caselight")),
        )
        stamp = result["eventtime"]
        deadline_origin = time.monotonic()
        now = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        bench._check_sample_time(stamp, previous, now, started)
        # Direct Klipper queries include {} for each absent requested object.
        # Omit those placeholders so the passive chamber probe is visible.
        status = {name: obj for name, obj in result["status"].items() if obj != {}}
        if status.get("plus4_panel", {}).get("profile") != "2.1.3":
            raise ValueError("Missing commissioned panel endpoint")
        return stamp, status, deadline_origin + bench._MAX_AGE - (now - min(started, stamp))

    def dispatch(event):
        if port.in_waiting or stop.is_set():
            raise ValueError("Panel event interrupted")
        if printctl.request(work, "plus4/panel", timeout=1.5, event=event) != {"accepted": True}:
            raise ValueError("Panel event refused")

    return session.cycle(port, sample, stop=stop, dispatch=dispatch)
