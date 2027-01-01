"""Fresh readings and isolated cold fan checks on the retained V1 Box."""

import math

if __package__:
    from . import printing
else:
    import printing

FANS = {"A": "PA4", "B": "PA5", "BOARD": "PA6"}


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


class Environment:
    def __init__(self, printer, device, air_test):
        self.printer = printer
        self.device = device
        lookup = printer.lookup_object
        self.mcu = lookup("mcu mcu_box1")
        self.monitor = lookup("plus4_box box1")
        self.aht = lookup("aht10 box1")
        self.read_air = self.aht.get_status
        self.samples = {}
        self.started = printer.get_reactor().monotonic()
        self.last = None
        self.until = 0.0
        self.last_fan = None
        self.outputs = {}
        for key in ("air", "a", "b"):
            suffix = "box1" if key == "air" else "heater_temp_" + key + "_box1"
            self.track(key, lookup("temperature_sensor " + suffix))
        self.aht.get_status = self.climate
        if air_test:
            pins = lookup("pins")
            for name, pin in FANS.items():
                out = pins.setup_pin("digital_out", "mcu_box1:" + pin)
                out.setup_start_value(0, 0)
                out.setup_max_duration(2.0)
                self.outputs[name] = out
            lookup("webhooks").register_endpoint("plus4/box_air", self.pulse)

    def track(self, key, obj):
        # Preserve Klipper's original callback, including min/max tracking.
        # A status poll is never evidence that a new measurement arrived.
        original = obj.temperature_callback
        raw = obj.get_status

        def update(stamp, value):
            original(stamp, value)
            self.samples[key] = (stamp, value)

        def status(now):
            result = raw(now)
            if self.condition(key, now) != "ok":
                return dict(result, temperature=None)
            return result

        obj.sensor.setup_callback(update)
        obj.get_status = status

    def condition(self, key, now):
        if self.printer.get_state_message()[1] != "ready":
            return "offline"
        # The two ADC probes normally report every 300 ms. The AHT driver
        # polls much less frequently and stops after an unsuccessful read.
        limit = self.aht.report_time + 2 if key == "air" else 1.5
        if key not in self.samples:
            return "pending" if now - self.started < limit else "stale"
        stamp, value = self.samples[key]
        if not number(stamp) or not 0 <= self.mcu.estimated_print_time(now) - stamp < limit:
            return "stale"
        if not number(value):
            return "invalid"
        if key == "air":
            raw = self.read_air(now)
            temp, humidity = raw.get("temperature"), raw.get("humidity")
            if (
                not self.aht.is_calibrated
                or not number(temp)
                or not number(humidity)
                or not 0 <= humidity <= 100
                or (temp, humidity) == (0, 0)
                or abs(temp - value) > 0.01
            ):
                return "invalid"
        return "ok"

    def climate(self, now):
        if self.condition("air", now) != "ok":
            return {"temperature": None, "humidity": None}
        return self.read_air(now)

    def status(self, now):
        return {
            "sensors": {key: self.condition(key, now) for key in ("air", "a", "b")},
            "air_test": bool(self.outputs),
            "last_fan": self.last_fan,
            "cooldown": now < self.until,
        }

    def pulse(self, req):
        fan = req.get_str("fan")
        stamp = req.get_float("sample")
        reactor = self.printer.get_reactor()
        mutex = self.printer.lookup_object("gcode").get_mutex()
        now = reactor.monotonic()
        if (
            fan not in self.outputs
            or req.get_str("instance") != self.device.instance
            or not 0 <= now - stamp < 2
            or (self.last is not None and stamp <= self.last)
            or now < self.until
            or mutex.test()
        ):
            raise req.error("Expired fan test or service busy")
        mutex.lock()
        try:
            box = self.monitor.get_status(now)
            if (
                self.device.slot is not None
                or not printing.idle(self.printer)
                or box.get("online") is not True
                or box.get("path_occupied") is not False
                or len(box.get("present", ())) != 4
                or any(bit is not False for bit in box["present"])
                or not number(self.monitor.changed)
                or now - self.monitor.changed < 2
                or not all(self.condition(k, now) == "ok" for k in ("air", "a", "b"))
            ):
                raise req.error("Check idle printer, empty Box and fresh sensors")
            air, a, b = (self.samples[k][1] for k in ("air", "a", "b"))
            if not all(0 < t < 35 for t in (air, a, b)) or abs(a - b) > 8:
                raise req.error("Check cold Box and both probes")
            self.last, self.last_fan = stamp, fan
            self.until = now + 4.25
            start = self.mcu.estimated_print_time(now) + 0.25
            output = self.outputs[fan]
            output.set_digital(start, 1)
            output.set_digital(start + 1.0, 0)
            # Keep the G-code lock through the queued stop. The MCU duration
            # limit also applies if communication fails after the first edge.
            reactor.pause(now + 1.25)
            req.send({"queued": fan})
        finally:
            mutex.unlock(None, None, None)
