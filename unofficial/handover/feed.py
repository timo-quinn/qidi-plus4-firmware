"""One attended, cold Box load. No insertion hook, heating, cutter or retry."""

import json
import uuid

if __package__:
    from . import printing
else:
    import printing

BOX = "plus4_box box1"
SWITCH = "filament_switch_sensor filament"


def section(slot, limits):
    from unofficial.box.config import DRIVES

    lane = int(slot[-1])
    step, direction, enable = DRIVES[lane]
    invert = "!" if limits["invert_dir"] else ""
    return (
        f"[plus4_handover plus4_lane{lane}]\n"
        f"step_pin: mcu_box1:{step}\ndir_pin: {invert}mcu_box1:{direction}\n"
        f"enable_pin: !mcu_box1:{enable}\nmicrosteps: 16\n"
        f"rotation_distance: {limits['rotation_distance']}\n"
        "step_pulse_duration: 0.000000100\n"
    )


def drive(config):
    from extras import manual_stepper
    from extras.plus4_box_drive import restrict_lane

    class FeedMotor(manual_stepper.ManualStepper):
        def cmd_MANUAL_STEPPER(self, gcmd):
            raise gcmd.error("Use the dedicated cold load request")

    motor = FeedMotor(config)
    name = config.get_name()
    if len(motor.steppers) != 1 or motor.steppers[0].get_name() != name:
        raise config.error("Expected one calibrated feed drive")
    restrict_lane(motor.printer.lookup_object("gcode").mux_commands, name, config.error)
    return motor


class Loader:
    def __init__(self, config, slot, instance):
        self.printer = config.get_printer()
        self.slot = slot
        self.instance = instance
        self.limits = json.loads(config.get("feed"))
        self.motor = self.printer.lookup_object("plus4_handover plus4_lane" + slot[-1])
        self.phase = "idle"
        self.fault_id = None
        self.travel = 0
        self.reason = None
        self.cancel = False
        self.last = -1
        self.printer.lookup_object("webhooks").register_endpoint("plus4/feed", self.handle)

    def status(self):
        return {"phase": self.phase, "mm": self.travel, "reason": self.reason}

    def handle(self, req):
        action = req.get_str("action")
        stamp = req.get_float("sample")
        now = self.printer.get_reactor().monotonic()
        if (
            req.get_str("instance") != self.instance
            or req.get_str("slot") != self.slot
            or not self.last < stamp <= now
            or now - stamp >= 2
        ):
            raise req.error("Stale or unrelated load request")
        self.last = stamp
        if action == "abort-feed":
            self.cancel = True
        else:
            mutex = self.printer.lookup_object("gcode").get_mutex()
            if mutex.test() or action not in ("feed", "reset-feed"):
                raise req.error("Printer busy or unsupported request")
            with mutex:
                try:
                    self.run(req.get_client_connection(), reset=action == "reset-feed")
                except ValueError as exc:
                    raise req.error(str(exc)) from exc
        req.send(self.status())

    def sample(self, client):
        lookup = self.printer.lookup_object
        now = self.printer.get_reactor().monotonic()

        def status(name):
            return lookup(name).get_status(now)

        box = status(BOX)
        switch = status(SWITCH)
        guard = status("plus4_box_guard")
        sd = status("virtual_sdcard")
        if (
            client.is_closed()
            or self.cancel
            or self.printer.get_state_message()[1] != "ready"
            or guard["state"] != "disarmed"
            or guard["latched"] is not False
            or sd["file_path"] is not None
            or sd["is_active"] is not False
            or status("pause_resume")["is_paused"] is not False
            or lookup("pause_resume").pause_command_sent is not False
            or status("print_stats")["state"] not in ("standby", "cancelled", "complete")
            or status("gcode_macro M600")["pending"] is not False
            or not printing.cold(self.printer, now)
        ):
            raise ValueError("Feed interrupted or printer conditions changed")
        if (
            box["online"] is not True
            or box["motion_mode"] != "polling"
            or box["auto_insert"] is not False
            or switch["enabled"] is not True
            or type(switch["filament_detected"]) is not bool
            or type(box["path_occupied"]) is not bool
            or box["present"][int(self.slot[-1])] is not True
            or len(box["present"]) != 4
            or not all(type(v) is bool for v in box["present"])
            or not box["lane_changes"]
            or len(box["lane_changes"]) != 4
            or not all(
                type(v) is int and v >= 0
                for v in (*box["lane_changes"], box["path_changes"], box["motion_edges"])
            )
        ):
            raise ValueError("Check the lane, switches and encoder")
        return box, switch["filament_detected"]

    def run(self, client, *, reset=False):
        if not printing.idle(self.printer):
            raise ValueError("Check for idle and cold conditions")
        if not reset and self.phase != "idle":
            raise ValueError("Inspect and clear the path before resetting")
        self.cancel = False
        reactor = self.printer.get_reactor()
        start = reactor.monotonic()
        changed = self.printer.lookup_object(BOX).changed
        initial, inlet = self.sample(client)
        if initial["path_occupied"] or inlet or changed is None or start - changed < 2:
            raise ValueError("Expected clear path and stable inputs for two seconds")
        self.travel = 0
        self.reason = None
        if reset:
            self.phase = "idle"
            self.fault_id = None
            return
        self.phase = "to_path"
        try:
            try:
                self.motor.do_set_position(0)
                self.advance(client, reactor, initial, start)
            finally:
                self.motor.do_enable(False)
        except Exception as exc:
            self.fault_id = uuid.uuid4().hex
            self.phase = "fault"
            self.reason = str(exc) if isinstance(exc, ValueError) else "Drive error"
            raise
        self.phase = "awaiting_confirmation"

    def advance(self, client, reactor, initial, start):
        limits = self.limits
        increment = printing.mm(limits["step_mm"])
        gap = printing.mm(limits["gap_mm"])
        total = printing.mm(limits["total_max_mm"])
        path_max = printing.mm(limits["path_max_mm"])
        travel = 0
        tool = self.printer.lookup_object("toolhead")
        baseline = edges = initial["motion_edges"]
        last_edge = 0
        previous = start
        while True:
            box, inlet = self.sample(client)
            now = reactor.monotonic()
            if not 0 <= now - previous < 2 or not 0 <= now - start < 1200:
                raise ValueError("Feed timed out or lost sensor supervision")
            previous = now
            if (
                box["lane_changes"] != initial["lane_changes"]
                or box["present"] != initial["present"]
            ):
                raise ValueError("Spool changed")
            shared = box["path_occupied"]
            if (
                box["path_changes"] - initial["path_changes"] != int(shared)
                or box["motion_edges"] < edges
                or (not self.travel and box != initial)
            ):
                raise ValueError("Unexpected path or encoder activity")
            if box["motion_edges"] > edges:
                edges = box["motion_edges"]
                last_edge = travel
            if self.phase == "to_path":
                if inlet:
                    raise ValueError("Early inlet switch")
                if shared:
                    if edges == baseline:
                        raise ValueError("No encoder evidence at path")
                    self.phase = "to_inlet"
                    baseline = edges
            elif not shared:
                raise ValueError("Path released")
            elif inlet:
                if edges == baseline:
                    raise ValueError("No encoder evidence at inlet")
                return
            target = travel + increment
            if target > total or (self.phase == "to_path" and target > path_max):
                raise ValueError("Feed travel limit")
            if target - last_edge > gap:
                raise ValueError("Encoder gap limit")
            self.motor.do_move(float(target), speed=4.0, accel=20.0, sync=True)
            travel = target
            self.travel = float(target)
            tool.wait_moves()
            # Allow input polling between increments. Never queue the next
            # increment before the previous motion and this sample gap finish.
            reactor.pause(reactor.monotonic() + 0.15)
