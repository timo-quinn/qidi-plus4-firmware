"""Small, optional Klippy endpoint for an independently paired 2.1.3 panel."""

import uuid

FANS = {"fan0.percent": 0, "fan2.percent": 2, "fan3.percent": 3}
HEATER_OFF = {
    "extruder.target": ("extruder", "M104 S0"),
    "bed.target": ("heater_bed", "M140 S0"),
    "chamber.target": ("heater_generic chamber", "M141 S0"),
}
FACTORS = {"speed.percent": ("M220", 50), "flow.percent": ("M221", 90)}


def valid_factor(action, value):
    return action in FACTORS and type(value) is int and FACTORS[action][1] <= value <= 100


class Panel:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.gcode = self.printer.lookup_object("gcode")
        self.last = -10.0
        # Bind a status sample to this instance even on a multi-printer host.
        self.instance = uuid.uuid4().hex
        self.printer.lookup_object("webhooks").register_endpoint("plus4/panel", self.handle)

    def get_status(self, eventtime):
        stats = self.printer.lookup_object("print_stats", None)
        stamp = stats.print_start_time if stats else None
        return {
            "profile": "2.1.3",
            "instance": self.instance,
            "job": int(stamp * 1_000_000) if stamp is not None else 0,
        }

    def handle(self, request):
        fields = request.get_dict("event")
        if (
            fields.keys() != {"action", "value", "job", "sample", "instance"}
            or fields["instance"] != self.instance
        ):
            raise request.error("Unexpected panel parameters")
        with self.gcode.get_mutex():
            now = self.printer.get_reactor().monotonic()
            if (
                self.printer.get_state_message()[1] != "ready"
                or (fields["action"] not in ("pause", "cancel") and now - self.last < 1.5)
                or type(fields["sample"]) not in (int, float)
                or not now - 2 < fields["sample"] <= now
                or fields["sample"] <= self.last
                or type(fields["job"]) is not int
                or fields["job"] != self.get_status(now)["job"]
            ):
                raise request.error("Stale or duplicate panel event")
            self.last = now
            self.apply(now, fields, request.error)
        request.send({"accepted": True})

    def apply(self, now, fields, error):
        lookup = self.printer.lookup_object
        action, value = fields["action"], fields["value"]
        if type(action) is not str or type(value) is not int:
            raise error("Invalid panel action")
        sd, pause = lookup("virtual_sdcard"), lookup("pause_resume")
        state = lookup("print_stats").get_status(now)["state"]
        if action == "light" and value in (0, 1):
            light = lookup("output_pin caselight").get_status(now)["value"]
            if light != 1 - value:
                raise error("Case light changed")
            self.gcode.run_script_from_command(f"SET_PIN PIN=caselight VALUE={value}")
            return
        if action == "cancel" and value == 1 and fields["job"] > 0:
            paused = state == "paused"
            if (
                state not in ("printing", "paused")
                or pause.is_paused is not paused
                or pause.pause_command_sent is not paused
                or sd.is_active() is not (state == "printing")
                or (paused and pause.sd_paused is not True)
                or (not paused and sd.must_pause_work)
            ):
                raise error("No matching active or paused SD job")
            self.gcode.run_script_from_command("CANCEL_PRINT")
            return
        if pause.is_paused or pause.pause_command_sent or sd.must_pause_work and sd.is_active():
            raise error("Pause pending or active")
        if (
            action == "pause"
            and value == 1
            and fields["job"] > 0
            and state == "printing"
            and sd.is_active()
        ):
            pause.cmd_PAUSE(self.gcode.create_gcode_command("PAUSE", "PAUSE", {}))
            return
        if (
            valid_factor(action, value)
            and fields["job"] > 0
            and state == "printing"
            and sd.is_active()
        ):
            job = lookup("plus4_job").get_status(now)
            guard = lookup("plus4_box_guard", None)
            if (
                job.get("checked") is not True
                or job.get("ok") is not True
                or lookup("gcode_macro M600").get_status(now).get("pending") is not False
                or (guard is not None and guard.get_status(now).get("latched") is not False)
            ):
                raise error("Unverified or interrupted job")
            self.gcode.run_script_from_command(f"{FACTORS[action][0]} S{value}")
            return
        if (
            ((action in FANS and 0 <= value <= 100) or (action in HEATER_OFF and value == 0))
            and fields["job"] == 0
            and sd.is_active() is False
            and state in ("standby", "complete", "cancelled")
            and lookup("idle_timeout").get_status(now)["state"] in ("Ready", "Idle")
        ):
            if action in HEATER_OFF:
                name, command = HEATER_OFF[action]
                heater = lookup(name, None)
                target = heater.get_status(now).get("target") if heater is not None else None
                if type(target) not in (int, float) or not 0 < target <= 999:
                    raise error("No active target on this heater")
                self.gcode.run_script_from_command(command)
                return
            heaters = [lookup("extruder"), lookup("heater_bed")]
            chamber = lookup("heater_generic chamber", None)
            if chamber is not None:
                heaters.append(chamber)
            else:
                probe = lookup("temperature_sensor chamber_probe", None)
                reading = probe.get_status(now).get("temperature") if probe is not None else None
                if type(reading) not in (int, float) or not 0 <= reading <= 999:
                    raise error("Fan test requires chamber telemetry")
            targets = [h.get_status(now).get("target") for h in heaters]
            if any(type(target) not in (int, float) or target != 0 for target in targets):
                raise error("Fan test requires heaters off")
            self.gcode.run_script_from_command(f"M106 P{FANS[action]} S{round(value * 255 / 100)}")
            return
        raise error("Panel action unavailable")


def load_config(config):
    return Panel(config)
