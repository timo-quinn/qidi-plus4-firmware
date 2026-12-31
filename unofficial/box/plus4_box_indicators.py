"""Automatic lane guidance for the independent Box guard. No G-code commands."""

from __future__ import annotations

from .plus4_box import DEVICE, INDICATOR_PINS

OFF = ("off", None, None)


class BoxIndicators:
    def __init__(self, config, queue_factory):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.timer = None
        self.display = OFF
        self.outputs = ({}, {})  # White, red. No SET_PIN aliases.
        boxes = {section.get_name() for section in config.get_prefix_sections("plus4_box ")}
        expected = [f"box{i + 1}" for i in range(len(boxes))]
        if (
            not config.has_section("plus4_box_guard")
            or not 1 <= len(boxes) <= 4
            or boxes != {"plus4_box " + name for name in expected}
        ):
            raise config.error("Indicators require a guard and consecutive Boxes starting at box1")
        pins = self.printer.lookup_object("pins")
        for index, name in enumerate(expected):
            mcu = "mcu_" + name
            device = DEVICE.fullmatch(config.getsection("mcu " + mcu).get("serial"))
            if not device or device[1] != "stm32f401xc":
                raise config.error("Indicators require independent Box firmware")
            for lane, pair in enumerate(INDICATOR_PINS):
                slot = f"slot{4 * index + lane}"
                for outputs, pin in zip(self.outputs, pair):
                    output = pins.setup_pin("digital_out", f"{mcu}:{pin}")
                    output.setup_max_duration(0.0)
                    output.setup_start_value(0, 0)
                    outputs[slot] = queue_factory(config, output.get_mcu(), output.set_digital)
        self.printer.register_event_handler("klippy:connect", self.connect)
        self.printer.register_event_handler("klippy:ready", self.ready)
        self.printer.register_event_handler("gcode:request_restart", self.restart)
        self.printer.register_event_handler("klippy:shutdown", self.stop)
        self.printer.register_event_handler("klippy:disconnect", self.stop)

    def connect(self):
        self.guard = self.printer.lookup_object("plus4_box_guard")
        self.tools = self.printer.lookup_object("plus4_tools", None)
        self.job = self.printer.lookup_object("plus4_job", None)

    def ready(self):
        self.timer = self.reactor.register_timer(self.poll, self.reactor.NOW)

    def stop(self):
        if self.timer is not None:
            self.reactor.unregister_timer(self.timer)
            self.timer = None
        # The MCU enforces shutdown values. Never queue writes after shutdown.
        self.display = OFF

    def restart(self, print_time):
        # Klipper sends this event before its final dwell and disconnect.
        if self.timer is not None and not self.printer.is_shutdown():
            self._show(OFF)
        self.stop()

    def _desired(self, now):
        g = self.guard
        if g.last is None or not 0 <= now - g.last <= 1:
            return OFF
        target = None
        if self.tools and self.tools.pending:
            target = self.tools.mapping.get(self.tools.pending)
            if target not in self.outputs[1] or not self.tools._same_pause(now):
                return OFF
        # The input may have changed since the guard's last tick. Read only.
        try:
            if g.reason:
                if g.reason not in ("changed", "path", "filament", "pause_failed", "motion_stall"):
                    return OFF
                g._observe(now, require_filament=False)
                if g.lost_slot not in self.outputs[1]:
                    return OFF
                if target:
                    return "verify", None, target
                return "runout", None, g.lost_slot
            tokens, sample = g._read(now)
            if g.slot not in self.outputs[0] or tokens.get(g.slot) != g.token:
                return OFF
        except ValueError:
            return OFF
        if target == g.slot:
            return "ready", target, None
        if target:
            return "change", g.slot, target
        if self.tools and self.job and g._mode(now) == "printing":
            report = self.job.get_status(now)
            if report.get("checked") is True and report.get("ok") is True:
                for tool in report.get("refill_tools", ()):
                    slot = self.tools.mapping.get(tool)
                    if (
                        tool in report.get("remaining_tools", ())
                        and slot in self.outputs[1]
                        and slot not in sample[0]
                    ):
                        return "refill", g.slot, slot
        return "armed", g.slot, None

    def _show(self, display):
        changes = [
            (outputs, old, new)
            for outputs, old, new in zip(self.outputs, self.display[1:], display[1:])
            if old != new
        ]
        # Release previous colors before scheduling a new one for the same lane.
        for outputs, old, _ in changes:
            if old is not None:
                outputs[old].send_async_request(0)
        for outputs, _, new in changes:
            if new is not None:
                outputs[new].send_async_request(1)
        self.display = display

    def poll(self, eventtime):
        if self.timer is None or self.printer.is_shutdown():
            return self.reactor.NEVER
        self._show(self._desired(self.reactor.monotonic()))
        return eventtime + 0.2

    def get_status(self, eventtime):
        state, white, red = self.display
        return {"state": state, "white_slot": white, "red_slot": red}


def load_config(config):
    from .output_pin import GCodeRequestQueue

    return BoxIndicators(config, GCodeRequestQueue)
