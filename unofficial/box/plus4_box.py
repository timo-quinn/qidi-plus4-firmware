"""Klipper extra for the Plus4 Box switches and motion encoder."""

from __future__ import annotations

import re

DEVICE = re.compile(
    r"/dev/serial/by-id/usb-Klipper_(stm32f401xc|QIDI_BOX_V1_1\.1\.1)_"
    r"[A-Za-z0-9][A-Za-z0-9_.-]*-if00"
)

# One standard Klipper button group. A callback includes all six bits.
LANE_PINS = ("PA0", "PB3", "PA13", "PA7")
INPUT_MASK = 0x3F
INITIAL_MARKER = 0x80
# Active-high white and red, in physical order A through D.
INDICATOR_PINS = (("PA1", "PA2"), ("PB4", "PB5"), ("PA14", "PA15"), ("PC4", "PC5"))


class Plus4Box:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.name = config.get_name().split()[-1]
        if not re.fullmatch(r"box[1-4]", self.name):
            raise config.error("Expected [plus4_box box1] through [plus4_box box4]")
        self.ready = False
        self.sample = None
        self.changed = None
        self.motion_edges = 0
        self.lane_changes = [0] * 4
        self.path_changes = 0
        self.last_edge = None
        mcu = "mcu_" + self.name
        pins = [f"{mcu}:{pin}" for pin in LANE_PINS] + [f"^{mcu}:PB1", f"^{mcu}:PB0"]
        buttons = self.printer.load_object(config, "buttons")
        buttons.register_buttons(pins, self.on_sample)
        self.printer.register_event_handler("klippy:mcu_identify", self.prepare_inputs)
        self.printer.register_event_handler("klippy:ready", self.on_ready)
        self.printer.register_event_handler("klippy:shutdown", self.on_stop)
        self.printer.register_event_handler("klippy:disconnect", self.on_stop)
        self.printer.lookup_object("gcode").register_mux_command(
            "PLUS_FOUR_BOX_STATUS",
            "BOX",
            self.name,
            self.cmd_status,
            desc="Inspect the polled Plus4 Box inputs",
        )

    def prepare_inputs(self):
        # At identification all pins are registered, before Klipper builds
        # buttons_query. Only adapt a dedicated six-pin group on this MCU.
        buttons = self.printer.lookup_object("buttons")
        group = buttons.mcu_buttons.get("mcu_" + self.name)
        if (
            group is None
            or len(group.pin_list) != 6
            or group.invert
            or group.callbacks != [(INPUT_MASK, 0, self.on_sample)]
        ):
            raise self.printer.config_error("Expected a dedicated six-input Box button group")
        # The MCU seeds its debounce state from invert. A spare bit cannot
        # occur in a six-pin scan, so even six low inputs produce a report.
        # Klipper XORs invert back into each report and filters unchanged
        # groups. Include the marker in that filter, never in sensor data.
        group.invert = INITIAL_MARKER
        group.callbacks[0] = (INPUT_MASK | INITIAL_MARKER, 0, self.decode_inputs)

    def decode_inputs(self, eventtime, bits):
        self.on_sample(eventtime, bits & INPUT_MASK)

    def on_ready(self):
        self.ready = True

    def on_stop(self):
        self.ready = False
        self.sample = self.last_edge = self.changed = None
        self.motion_edges = 0
        self.lane_changes = [0] * 4
        self.path_changes = 0

    def on_sample(self, eventtime, bits):
        # Only observe. No insertion, retraction, RFID scan or runout action here.
        self.changed = eventtime
        if self.sample is not None:
            changed = self.sample ^ bits
            if changed & 0x10:
                self.path_changes += 1
            if changed & 0x20:
                self.motion_edges += 1
                self.last_edge = eventtime
            # A spool can leave and return between two Moonraker queries.
            if changed & 0x0F:
                for i in range(4):
                    if changed & (1 << i):
                        self.lane_changes[i] += 1
        self.sample = bits

    def get_status(self, eventtime):
        value = self.sample if self.ready else None
        return {
            "online": self.ready,
            "present": [None if value is None else not bool(value & (1 << i)) for i in range(4)],
            "lane_changes": None if value is None else self.lane_changes.copy(),
            "path_occupied": None if value is None else not bool(value & 0x10),
            "path_changes": self.path_changes if value is not None else None,
            "motion_edges": self.motion_edges,
            "last_motion": self.last_edge,
            "motion_mode": "polling",
            "auto_insert": False,
        }

    def cmd_status(self, gcmd):
        state = self.get_status(self.printer.get_reactor().monotonic())
        marks = {None: "?", True: "present", False: "empty"}
        lanes = " ".join(
            f"{letter}={marks[present]}" for letter, present in zip("ABCD", state["present"])
        )
        gcmd.respond_info(
            f"{self.name} {lanes} path={marks[state['path_occupied']]} "
            f"motion_edges={self.motion_edges} polling auto_insert=off"
        )


def require_idle(printer, box_name, gcmd):
    """Require positive evidence of an idle printer before any explicit operation."""
    now = printer.get_reactor().monotonic()
    stats = printer.lookup_object("print_stats", None)
    timeout = printer.lookup_object("idle_timeout", None)
    box = printer.lookup_object("plus4_box " + box_name, None)
    if not stats or stats.get_status(now).get("state") not in ("standby", "complete", "cancelled"):
        raise gcmd.error("A known idle print state is required")
    # A host pause can leave print_stats in standby. Diagnostics omit pause_resume.
    pause = printer.lookup_object("pause_resume", None)
    if pause is not None:
        status = pause.get_status(now)
        if not isinstance(status, dict) or status.get("is_paused") is not False:
            raise gcmd.error("Printer is paused or pause state is unknown")
    if not timeout or timeout.get_status(now).get("state") not in ("Ready", "Idle"):
        raise gcmd.error("Printer motion or idle state is unknown")
    if not box or not box.ready or box.sample is None:
        raise gcmd.error("Box has no current input sample")
    state = box.get_status(now)
    if state["path_occupied"] is not False:
        raise gcmd.error("Box path is occupied")
    if box.changed is None or now - box.changed < 2:
        raise gcmd.error("Box inputs must remain stable for two seconds")
    return state


def load_config_prefix(config):
    return Plus4Box(config)
