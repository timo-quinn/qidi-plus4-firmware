"""Display-only Plus4 job phases. Never use client labels to authorise work."""

MAIN = frozenset(
    [
        "ready",
        "filament_load",
        "filament_unload",
        "bed_heating",
        "chamber_heating",
        "homing",
        "leveling_gantry",
        "calibrating_z",
        "meshing",
        "extruder_heating",
        "purging",
        "printing",
        "pausing",
        "cancelling",
        "completing",
        "clear_nozzle",
        "leveling_calibration",
        "extruder_cooling",
        "z_tilt_homing",
        "input_shaping",
        "print_start",
        "print_completing",
        "filament_load_6",
        "filament_unload_7",
    ]
)

PREPARING = {
    "bed-heating": ("bed_heating", "Heating"),
    "home": ("homing", "Homing"),
    "tram": ("leveling_gantry", "Tramming"),
    "home-z": ("z_tilt_homing", "Homing"),
    "mesh": ("meshing", "Probing"),
    "entry": ("print_start", "Moving to entry"),
    "feed": ("filament_load", "Loading"),
}
CHANGING = {
    "box_start": ("ready", "Service travel"),
    "box_insert_wait": ("completing", "Checking spool"),
    "box_insert": ("filament_load", "Inserting"),
    "box_insert_back": ("filament_unload", "Parking"),
    "box_insert_settle": ("completing", "Checking path"),
    "box_eject": ("filament_unload", "Ejecting"),
    "box_eject_settle": ("completing", "Checking release"),
    "box_feed": ("filament_load", "Loading"),
    "box_settle": ("filament_load", "Checking path"),
    "box_heat": ("extruder_heating", "Nozzle temp"),
    "box_purge": ("purging", "Purging"),
    "box_cut": ("filament_unload", "Cutting"),
    "box_withdraw": ("filament_unload", "Unloading"),
    "box_clear": ("filament_unload", "Checking clear"),
    "box_return": ("completing", "Returning"),
    "box_done": ("completing", "Finishing"),
    "initial_feed": ("filament_load", "Loading"),
    "initial_stable": ("filament_load", "Checking path"),
    "heating": ("print_start", "Starting"),
    "priming": ("purging", "Priming"),
    "runout_wait": ("pausing", "Runout"),
    "settling": ("pausing", "Pausing"),
    "spare_wait": ("pausing", "Checking spare"),
    "parking": ("pausing", "Parking"),
    "draining": ("filament_unload", "Clearing tail"),
    "cleared": ("filament_unload", "Tail cleared"),
    "cutting": ("filament_unload", "Cutting"),
    "check_cut": ("filament_unload", "Check cut"),
    "unloading": ("filament_unload", "Unloading"),
    "loading": ("filament_load", "Loading"),
    "stabilizing": ("filament_load", "Checking path"),
    "check_load": ("filament_load", "Check load"),
    "purging": ("purging", "Purging"),
    "returning": ("filament_load", "Returning"),
    "restoring": ("filament_load", "Returning"),
    "restored": ("filament_load", "Resuming"),
    "end_parking": ("print_completing", "Parking"),
    "end_cutting": ("filament_unload", "Cutting"),
    "end_withdrawing": ("filament_unload", "Unloading"),
    "end_clear": ("filament_unload", "Checking path"),
    "end_return": ("print_completing", "Finishing"),
}


class PrintStatus:
    def __init__(self, printer, interrupts):
        self.printer = printer
        self.interrupts = interrupts
        self.owner = None
        self.override = None
        self.stack = []
        gcode = printer.lookup_object("gcode")
        for name, handler in (
            ("SET_PRINT_MAIN_STATUS", self.set_main),
            ("SET_PRINT_SUB_STATUS", self.set_sub),
            ("PUSH_PRINT_STATUS", self.push),
            ("POP_PRINT_STATUS", self.pop),
        ):
            gcode.register_command(name, handler)

    def current(self, now):
        stats = self.printer.lookup_object("print_stats").get_status(now)
        state = stats["state"]
        owner = stats.get("filename"), state in ("printing", "paused")
        if owner != self.owner:
            self.override = None
            self.stack.clear()
            self.owner = owner

        priority = self.service_labels(state)
        if priority:
            return (*priority, 0)
        if self.override:
            return self.override
        if state == "printing":
            return "printing", "Printing", 0
        return "ready", "", 0

    def service_labels(self, state):
        device = self.printer.lookup_object("plus4_handover")
        prep = device.preparation
        colour = device.colours
        feed = device.loader
        gate = self.interrupts
        if (
            gate.cancelled
            or (prep["phase"] == "running" and gate.preparation.cancel)
            or (feed and feed.phase in ("to_path", "to_inlet") and feed.cancel)
            or (
                colour
                and colour.phase not in ("fault", "ended", "idle", "printing")
                and colour.abort
            )
        ):
            return "cancelling", "Cancelling"
        if gate.heating:
            return gate.heating, "Heating"
        if prep["phase"] in ("running", "dispatching"):
            return PREPARING.get(prep.get("step"), ("print_start", "Preparing"))
        if colour:
            if colour.phase == "material_wait":
                if colour.temperature(colour.dest) < colour.temperature(colour.origin):
                    return "extruder_cooling", "Cooling"
                return "extruder_heating", "Heating"
            if colour.phase in CHANGING:
                return CHANGING[colour.phase]
        if feed and feed.phase in ("to_path", "to_inlet", "awaiting_confirmation"):
            return (
                "filament_load",
                "Check load" if feed.phase == "awaiting_confirmation" else "Loading",
            )
        if (
            state == "error"
            or (colour and colour.phase == "fault")
            or (feed and feed.phase == "fault")
        ):
            return "ready", "Stopped"
        if state == "paused":
            return "pausing", "Paused"
        return None

    def get_status(self, eventtime):
        main, sub, step = self.current(eventtime)
        return {
            "main_status": main,
            "sub_status": sub,
            "main_status_stack": [main for main, _ in self.stack],
            "sub_status_stack": [sub for _, sub in self.stack],
            "current_step": step,
        }

    def labels(self):
        return self.current(self.printer.get_reactor().monotonic())

    @staticmethod
    def message(gcmd):
        value = gcmd.get("SUB_STATUS", "")
        if len(value) > 128 or not value.isprintable():
            raise gcmd.error("Expected a short printable status message")
        return value

    def set_main(self, gcmd):
        main = gcmd.get("MAIN_STATUS", "")
        if main not in MAIN:
            raise gcmd.error("Unknown print phase")
        current, sub, step = self.labels()
        message = sub if gcmd.get_int("KEEP_SUB", 0) else self.message(gcmd)
        self.override = main, message, step if (main, message) == (current, sub) else 0

    def set_sub(self, gcmd):
        main, sub, step = self.labels()
        message = self.message(gcmd)
        self.override = main, message, step + int(message != sub)

    def push(self, gcmd):
        pair = self.labels()[:2]
        if len(self.stack) >= 32:
            raise gcmd.error("Print status stack full")
        self.stack.append(pair)

    def pop(self, gcmd):
        main, sub, step = self.labels()
        if self.stack:
            # 2.1.3 POP applies KEEP_SUB even though it saves both labels.
            restored, _ = self.stack.pop()
            self.override = restored, sub, step if main == restored else 0
