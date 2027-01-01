"""Cold, single-lane automatic loading in Klippy file-output tests only."""

from unofficial.box.transport import Transport

from . import printing

BOX = "plus4_box box1"
SWITCH = "filament_switch_sensor filament"


class Feed:
    def __init__(self, printer, slot):
        if not printer.get_start_args().get("debugoutput"):
            raise ValueError("Feeding requires MCU file output")
        if slot not in ("slot0", "slot1", "slot2", "slot3"):
            raise ValueError("Expected one known lane")
        self.printer = printer
        self.slot = slot
        self.phase = "idle"
        self.increments = 0

    def run(self, after_step):
        # Each request is one-shot. No retries after timeout, partial load or
        # failed disable. The simulated motion budget is the bench window.
        if self.phase != "idle" or not printing.idle(self.printer):
            raise ValueError("Expected a new feed on a cool idle printer")
        self.phase = "fault"
        lookup = self.printer.lookup_object
        reactor = self.printer.get_reactor()
        drive = lookup("plus4_box_drive plus4_lane" + self.slot[-1])
        guard = lookup("plus4_box_guard")
        plan = Transport(max_age=2, stall_timeout=3, operation_timeout=6)
        initial = None

        def observe(action):
            nonlocal initial
            now = reactor.monotonic()
            status = {
                name: lookup(name).get_status(now)
                for name in ("webhooks", "pause_resume", "print_stats", BOX, SWITCH)
            }
            box = status[BOX]
            counters = box["lane_changes"]
            armed = guard.get_status(now)
            if (
                armed["state"] != "disarmed"
                or armed["latched"] is not False
                or counters is None
                or len(counters) != 4
                or (initial is not None and counters != initial)
                or self.printer.get_state_message()[1] != "ready"
                or lookup("virtual_sdcard").get_status(now)["file_path"] is not None
                or lookup("gcode_macro M600").get_status(now)["pending"] is not False
                or lookup("pause_resume").pause_command_sent
                or not printing.cold(self.printer, now)
            ):
                raise ValueError("Feed conditions changed")
            initial = list(counters)
            result = plan.step(
                status,
                sampled_at=now,
                now=reactor.monotonic(),
                action=action,
                slot=self.slot if action == "select" else None,
            )
            if result["reason"]:
                raise ValueError(result["reason"])
            return result

        if drive.commanded_pos != 0 or observe("select")["phase"] != "selected":
            raise ValueError("Expected a clear path and present lane")
        observe("load")
        while plan.feed_request() == (self.slot, 1) and self.increments < 4:
            self.increments += 1
            try:
                drive.do_enable(True)
                drive.do_move(0.25 * self.increments, speed=1.0, accel=5.0, sync=True)
                lookup("toolhead").wait_moves()
            finally:
                drive.do_enable(False)
            after_step(self.increments)
            if observe("observe")["phase"] == "loaded":
                self.phase = "awaiting_confirmation"
                return
        raise ValueError("Feed limit reached without inlet confirmation")
