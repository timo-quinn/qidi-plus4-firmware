"""Optional commissioned hardware. Runs in the unprivileged Klippy process."""

import logging
import re
import threading
import time
import uuid
from typing import ClassVar

if __package__:
    from . import incidents, manual, panel_files, printctl
else:
    import incidents
    import manual
    import panel_files
    import printctl


class Accessories:
    def __init__(self, config):
        self.instance = uuid.uuid4().hex
        self.thermal_wait = None
        self.remote_job = None
        self.printer = config.get_printer()
        self.preparation = {"phase": "idle", "step": None}
        self.preparation_fault_id = None
        self.panel_mesh = None
        self.timelapse = {"filename": None, "frame": 0}
        self.slot = config.get("slot", None)
        self.uart_only = config.get("uart_only", "False") == "True"
        self.tags = None
        self.environment = None
        if config.get("box_environment", "False") == "True":
            if __package__:
                from .box_environment import Environment
            else:
                from box_environment import Environment
            self.environment = Environment(
                self.printer, self, config.get("box_air_test", "False") == "True"
            )
        self.reader_map = config.get("reader_map", None)
        self.source = config.get("trace_source", None)
        self.panel = config.get("panel", None)
        self.state = "starting" if self.panel else "disabled"
        self.stop = threading.Event()
        self.resume = self.quiet = None
        self.loader = None
        self.colours = None
        if config.get("colours", None):
            if __package__:
                from .colours import Colours
            else:
                from colours import Colours
            self.colours = Colours(config, self)
        if config.get("feed", None):
            if __package__:
                from .feed import Loader
            else:
                from feed import Loader
            self.loader = Loader(config, self.slot, self.instance)
        printer = config.get_printer()
        if self.slot:
            # Keep the packaged guard's stability, recovery and SD checks.
            gcode = printer.lookup_object("gcode")
            command = "PLUS_FOUR_BOX_ARM"
            arm = gcode.register_command(command, None)
            if arm is None or self.slot not in ("slot0", "slot1", "slot2", "slot3"):
                raise config.error("Expected a guarded lane on Box 1")

            def confirm(gcmd):
                if self.colours and self.colours.arming:
                    return arm(gcmd)
                if self.colours and self.colours.automatic:
                    raise gcmd.error("Automatic mode establishes the lane from an empty path")
                if self.colours and self.colours.tools.pending:
                    raise gcmd.error("Finish the pending colour change first")
                if gcmd.get("SLOT") != self.slot:
                    raise gcmd.error("Check the commissioned Box lane")
                if self.loader and self.loader.phase == "fault":
                    raise gcmd.error("Inspect the failed feed and clear the path first")
                arm(gcmd)
                if self.loader:
                    self.loader.phase = "confirmed"

            gcode.register_command(command, confirm)
            if self.colours:
                disarm = gcode.register_command("PLUS_FOUR_BOX_DISARM", None)

                def reset_lane(gcmd):
                    disarm(gcmd)
                    self.slot = self.colours.profile["tools"]["T0"]
                    self.colours.tools.mapping = self.colours.profile["tools"].copy()

                gcode.register_command("PLUS_FOUR_BOX_DISARM", reset_lane)
        if self.reader_map is not None:
            if __package__:
                from .printing import StationaryTags
            else:
                from printing import StationaryTags
            self.tags = StationaryTags(printer, self, self.reader_map)
        if self.panel:
            self.resume = ResumeGate(printer, self)
            self.quiet = QuietGate(printer, self)
            if self.panel != "2.1.3":
                raise config.error("Expected a confirmed 2.1.3 panel")
            for event in ("klippy:shutdown", "klippy:disconnect"):
                printer.register_event_handler(event, self.stop.set)

    def get_status(self, eventtime):
        uid = None
        if self.remote_job:
            active = self.printer.lookup_object("print_stats").get_status(eventtime)["filename"]
            if self.remote_job[0] == active:
                uid = self.remote_job[1]
        tools = self.colours.profile["tools"] if self.colours else {}
        lanes = (
            [int(tools[name][-1]) for name in sorted(tools)]
            if tools
            else ([int(self.slot[-1])] if self.slot else [])
        )
        feed = self.loader.status() if self.loader else None
        colour = self.colours.status() if self.colours else None
        # A separate Klippy query field keeps fault text, material definitions
        # and service tickets out of the reporter's inputs.
        reader_settings = (
            self.tags.settings.copy() if self.tags and self.tags.settings is not None else None
        )
        activity = {
            "reader_settings": reader_settings,
            "reading": self.tags.reading if self.tags else None,
            "preparation": {"phase": self.preparation["phase"]},
            "feed": {"phase": feed["phase"]} if feed else None,
            "colour": {
                name: colour[name]
                for name in ("automatic", "phase", "operation_slot", "auto_reload")
            }
            if colour
            else None,
        }
        return {
            "job_uid": uid,
            "box_activity": activity,
            "box_environment": self.environment.status(eventtime) if self.environment else None,
            "lanes": lanes,
            "slot": self.slot,
            "uart_only": self.uart_only,
            "trace_source": self.source,
            "reader_map": self.reader_map,
            "reader_settings": reader_settings,
            "reader_labels": self.tags.current_labels(eventtime) if self.tags else {},
            "panel": self.state,
            "instance": self.instance,
            "timelapse": self.timelapse.copy(),
            "preparation": self.preparation.copy(),
            "preparation_fault_id": self.preparation_fault_id
            if self.preparation["phase"] == "fault"
            else None,
            "panel_mesh": self.panel_mesh,
            "thermal_wait": self.thermal_wait,
            "feed": feed,
            "feed_fault_id": self.loader.fault_id if feed and feed["phase"] == "fault" else None,
            "colour": colour,
            "resume": self.resume.status(eventtime) if self.resume else None,
            "quiet": self.quiet.active(eventtime) if self.quiet else None,
        }

    def start(self):
        if self.panel:
            threading.Thread(target=self.watch, name="plus4-panel", daemon=True).start()

    def watch(self):
        import fcntl
        import termios

        try:
            import serial

            session = panel_session()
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
                        # Allow a full two-fragment batch to drain at 115200.
                        # Resume normal polling once the preview is complete.
                        if self.stop.wait(0.5 if report.get("picture_pending") else 1):
                            break
                finally:
                    fcntl.ioctl(port.fileno(), termios.TIOCNXCL)
        except Exception:
            # No reconnect or action retries. A fault before READY prevents
            # activation. Later faults must never terminate a running print.
            self.state = "fault"
            logging.getLogger(__name__).exception("Panel disconnected")


class QuietGate:
    """Keep quiet mode separate from a manually selected half-speed print."""

    def __init__(self, printer, devices):
        self.printer = printer
        self.devices = devices
        self.job = None
        hooks = printer.lookup_object("webhooks")
        hooks.register_endpoint("plus4/panel_quiet", self.handle)
        hooks.register_endpoint("plus4/panel_tune", self.tune)

    def active(self, now):
        if self.job is not None:
            lookup = self.printer.lookup_object
            if (
                lookup("plus4_panel").get_status(now)["job"] != self.job
                or lookup("gcode_move").get_status(now)["speed_factor"] != 0.5
            ):
                self.job = None
        return self.job is not None

    def tune(self, req):
        self.handle(req, keypad=True)

    def handle(self, req, *, keypad=False):
        fields = req.get_dict("event")
        with self.printer.lookup_object("gcode").get_mutex():
            accepted = not req.get_client_connection().is_closed() and self.apply(fields, keypad)
        req.send({"accepted": accepted})

    def apply(self, fields, keypad):
        now = self.printer.get_reactor().monotonic()
        lookup = self.printer.lookup_object
        panel = lookup("plus4_panel")
        service = self.devices
        flow = keypad and fields.get("action") == "flow.percent"
        factor = (
            lookup("gcode_move").get_status(now).get("extrude_factor" if flow else "speed_factor")
        )
        target = fields.get("value") if keypad else (100 if self.active(now) else 50)
        minimum = 90 if flow else 50
        if (
            fields.keys() != {"instance", "job", "sample", "value", "action", "factor"}
            or fields["instance"] != panel.instance
            or type(fields["job"]) is not int
            or fields["job"] <= 0
            or fields["job"] != panel.get_status(now)["job"]
            or type(fields["sample"]) not in (int, float)
            or not max(panel.last, now - 1.5) < fields["sample"] <= now
            or now - panel.last < 1.5
            or fields["action"] != ("flow.percent" if flow else "speed.percent")
            or type(fields["value"]) is not int
            or not minimum <= target <= 100
            or fields["value"] != target
            or type(fields["factor"]) not in (int, float)
            or type(factor) not in (int, float)
            or not minimum / 100 <= fields["factor"] <= 1
            or fields["factor"] != factor
            or self.printer.get_state_message()[1] != "ready"
            or service.state != "connected"
            or service.thermal_wait is not None
            or service.preparation["phase"] not in ("idle", "complete", "started")
            or (
                service.colours
                and (service.colours.phase != "printing" or service.colours.tools.pending)
            )
            or (service.loader and service.loader.phase not in ("idle", "confirmed"))
        ):
            return False

        # Reuse the pinned panel's SD, pause, M600, preflight and Box guard checks.
        class Refused(Exception):
            pass

        try:
            panel.apply(now, fields, Refused)
        except Refused:
            return False
        panel.last = now
        if not flow:
            self.job = fields["job"] if not keypad and target == 50 else None
        return True


class ResumeGate:
    """One short-lived operator release tied to one paused SD worker."""

    def __init__(self, printer, devices):
        self.printer = printer
        self.devices = devices
        self.token = None
        self.identity = None
        self.expires = 0
        self.last = -1
        self.external = devices.slot is None
        if self.external:
            self.inlet = printer.lookup_object("filament_switch_sensor filament")
            self.inlet_epoch = object()
            # The pinned switch forwards edges even while native runout
            # events are suppressed. Invalidate a permission on a brief loss.
            helper = self.inlet.runout_helper
            forward = helper.note_filament_present

            def observe(eventtime, is_filament_present):
                if helper.filament_present != is_filament_present:
                    self.inlet_epoch = object()
                return forward(eventtime, is_filament_present)

            helper.note_filament_present = observe
        printer.lookup_object("webhooks").register_endpoint("plus4/panel_resume", self.handle)

    def external_supply(self, now):
        """Bind either kind of paired release to an unchanged external filament path."""
        switch = self.inlet.get_status(now)
        if (
            self.devices.slot is not None
            or switch.get("enabled") is not True
            or switch.get("filament_detected") is not True
        ):
            return None
        if getattr(self.devices, "uart_only", False):
            return self.inlet_epoch
        box = self.printer.lookup_object("plus4_box box1").get_status(now)
        changes, edges = box.get("path_changes"), box.get("motion_edges")
        if (
            box.get("online") is not True
            or box.get("path_occupied") is not False
            or not all(type(n) is int and n >= 0 for n in (changes, edges))
        ):
            return None
        return self.inlet_epoch, changes, edges

    def paused(self, now):
        lookup = self.printer.lookup_object
        stats = lookup("print_stats")
        pause = lookup("pause_resume")
        sd = lookup("virtual_sdcard")
        job = lookup("plus4_job").get_status(now)
        if self.external:
            supply = self.external_supply(now)
            if supply is None:
                return None
        else:
            guard = lookup("plus4_box_guard")
            if guard.slot != self.devices.slot or guard.reason is not None:
                return None
            supply = guard.epoch
        if (
            self.devices.state != "connected"
            or self.printer.get_state_message()[1] != "ready"
            or stats.get_status(now)["state"] != "paused"
            or stats.last_pause_time is None
            or stats.print_start_time is None
            or sd.is_active()
            or sd.current_file is None
            or pause.is_paused is not True
            or pause.sd_paused is not True
            or pause.pause_command_sent is not True
            or lookup("gcode_macro M600").get_status(now)["pending"] is not False
            or job.get("checked") is not True
            or job.get("ok") is not True
        ):
            return None
        return (
            stats.print_start_time,
            stats.last_pause_time,
            sd.current_file,
            sd.file_position,
            supply,
        )

    def status(self, now):
        if self.token and (now >= self.expires or self.paused(now) != self.identity):
            self.token = self.identity = None
        return self.token

    def handle(self, req):
        gcode = self.printer.lookup_object("gcode")
        mutex = gcode.get_mutex()
        if mutex.test():
            raise req.error("Printer busy")
        with mutex:
            now = self.printer.get_reactor().monotonic()
            action = req.get_str("action")
            sample = req.get_float("sample")
            identity = self.paused(now)
            if (
                not identity
                or req.get_str("instance") != self.devices.instance
                or req.get_int("job") != int(identity[0] * 1e6)
                or not self.last < sample <= now
                or now - sample >= 2
                or sample < identity[1]
            ):
                raise req.error("Stale or unavailable paused job")
            self.last = sample
            if action == "permit":
                self.token = uuid.uuid4().hex
                self.identity = identity
                self.expires = now + 15
            elif action == "resume" and req.get_str("token") == self.status(now):
                self.token = self.identity = None
                # Keep the packaged file, sensor, homing and temperature checks.
                gcode.run_script_from_command("RESUME")
            else:
                raise req.error("Invalid or expired resume permission")
        req.send({"accepted": True})


def panel_session():
    from unofficial.screen.session import _Session

    class PairedSession(_Session):
        def _events(self, port, events, prefix=b""):
            from unofficial.screen.protocol import END

            # A short touch may win the race with sendme. Consume only the
            # exact remaining terminator and matching page report. The
            # interrupted poll carries no intent or fresh confirmation.
            if (
                self.page in (3, 35)
                and len(prefix) == 5
                and prefix[:2] == bytes([101, self.page])
                and prefix[3:] == END[:2]
            ):
                if port.read(6) != b"\xff" + bytes([102, self.page]) + END or port.in_waiting:
                    raise ValueError("Unconfirmed interrupted page")
                events.clear()
                self.gestures = []
                return
            # The pinned session lacks some Controls buttons. Pass all
            # other complete or partial events back to its normal decoder.
            release = getattr(self, "late_release", None)
            self.late_release = None
            if (self.page in (3, 35) or release) and not prefix and port.in_waiting:
                prefix = port.read(1)
                if prefix == bytes([0x65]):
                    prefix += port.read(6)
                    # A touch arriving *after* the page reply interrupts
                    # the property writes. Never reuse that poll's gestures.
                    if (
                        self.page in (3, 35)
                        and len(prefix) == 6
                        and prefix[1] == self.page
                        and prefix[3:] == END
                        and not port.in_waiting
                    ):
                        events.clear()
                        self.gestures = []
                        return
                    if prefix == release and not port.in_waiting:
                        prefix = b""
                    if (
                        len(prefix) == 7
                        and (
                            (
                                self.page == 35
                                and prefix[:2] == bytes([101, 35])
                                and prefix[2] in (3, 6, 7, 8, 9, 13, 35, 36, 37)
                            )
                            or (self.page == 3 and prefix[:3] == bytes([101, 3, 3]))
                        )
                        and prefix[3:4] in (b"\x00", b"\x01")
                        and prefix[4:] == END
                    ):
                        events.append(
                            {
                                "kind": "touch",
                                "page": self.page,
                                "widget": prefix[2],
                                "type_id": prefix[3],
                                "intent": "home.preview"
                                if self.page == 3
                                else {
                                    3: "heater.edit",
                                    13: "box.open",
                                    35: "files.open",
                                    36: "adjust.open",
                                    37: "settings.open",
                                }.get(prefix[2], "distance.select"),
                            }
                        )
                        if port.in_waiting:
                            if port.read(7) != prefix[:3] + b"\x00" + END or port.in_waiting:
                                raise ValueError("Ambiguous Controls gesture")
                            events.append(dict(events[0], type_id=0))
                        prefix = b""
            super()._events(port, events, prefix)
            # Keypad results are consumed on pages 18 and 36. Never replay
            # a delayed value on the parent. Retain direct heater packets
            # on panels that have never opened page 36, and always allow Off.
            if any(
                e["kind"] == "setting"
                and (
                    self.page == 17
                    or (
                        self.page == 35
                        and getattr(self, "heater_keypad", False)
                        and e["widget"] in (0, 1, 2)
                        and e["value"]
                    )
                )
                for e in events
            ):
                events.clear()
            self.gestures = events

    session = PairedSession("2.1.3", "2.1.3", controls=True, initialize=True)
    session.notice = None
    session.interruption = session.offered = None
    session.dismissed = {}
    return session


class _PanelSleep(Exception):
    """A complete sleep notification interrupted an ordinary page confirmation."""


class AutomaticTitle:
    """Handle paired panel traffic and substitute only confirmed print page titles."""

    LABELS: ClassVar = {
        "priming": "Priming",
        "end_parking": "Final park",
        "end_cutting": "Final cut",
        "end_withdrawing": "Final unload",
        "end_clear": "Checking clear",
        "end_return": "Finishing",
        "runout_wait": "Runout pause",
        "parking": "Parking",
        "spare_wait": "Checking spare",
        "draining": "Clearing tail",
        "cleared": "Tail cleared",
        "restoring": "Returning to print",
        "restored": "Resuming",
        "settling": "Waiting",
        "cutting": "Cutting",
        "unloading": "Unloading",
        "loading": "Loading",
        "stabilizing": "Checking path",
        "material_wait": "Nozzle temp",
        "purging": "Purging",
        "returning": "Returning",
        "fault": "Stopped",
    }

    def __init__(self, session, port):
        self.session, self.port = session, port
        self.label = None
        self.prefix = b""
        self.query = None
        self.source = session.page if getattr(session, "confirmed", None) else None
        # A release for a dismissed notice or a wake gesture can arrive
        # on the next page. Preserve every other frame.
        release = getattr(session, "deferred_release", None)
        session.deferred_release = None
        if release and port.in_waiting == 7:
            packet = port.read(7)
            if packet != release:
                self.prefix = packet

    @property
    def in_waiting(self):
        return len(self.prefix) + self.port.in_waiting

    def read(self, size):
        head, self.prefix = self.prefix[:size], self.prefix[size:]
        packet = head if len(head) == size else head + self.port.read(size - len(head))
        page, self.query = self.query, None
        if page is not None and size == 5:
            from unofficial.screen.protocol import END

            sleep = b"\x86" + END
            reply = bytes([102, page]) + END
            if packet == sleep and not self.in_waiting:
                raise _PanelSleep
            if (packet == reply or packet == sleep + b"\x66") and self.in_waiting == 4:
                extra = self.port.read(4)
                if packet + extra in (reply + sleep, sleep + reply):
                    raise _PanelSleep
                self.prefix = extra + self.prefix
        return packet

    def power_events(self, suspended):
        """Peek only at frame boundaries. Leave ordinary input for the page decoder."""
        from unofficial.screen.protocol import END

        waiting = self.port.in_waiting
        if waiting:
            self.prefix += self.port.read(min(96, waiting))
        data = self.prefix
        # GLOBAL omits the press/release byte. Accept a single navigation
        # gesture on its confirmed source page. Only repeated Files -> Home
        # is idempotent here. Mixed or stale taps never carry intent.
        if not suspended and self.source in (3, 4, 35) and data[:1] == b"\x65":
            if len(data) < 6:
                self.prefix += self.port.read(6 - len(data))
                data = self.prefix
            if (
                6 <= len(data) <= 48
                and len(data) % 6 == 0
                and not self.port.in_waiting
                and all(
                    data[i] == 101 and data[i + 3 : i + 6] == END for i in range(0, len(data), 6)
                )
            ):
                self.prefix = b""
                if self.source == 4 and data == (bytes([101, 4, 33]) + END) * (len(data) // 6):
                    data = data[:6]
                if (
                    len(data) == 6
                    and data[1] == self.source
                    and (self.source, data[2]) in ((3, 34), (3, 35), (35, 33), (4, 33))
                ):
                    self.prefix = data[:3] + b"\x01" + END
                return []
        if data[:1] == b"\x88" and len(data) < 4:
            self.prefix += self.port.read(4 - len(data))
            data = self.prefix
        if data == b"\x88" + END and not self.port.in_waiting:
            # Leave this frame buffered for the pinned idle-only startup path.
            return ["ready"]
        events = []
        release = None
        for _ in range(8):
            if not data:
                break
            code = data[0]
            if code in (134, 135):
                events.append("sleep" if code == 134 else "wake")
                if len(data) < 4:
                    data += self.port.read(4 - len(data))
                size = 4
            elif code == 101:
                size = 7
                release = data[:3] + b"\x00" + END if data[3:4] == b"\x01" else None
            elif code == 113:
                size = 8
            elif code == 112 and self.session.page == 23:
                size = data.find(END, 3, 69) + 3
            else:
                break
            if size < 4 or len(data) < size or data[size - 3 : size] != END:
                break
            data = data[size:]
        if not events and not suspended:
            return []
        if data or self.port.in_waiting:
            raise ValueError("Invalid or mixed panel sleep traffic")
        # A press or keypad result next to a power event never carries intent.
        self.session.deferred_release = release
        self.prefix = b""
        return events

    def update(self, status):
        self.label = None
        colour = status.get("plus4_handover", {}).get("colour")
        if not colour or colour.get("automatic") is not True:
            return
        phase = colour.get("phase")
        tool = status.get("plus4_tools", {}).get("pending_tool")
        if phase == "printing" and tool:
            phase = "settling"
        if phase in self.LABELS:
            suffix = f" - {tool}" if tool in ("T0", "T1", "T2", "T3") else ""
            if phase == "runout_wait" and not suffix:
                spare = colour.get("pending_spare")
                if spare in ("slot0", "slot1", "slot2", "slot3"):
                    suffix = " - " + spare
            self.label = ("Auto " + self.LABELS[phase] + suffix).encode("ascii")

    def write(self, frame):
        from unofficial.screen.protocol import END, PAGE_QUERY

        # Once navigation begins, an ambiguous reply must still fail closed.
        if frame.startswith(b"page "):
            self.source = None
        if frame == PAGE_QUERY:
            self.query, self.source = self.source, None

        if (
            self.label
            and self.session.page == 17
            and frame.startswith(b't5.txt="')
            and frame != b't5.txt=""' + END
        ):
            title = b't5.txt="' + self.label + b'"' + END
            if self.port.write(title) != len(title):
                raise OSError("Short automatic status write")
            return len(frame)
        return self.port.write(frame)

    def __getattr__(self, name):
        return getattr(self.port, name)


def single_press(events, page, widget):
    if not events:
        return False
    first = events[0]
    return (
        first.get("kind") == "touch"
        and first["page"] == page
        and first["widget"] == widget
        and first["type_id"] == 1
        and events in ([first], [first, dict(first, type_id=0)])
    )


def fan_events(port):
    from unofficial.screen.protocol import END, decode

    events = []
    while port.in_waiting:
        head = port.read(1)
        if not events and head == bytes([113]):
            data = head + port.read(7)
            if (
                len(data) == 8
                and data[1] == 35
                and data[2] in (22, 23, 24)
                and data.endswith(END)
                and not port.in_waiting
            ):
                # The stock slider uses a Controls setting even on the fan page.
                return [dict(decode(data[:-3]), page=58)]
            raise ValueError("Unexpected fan slider")
        if head != bytes([101]) or len(events) >= 2:
            raise ValueError("Unexpected fan gesture")
        data = head + port.read(6)
        if not events and data == bytes([101, 35, 22, 0]) + END and not port.in_waiting:
            break
        if (
            len(data) != 7
            or data[1] != 58
            or data[2] not in (0, 1, 2, 3, 6, 7, 8, 9, 22, 33, 34, 35, 36, 37)
            or data[3] not in (0, 1)
            or not data.endswith(END)
        ):
            raise ValueError("Invalid fan page event")
        intent = {35: "files.open", 36: "adjust.open", 37: "settings.open"}.get(
            data[2], "fan.touch"
        )
        events.append(
            {"kind": "touch", "page": 58, "widget": data[2], "type_id": data[3], "intent": intent}
        )
    return events


def fan_page(session, port, work, stop, current, sample=None):
    from unofficial.screen import bench
    from unofficial.screen.protocol import END, PAGE_QUERY
    from unofficial.screen.status import render

    previous, before = session.confirmed, session.stamp
    if sample:
        events = fan_events(port)
        session.stamp, _, _ = sample(before)
    else:
        events = []
        session.drag_until = 0
        session.drag_view = None
    status = current["status"]

    def write(frame):
        if stop.is_set() or port.in_waiting or bench.monotonic() >= current["deadline"]:
            raise ValueError("Interrupted fan refresh")
        if port.write(frame) != len(frame):
            raise OSError("Incomplete fan frame")

    if not sample:
        write(b"page 58" + END)
    write(PAGE_QUERY)
    if port.read(5) != bytes([102, 58]) + END:
        raise ValueError("Unconfirmed fan page")
    session.page = 58
    session.confirmed = status.get("plus4_panel")
    report = {
        "page": 58,
        "properties": 0,
        "action": None,
        "initialized": False,
        "sleeping": False,
        "box": None,
        "events": [e["kind"] for e in events],
    }
    if previous != session.confirmed or session.stamp - before > 2:
        events = []
    session.gestures = events
    catalog = panel_files.read(work, status)
    back = single_press(events, 58, 22)
    if not catalog or not catalog.manual_route or back or single_press(events, 58, 33):
        destination = (
            17
            if session.confirmed["job"]
            else 35
            if back and catalog and catalog.manual_route
            else 3
        )
        page, count = bench._refresh(
            port,
            session.panel,
            status,
            deadline=current["deadline"],
            stop=stop,
            seen=session.seen,
            session=session,
            navigate=destination,
        )
        if back or single_press(events, 58, 33):
            session.late_release = bytes([101, 58, events[0]["widget"], 0]) + END
        session.gestures = []
        return dict(report, page=page, properties=count)

    if single_press(events, 58, 9):
        session.drag_until = session.stamp + 4
    # Page 58 reuses the six temperature fields from Controls.
    frames = render(status, 35, panel="2.1.3")
    if len(frames) != 9:
        raise ValueError("Missing fan or heater reading")
    for frame in frames[:6]:
        write(frame)
        report["properties"] += 1
    for index, name in enumerate(manual.HEATERS.values()):
        heating = status.get(name, {}).get("target", 0) > 0
        for line in (
            f"b{index}.picc={115 if heating else 114}",
            f"b{index}.picc2={118 if heating else 116}",
            f"n{index}.pco={63488 if heating else 65535}",
        ):
            write(line.encode("ascii") + END)
            report["properties"] += 1
    if session.stamp >= session.drag_until or (events and events[0]["kind"] == "setting"):
        for i, name in enumerate(manual.PANEL_FANS):
            speed = status.get(name, {}).get("speed")
            if type(speed) not in (float, int) or not 0 <= speed <= 1:
                raise ValueError("Missing commissioned fan")
            pct = int(speed * 100)
            for line in (
                f"h{i}.val={pct}",
                f"n{i + 6}.val={pct}",
                f"b{i + 6}.picc={134 if speed else 131}",
                f"b{i + 6}.picc2={136 if speed else 135}",
            ):
                write(line.encode("ascii") + END)
                report["properties"] += 1
    return report


class HeaterButtons:
    """Remember a typed preset only while its page and acknowledgements agree."""

    def __init__(self):
        self.presets = {}
        self.pending = None

    def observe(self, targets, response, now):
        for widget, (expected, _) in list(self.presets.items()):
            if targets[widget] != expected:
                del self.presets[widget]
        if self.pending:
            request, widget, expected, preset, until = self.pending
            if now >= until or (response and response[0] == request):
                self.pending = None
                if (
                    now < until
                    and response == [request, "accepted"]
                    and targets[widget] == expected
                ):
                    self.presets[widget] = (expected, preset)

    def sent(self, request, widget, value, toggle, now):
        _, preset = self.presets.pop(widget, (0, None))
        # Only a button press preserves a preset across Off. Typing 0 clears it.
        preset = value or (preset if toggle else None)
        self.pending = (request, widget, value, preset, now + 3) if preset else None

    def toggle(self, widget, target):
        if target:
            return 0
        return self.presets.get(widget, (0, None))[1]


def manual_view(status, catalog, page):
    data = status.get("plus4_handover", {})
    stamp = status.get("toolhead", {}).get("print_time")
    if (
        not catalog
        or not catalog.manual_route
        or data.get("panel") != "connected"
        or type(stamp) not in (int, float)
        or data.get("thermal_wait") is not None
    ):
        return
    targets = tuple(status.get(name, {}).get("target") for name in manual.HEATERS.values())
    speeds = tuple(status.get(name, {}).get("speed") for name in manual.PANEL_FANS)
    return (catalog.manual_route, status["plus4_panel"].copy(), page, stamp, targets, speeds)


def controls(session, port, work, stop, report, current, previous, before):
    from unofficial.screen import bench
    from unofficial.screen.protocol import END

    old = getattr(session, "controls_view", None)
    session.controls_view = None
    page = report["page"]
    if page not in (3, 35, 58) or not report["properties"] or not session.confirmed:
        return
    status = current["status"]
    catalog = panel_files.read(work, status)
    view = manual_view(status, catalog, page)
    if not view:
        return
    _, _, _, stamp, targets, speeds = view
    continuous = (
        old is not None
        and old[:3] == view[:3]
        and previous == session.confirmed
        and 0 < session.stamp - before <= 2
    )
    if not continuous:
        session.distance = None
        session.buttons = HeaterButtons()
    session.buttons.observe(targets, catalog.response, session.stamp)
    session.controls_view = view
    events = getattr(session, "gestures", [])
    if page == 35 and continuous and old == view and single_press(events, 35, 3):
        keypad_confirm(port, stop, current, 36, opening=True)
        session.keypad = (35, 3, view, session.stamp + 30)
        session.heater_keypad = True
        session.page = 36
        session.distance = None
        session.gestures = []
        report.update(page=36, properties=0)
        return
    if page == 58:
        # While a finger is down the display is intentionally not refreshed.
        # Compare against the start of the edit, even across several polls.
        if single_press(events, 58, 9):
            session.drag_view = view if continuous and old == view else False
        elif session.drag_view is not None:
            if not continuous or old != view or session.drag_view != view:
                session.drag_view = False
            if events and events[0]["kind"] == "setting":
                allowed = session.drag_view == view and session.stamp < session.drag_until
                session.drag_view = None
                session.drag_until = 0
                if not allowed:
                    return
    widget = value = None
    if continuous and not report["action"] and events and events[0].get("page") == page:
        first = events[0]
        if (
            first["kind"] == "touch"
            and first["type_id"] == 1
            and events in ([first], [first, dict(first, type_id=0)])
        ):
            widget = first["widget"]
            if page == 3:
                if widget == 2:
                    widget, value = 11, 0
                elif widget in (4, 5, 6) and targets[widget - 4]:
                    widget, value = widget - 4, 0
            elif widget in (0, 1, 2):
                value = session.buttons.toggle(widget, targets[widget])
            elif page == 58:
                if widget in (6, 7, 8):
                    widget, value = widget + 16, 0 if speeds[widget - 6] else 100
            elif widget in (6, 7, 8, 9):
                session.distance = manual.DISTANCES[widget - 6]
            elif widget in (10, 11):
                value = 0
            elif widget in manual.AXES:
                value = session.distance
        elif first["kind"] == "setting" and len(events) == 1:
            widget, value = first["widget"], first["value"]

    def interrupted():
        return port.in_waiting or stop.is_set() or bench.monotonic() >= current["deadline"]

    for index, distance in enumerate(manual.DISTANCES if page == 35 else (), 6):
        selected = session.distance == distance
        for key, pic in (("picc", 114), ("picc2", 116)):
            if interrupted():
                session.controls_view = None
                return
            frame = f"b{index}.{key}={115 if selected else pic}".encode("ascii") + END
            if port.write(frame) != len(frame):
                raise OSError("Short distance selection write")
            report["properties"] += 1
    if value is None:
        return
    try:
        op = manual.panel_operation(widget, value)
    except ValueError:
        return
    # A newly applied target must not suppress an immediate Off gesture.
    if not (op.kind == "heat" and value == 0) and (
        old != view or session.stamp - session.last_action < 2
    ):
        return
    target = targets[widget] if op.kind == "heat" else 0
    if op.kind == "fan":
        target = speeds[widget - 22]
    if type(target) not in (int, float) or interrupted():
        return
    session.last_action = session.stamp
    gesture = {"widget": widget, "value": value, "target": target}
    request = uuid.uuid4().hex
    if op.kind == "heat":
        session.buttons.sent(request, widget, value, events[0]["kind"] == "touch", session.stamp)
    panel_files.send_box(
        work,
        catalog.manual_route,
        [
            request,
            session.stamp,
            session.confirmed["instance"],
            "panel-manual",
            gesture,
            stamp,
        ],
    )


def quiet_button(session, port, work, stop, report, current, previous, before):
    from unofficial.screen import actions, bench
    from unofficial.screen.protocol import END

    last = getattr(session, "quiet_view", None)
    session.quiet_view = None
    if report["page"] != 17 or not report["properties"] or not session.confirmed:
        return
    status = current["status"]
    data = status.get("plus4_handover", {})
    quiet = data.get("quiet")
    factor = status.get("gcode_move", {}).get("speed_factor")
    if type(quiet) is not bool or type(factor) not in (int, float) or not 0.5 <= factor <= 1:
        return

    def interrupted():
        return port.in_waiting or stop.is_set() or bench.monotonic() >= current["deadline"]

    for cmd in ("b13.picc=304", "b13.picc2=73") if quiet else ("b13.picc=303", "b13.picc2=305"):
        if interrupted():
            return
        frame = cmd.encode("ascii") + END
        if port.write(frame) != len(frame):
            raise OSError("Short quiet button update")
        report["properties"] += 1
    colour = data.get("colour")
    if (
        report["action"]
        or data.get("panel") != "connected"
        or data.get("thermal_wait") is not None
        or (colour and colour.get("phase") != "printing")
        or status.get("plus4_tools", {}).get("pending_tool")
        or (quiet and factor != 0.5)
    ):
        return
    setting = {
        "kind": "setting",
        "page": 17,
        "intent": "speed.percent",
        "value": 100 if quiet else 50,
    }
    event = actions.proposal([setting], 17, session.confirmed, status, session.stamp)
    if not event:
        return
    session.quiet_view = (session.confirmed, quiet, factor)
    press = {"kind": "touch", "page": 17, "widget": 13, "type_id": 1, "intent": "quiet.toggle"}
    if (
        previous != session.confirmed
        or last != session.quiet_view
        or not 0 < session.stamp - before <= 2
        or session.stamp - session.last_action < 2
        or getattr(session, "gestures", []) not in ([press], [press, dict(press, type_id=0)])
        or interrupted()
    ):
        return
    session.quiet_view = None
    session.last_action = session.stamp
    result = printctl.request(
        work, "plus4/panel_quiet", timeout=2, event=dict(event, factor=factor)
    )
    if result == {"accepted": True}:
        report["action"] = "quiet"


def tuning_view(status, stamp):
    from unofficial.screen import actions

    service = status.get("plus4_handover", {})
    colour = service.get("colour")
    panel = status.get("plus4_panel")
    move = status.get("gcode_move", {})
    factor = move.get("speed_factor")
    flow = move.get("extrude_factor")
    check = {"kind": "setting", "page": 17, "value": 100, "intent": "speed.percent"}
    if (
        not actions.proposal([check], 17, panel, status, stamp)
        or service.get("panel") != "connected"
        or service.get("thermal_wait") is not None
        or (colour and colour.get("phase") != "printing")
        or status.get("plus4_tools", {}).get("pending_tool")
        or type(factor) not in (int, float)
        or not 0.5 <= factor <= 1
        or type(flow) not in (int, float)
        or not 0.9 <= flow <= 1
    ):
        return None
    return panel.copy(), flow, factor, service.get("quiet")


def keypad_confirm(port, stop, current, page, *, opening=False):
    from unofficial.screen import bench
    from unofficial.screen.protocol import END, PAGE_QUERY

    for frame in ([f"page {page}".encode("ascii") + END] if opening else []) + [PAGE_QUERY]:
        if stop.is_set() or port.in_waiting or bench.monotonic() >= current["deadline"]:
            raise ValueError("Interrupted keypad navigation")
        if port.write(frame) != len(frame):
            raise OSError("Short keypad frame")
    if port.read(5) != bytes([102, page]) + END or port.in_waiting:
        raise ValueError("Unconfirmed keypad page")


def keypad_input(port, source, widget):
    from unofficial.screen.protocol import END, decode

    if not port.in_waiting:
        return None
    first = port.read(1)
    if first in (bytes([134]), bytes([135])):
        if port.read(3) != END:
            raise ValueError("Incomplete keypad sleep notification")
        return decode(first)
    if first == bytes([101]):
        frame = first + port.read(6)
        if frame == bytes([101, source, widget, 0]) + END and not port.in_waiting:
            return None
        if len(frame) != 7 or not frame.endswith(END):
            raise ValueError("Invalid keypad gesture")
        if port.in_waiting and port.read(7) != frame[:3] + bytes([0]) + END:
            raise ValueError("Mixed keypad gestures")
        if frame[1] == {14: 16, 17: 18, 35: 36}[source] and frame[3] == 1:
            return decode(frame[:-3])
        return {}
    if first != bytes([113]):
        raise ValueError("Unexpected keypad input")
    frame = first + port.read(7)
    if len(frame) != 8 or not frame.endswith(END):
        raise ValueError("Invalid keypad result")
    if port.in_waiting:
        # Reject both results, including a duplicate sent before the next poll.
        if port.read(8) != frame:
            raise ValueError("Mixed keypad results")
        return {}
    event = decode(frame[:-3])
    expected = {14: (4,), 35: (0, 1, 2)}.get(source, (widget,))
    if event["page"] != source or event["widget"] not in expected:
        return {}
    return event


def keypad_cycle(session, port, work, stop, current, sample, dispatch):
    from unofficial.screen import actions, bench
    from unofficial.screen.protocol import END

    source, widget, view, until = session.keypad
    report = {
        "page": session.page,
        "properties": 0,
        "action": None,
        "box": None,
        "initialized": False,
        "sleeping": False,
        "events": [],
    }
    result = keypad_input(port, source, widget)
    if source == 17:
        session.gestures = [result] if result and result.get("kind") == "touch" else []
    if result and result["kind"] in ("sleep", "wake"):
        session.sleeping = result["kind"] == "sleep"
        result = {}
    if session.sleeping:
        # Hold serial output until wake. No edit survives a sleep notification.
        session.keypad = (source, widget, view, -1)
        return dict(report, sleeping=True)
    before = session.stamp
    session.stamp, status, _ = sample(before)
    keypad_confirm(port, stop, current, session.page)
    panel = status["plus4_panel"]
    if source == 35:
        catalog = panel_files.read(work, status)
        observed = manual_view(status, catalog, 35)
        destination = 17 if panel["job"] else 35 if catalog and catalog.manual_route else 3
    else:
        observed = tuning_view(status, session.stamp)
        destination = 17 if panel["job"] else 3
    valid = 0 < session.stamp - before <= 2 and session.stamp < until and view == observed
    if valid and result is None:
        return report
    session.keypad = None
    session.gestures = []
    urgent = None
    if result and result["kind"] == "touch":
        session.late_release = bytes([101, session.page, result["widget"], 0]) + END
        if valid and source == 35 and result["widget"] == 33:
            destination = 3
            session.controls_view = None
        if valid and source == 17 and result["widget"] in (0, 1):
            urgent = actions.proposal([dict(result, page=17)], 17, view[0], status, session.stamp)
            if urgent and urgent["action"] == "cancel.dialog":
                destination = 53
        result = None
    page, count = bench._refresh(
        port,
        session.panel,
        status,
        deadline=current["deadline"],
        stop=stop,
        seen=session.seen,
        session=session,
        navigate=destination,
    )
    session.confirmed = panel
    report.update(page=page, properties=count)
    if urgent:
        if urgent["action"] == "cancel.dialog":
            session.cancel_until = session.stamp + 10
        elif urgent["action"] == "pause" and bench.monotonic() < current["deadline"]:
            session.last_action = session.stamp
            dispatch(urgent)
            report["action"] = "pause"
        return report
    if source == 35:
        if not valid:
            session.controls_view = None
        elif result:
            session.gestures = [result]
            report["events"] = ["setting"]
            controls(session, port, work, stop, report, current, view[1], before)
        return report
    if not valid or not result or session.stamp - session.last_action < 2:
        return report
    event = actions.proposal([result], source, view[0], status, session.stamp)
    if (
        event
        and not port.in_waiting
        and not stop.is_set()
        and bench.monotonic() < current["deadline"]
    ):
        session.last_action = session.stamp
        response = printctl.request(
            work, "plus4/panel_tune", timeout=2, event=dict(event, factor=view[widget - 1])
        )
        if response == {"accepted": True}:
            report.update(action=event["action"], events=["setting"])
    return report


def open_keypad(session, port, stop, current, report, previous, before):
    old = getattr(session, "tuning_view", None)
    session.tuning_view = None
    if report["page"] != 17 or not report["properties"] or report["action"]:
        return
    view = tuning_view(current["status"], session.stamp)
    session.tuning_view = view
    if (
        not view
        or old != view
        or previous != session.confirmed
        or not 0 < session.stamp - before <= 2
    ):
        return
    for widget in (2, 3):
        if single_press(session.gestures, 17, widget):
            keypad_confirm(port, stop, current, 18, opening=True)
            session.keypad = (17, widget, view, session.stamp + 30)
            session.page = 18
            session.tuning_view = session.quiet_view = None
            session.gestures = []
            report.update(page=18, properties=0)
            return


def suspend(session, work, events):
    source = session.page
    if getattr(session, "suspended", None) is None:
        session.suspended = session.confirmed.copy()
        session.confirmed = session.cancel_until = session.release = None
        session.controls_view = session.quiet_view = session.tuning_view = None
        session.keypad = session.home = session.late_release = None
        session.notice = None
        session.interruption = None
        session.gestures = []
        session.box = session.box_count = None
        if source in (28, 106, 107):
            # Cancel the outstanding request using the local bridge only.
            stamp = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
            panel_files.leave_network(work, source, session.browser, stamp)
        # Keep the ticket for a levelling operation already submitted. Rejoin
        # the progress view on wake so the operator can still stop that mesh.
        if source != 15:
            session.browser = None
    if events == ["ready"]:
        session.sleeping = False
        session.page = session.suspended = session.browser = None
        return None
    session.sleeping = not events or events[-1] == "sleep"
    return {
        "page": source,
        "properties": 0,
        "action": None,
        "box": None,
        "events": events,
        "initialized": False,
        "sleeping": session.sleeping,
    }


def job_page(previous, status):
    """Reacquire only a confirmed job or idle Home after a display interruption."""
    from unofficial.screen import actions

    panel = status["plus4_panel"]
    if (
        not actions._paired(panel)
        or previous["instance"] != panel["instance"]
        or status["webhooks"]["state"] != "ready"
    ):
        raise ValueError("Panel or printer changed during display interruption")
    state = status["print_stats"]["state"]
    if panel["job"]:
        if (
            state not in ("printing", "paused")
            or status["virtual_sdcard"]["is_active"] is not (state == "printing")
            or status["pause_resume"]["is_paused"] is not (state == "paused")
            or status.get("plus4_job", {}).get("checked") is not True
            or status.get("plus4_job", {}).get("ok") is not True
        ):
            raise ValueError("Unconfirmed job on wake")
        return 17
    if (
        state in ("standby", "complete", "cancelled", "error")
        and status["virtual_sdcard"]["is_active"] is False
        and status["pause_resume"]["is_paused"] is False
    ):
        return 3
    raise ValueError("Unconfirmed idle state on wake")


def power_cycle(session, display, work, stop, sample, current):
    """Suspend the companion's extended pages and reacquire the current job on wake."""
    from unofficial.screen import bench
    from unofficial.screen.protocol import END

    suspended = getattr(session, "suspended", None) is not None
    if not suspended and (not session.confirmed or session.page is None):
        return None
    events = display.power_events(suspended)
    if not events and not suspended:
        return None
    report = suspend(session, work, events)
    if not report or session.sleeping:
        return report
    previous, session.suspended = session.suspended, None
    source = session.page
    if source == 15:
        session.confirmed = previous
        return None
    session.stamp, status, deadline = sample(session.stamp)
    panel = status["plus4_panel"]
    target = job_page(previous, status)
    if target == 3 and source == 36:
        catalog = panel_files.read(work, status)
        if catalog and catalog.manual_route:
            target = 35
    if previous != panel:
        session.seen.pop(17, None)
    if source != target:
        keypad_confirm(display, stop, current, source)
        if source == 28:
            for command in (b"vis cp0,0", b"cp0.close()"):
                frame = command + END
                if stop.is_set() or display.in_waiting or bench.monotonic() >= deadline:
                    raise ValueError("Interrupted pairing cleanup")
                if display.write(frame) != len(frame):
                    raise OSError("Short pairing cleanup write")
    page, count = bench._refresh(
        display,
        session.panel,
        status,
        deadline=deadline,
        stop=stop,
        seen=session.seen,
        session=session,
        navigate=target if source != target else None,
    )
    if page != target:
        raise ValueError("Unconfirmed wake page")
    session.confirmed = panel
    return dict(report, page=page, properties=count)


def write_notice(display, stop, current, notice):
    from unofficial.screen import bench
    from unofficial.screen.protocol import END

    frame = f't0.txt="{notice.label}"'.encode("ascii") + END
    if stop.is_set() or display.in_waiting or bench.monotonic() >= current["deadline"]:
        raise ValueError("Interrupted error notice")
    if display.write(frame) != len(frame):
        raise OSError("Short error notice write")


class _PrintFailed(Exception):
    """The print ended after reading input but before dispatching a gesture."""


def open_notice(session, display, stop, current, report):
    status = current["status"]
    page = 45 if status["print_stats"]["state"] in ("cancelled", "error") else 44
    keypad_confirm(display, stop, current, page, opening=True)
    write_notice(display, stop, current, current["notice"])
    session.page = page
    session.confirmed = status["plus4_panel"].copy()
    session.home = session.controls_view = session.cancel_until = None
    session.keypad = session.quiet_view = session.tuning_view = None
    session.gestures = []
    session.notice = current["notice"]
    return dict(report, page=page, properties=1)


def notice_cycle(session, display, stop, sample, current):
    from unofficial.screen.protocol import END

    page = session.page
    press = bytes([101, page, 0, 1]) + END
    release = bytes([101, page, 0, 0]) + END
    events = []
    while display.in_waiting:
        packet = display.read(7)
        if packet not in (press, release) or len(events) >= 2:
            raise ValueError("Unexpected error notice gesture")
        events.append(packet)
    previous = session.stamp
    session.stamp, status, deadline = sample(previous)
    target = job_page(session.confirmed, status)
    keypad_confirm(display, stop, current, page)
    report = {
        "events": ["touch"] * len(events),
        "action": None,
        "sleeping": False,
        "box": None,
        "initialized": False,
        "page": page,
        "properties": 1,
    }
    notice = current["notice"]
    if events == [press]:
        session.deferred_release = release
    if target == 3 and notice:
        if (
            notice != session.notice
            or events not in ([press], [press, release])
            or not 0 < session.stamp - previous <= 2
        ):
            write_notice(display, stop, current, notice)
            session.notice = notice
            return report
        session.dismissed[notice.kind] = notice
    session.notice = None
    return leave_dialog(session, display, stop, report, status, deadline, target)


def leave_dialog(session, display, stop, report, status, deadline, target):
    from unofficial.screen import bench

    session.seen.pop(target, None)
    page, count = bench._refresh(
        display,
        session.panel,
        status,
        deadline=deadline,
        stop=stop,
        seen=session.seen,
        session=session,
        navigate=target,
    )
    session.confirmed = status["plus4_panel"]
    return dict(report, page=page, properties=count)


def interruption(status):
    recovery = status.get("plus4_recovery") or {}
    device = status.get("plus4_handover") or {}
    identity = (device.get("instance"), recovery.get("offer"), recovery.get("permit"))
    if (
        device.get("panel") == "connected"
        and all(isinstance(v, str) and re.fullmatch("[0-9a-f]{32}", v) for v in identity[:2])
        and isinstance(identity[2], str)
        and (not identity[2] or re.fullmatch("[0-9a-f]{32}", identity[2]))
    ):
        return identity
    return None


def interruption_cycle(session, display, work, stop, sample, current):
    from unofficial.screen import bench
    from unofficial.screen.protocol import END

    events = []
    while display.in_waiting:
        packet = display.read(7)
        if (
            len(events) >= 2
            or len(packet) != 7
            or packet[:2] != b"\x65\x38"
            or packet[2] > 2
            or packet[3] > 1
            or packet[4:] != END
        ):
            raise ValueError("Unexpected interrupted print gesture")
        events.append((packet[2], packet[3]))
    previous = session.stamp
    session.stamp, status, deadline = sample(previous)
    target = job_page(session.confirmed, status)
    keypad_confirm(display, stop, current, 56)
    report = {
        "page": 56,
        "action": None,
        "box": None,
        "sleeping": False,
        "initialized": False,
        "properties": 1,
        "events": ["touch"] * len(events),
    }
    button = events[0][0] if events else None
    if events == [(button, 1)]:
        session.deferred_release = bytes([101, 56, button, 0]) + END
    point = session.interruption
    valid = target == 3 and not current["notice"] and interruption(status) == point
    if valid and (
        button not in (0, 1)
        or events not in ([(button, 1)], [(button, 1), (button, 0)])
        or not 0 < session.stamp - previous <= 2
    ):
        return report
    report = leave_dialog(session, display, stop, report, status, deadline, target)
    session.interruption = None
    instance, offer, permit = point
    if (
        valid
        and (button == 1 or permit)
        and not display.in_waiting
        and not stop.is_set()
        and bench.monotonic() < deadline
    ):
        try:
            printctl.request(
                work,
                "plus4/power_loss",
                action="panel-discard" if button else "panel-resume",
                offer=offer,
                permit=permit,
                instance=instance,
                panel=session.confirmed["instance"],
                sample=session.stamp,
                print_time=status["toolhead"]["print_time"],
                timeout=1.5,
            )
        except (OSError, RuntimeError):
            # Never repeat a request with an ambiguous result.
            logging.getLogger(__name__).warning("Check interrupted print status before retrying")
    return report


def cycle(session, port, work, stop):
    confirmed = session.confirmed
    try:
        return _cycle(session, port, work, stop)
    except _PanelSleep:
        # The pinned session clears the last confirmation before querying.
        # Keep only its identity for checking the eventual wake.
        session.confirmed = confirmed
        return suspend(session, work, ["sleep"])


def _cycle(session, port, work, stop):
    from unofficial.screen import bench
    from unofficial.screen.status import OBJECTS

    data = {}
    current = {}
    display = AutomaticTitle(session, port)

    def sample(previous):
        # The pinned Klippy chelper timestamps samples and validates actions
        # against CLOCK_MONOTONIC_RAW. Session I/O deadlines use MONOTONIC.
        started = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        result = printctl.request(
            work,
            "objects/query",
            timeout=0.75,
            objects={
                **dict.fromkeys(
                    (
                        *OBJECTS,
                        "plus4_panel",
                        "output_pin caselight",
                        "plus4_handover",
                        "plus4_recovery",
                    )
                ),
                "toolhead": ["print_time"],
            },
        )
        stamp = result["eventtime"]
        deadline_origin = time.monotonic()
        now = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        bench._check_sample_time(stamp, previous, now, started)
        # Direct Klipper queries include {} for each absent requested object.
        # Omit those placeholders so the passive chamber probe is visible.
        status = {name: obj for name, obj in result["status"].items() if obj != {}}
        data.update(status.get("plus4_handover", {}))
        faults = list(incidents.faults(data, status.get("print_stats", {})))
        dismissed = getattr(session, "dismissed", {})
        session.dismissed = {f.kind: f for f in faults if dismissed.get(f.kind) == f}
        current["notice"] = next((f for f in faults if f.kind not in session.dismissed), None)
        display.update(status)
        if status.get("plus4_panel", {}).get("profile") != "2.1.3":
            raise ValueError("Missing commissioned panel endpoint")
        deadline = deadline_origin + bench._MAX_AGE - (now - min(started, stamp))
        current.update(status=status, deadline=deadline)
        return stamp, status, deadline

    def dispatch(event):
        if port.in_waiting or stop.is_set():
            raise ValueError("Panel event interrupted")
        if event["action"] == "cancel" and data.get("thermal_wait") is not None:
            reply = printctl.request(work, "plus4/panel_interrupt", timeout=1.5, event=event)
            if reply["wait_interrupted"]:
                return
        if (
            event["action"] == "cancel"
            and data.get("colour")
            and data["colour"]["phase"] in printctl.MOVING
        ):
            printctl.operate(work, "abort-change")
            return
        if printctl.request(work, "plus4/panel", timeout=1.5, event=event) != {"accepted": True}:
            raise ValueError("Panel event refused")

    previous = getattr(session, "release", None)
    session.release = None
    power = power_cycle(session, display, work, stop, sample, current)
    if power:
        return power
    if getattr(session, "notice", None):
        return notice_cycle(session, display, stop, sample, current)
    if getattr(session, "interruption", None):
        return interruption_cycle(session, display, work, stop, sample, current)
    before = session.stamp
    if getattr(session, "browser", None) is not None:
        report = panel_files.refresh(session, display, work, stop, sample, keypad_input)
        ticket = report.pop("abort_mesh", None)
        if ticket and data.get("preparation", {}).get("phase") == "running":
            try:
                printctl.request(
                    work,
                    "plus4/prepare",
                    action="panel-abort",
                    instance=data["instance"],
                    panel=session.confirmed["instance"],
                    sample=session.stamp,
                    ticket=ticket,
                    timeout=1.5,
                )
            except (RuntimeError, OSError):
                # Completion can race cancellation. Wait for the terminal response.
                pass
        return report
    confirmed = session.confirmed
    source = session.page

    def print_sample(previous):
        stamp, status, deadline = sample(previous)
        if (
            source in (17, 18, 53)
            and confirmed
            and confirmed["job"]
            and current.get("notice")
            and status["print_stats"]["state"] == "error"
            and job_page(confirmed, status) == 3
        ):
            session.stamp = stamp
            raise _PrintFailed
        return stamp, status, deadline

    try:
        if getattr(session, "keypad", None):
            return keypad_cycle(session, display, work, stop, current, print_sample, dispatch)
        if source == 58:
            report = fan_page(session, display, work, stop, current, sample)
        else:
            report = session.cycle(display, print_sample, stop=stop, dispatch=dispatch)
    except _PrintFailed:
        # The pinned print renderer rejects a stopped job. Confirm the old
        # page before leaving and never pass this gesture on to the dialog.
        keypad_confirm(display, stop, current, source)
        if len(session.gestures) == 1:
            gesture = session.gestures[0]
            if (
                gesture.get("kind") == "touch"
                and gesture.get("type_id") == 1
                and gesture["page"] == source
            ):
                from unofficial.screen.protocol import END

                session.deferred_release = bytes([101, source, gesture["widget"], 0]) + END
        report = {
            "events": [],
            "action": None,
            "sleeping": False,
            "box": None,
            "initialized": False,
        }
        return open_notice(session, display, stop, current, report)
    if source != 58:
        if (
            report["page"] == 3
            and report["properties"]
            and not report["events"]
            and source == 3
            and confirmed
            and confirmed == session.confirmed
            and 0 < session.stamp - before <= 2
            and data.get("panel") == "connected"
            and (current.get("notice") or interruption(current["status"]))
            and current["status"]["print_stats"]["state"]
            in ("standby", "cancelled", "complete", "error")
            and job_page(confirmed, current["status"]) == 3
        ):
            if current.get("notice"):
                return open_notice(session, display, stop, current, report)
            point = interruption(current["status"])
            if point != session.offered and (
                point[2] or not session.offered or point[:2] != session.offered[:2]
            ):
                keypad_confirm(display, stop, current, 56, opening=True)
                session.interruption = session.offered = point
                session.page = 56
                session.home = None
                return dict(report, page=56, properties=1)
        if (
            report["page"] == 35
            and report["properties"]
            and confirmed
            and confirmed == session.confirmed
            and 0 < session.stamp - before <= 2
            and getattr(session, "controls_view", None)
            and single_press(session.gestures, 35, 22)
        ):
            catalog = panel_files.read(work, current["status"])
            if (
                catalog
                and catalog.manual_route
                and session.controls_view[:3] == (catalog.manual_route, confirmed, 35)
            ):
                report = fan_page(session, display, work, stop, current)
    quiet_button(session, port, work, stop, report, current, confirmed, before)
    controls(session, port, work, stop, report, current, confirmed, before)
    open_keypad(session, display, stop, current, report, confirmed, before)
    if report["page"] != 3 or not report["properties"] or not session.confirmed:
        session.home = None
    if (
        report["page"] in (3, 35, 58)
        and report["properties"]
        and confirmed
        and confirmed == session.confirmed
        and 0 < session.stamp - before <= 2
    ):

        def pressed(widget, intent):
            button = {
                "kind": "touch",
                "page": report["page"],
                "widget": widget,
                "type_id": 1,
                "intent": intent,
            }
            return session.gestures in ([button], [button, dict(button, type_id=0)])

        box = report["page"] == 35 and pressed(13, "box.open")
        network = report["page"] == 3 and pressed(1, "network.open")
        settings = pressed(37, "settings.open")
        adjust = pressed(36, "adjust.open")
        if box or network or settings or adjust or pressed(35, "files.open"):
            catalog = panel_files.read(work, current["status"])
            if (
                catalog
                and (not box or panel_files.material_page(current["status"]))
                and (not network or catalog.network)
                and (not adjust or catalog.adjust_route)
                and (
                    not settings
                    or catalog.system_route
                    or catalog.network
                    or catalog.more
                    or catalog.updates
                )
            ):
                page = None
                if adjust:
                    page = 95
                elif network:
                    page = 62
                elif settings:
                    page = 29 if catalog.system_route else 33 if catalog.more else 32
                session.controls_view = None
                return panel_files.browse(
                    session,
                    display,
                    current["status"],
                    current["deadline"],
                    stop,
                    report,
                    catalog,
                    True,
                    work,
                    box_page=box,
                    settings_page=page,
                )
        if report["page"] == 3:
            opened = panel_files.home(
                session, display, work, stop, report, current, pressed(3, "home.preview")
            )
            if opened:
                return opened
    # Only a fresh, isolated press between two confirmed print-page samples.
    # A permission issued after the touch cannot cause motion.
    panel = session.confirmed
    if (
        report["page"] == 17
        and report["properties"]
        and panel
        and panel["job"] > 0
        and data.get("resume")
        and not report["action"]
    ):
        session.release = (panel, data["instance"], data["resume"])
        gestures = getattr(session, "gestures", [])
        press = {
            "kind": "touch",
            "page": 17,
            "widget": 1,
            "type_id": 1,
            "intent": "print.pause_resume",
        }
        if (
            previous == session.release
            and 0 < session.stamp - before <= 2
            and gestures in ([press], [press, dict(press, type_id=0)])
            and not port.in_waiting
            and not stop.is_set()
        ):
            session.release = None
            result = printctl.request(
                work,
                "plus4/panel_resume",
                timeout=2,
                action="resume",
                instance=data["instance"],
                job=panel["job"],
                token=data["resume"],
                sample=session.stamp,
            )
            if result != {"accepted": True}:
                raise ValueError("Resume refused")
            report["action"] = "resume"
    return report
