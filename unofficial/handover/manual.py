"""Bounded Fluidd controls for the commissioned print service (Python 3.7)."""

import re
from pathlib import Path
from typing import NamedTuple

HEATERS = {"M104": "extruder", "M140": "heater_bed", "M141": "heater_generic chamber"}
FANS = {"cooling_fan": 0, "auxiliary_cooling_fan": 2, "chamber_circulation_fan": 3}
NUMBER = r"([0-9]{1,4}(?:\.[0-9]{1,6})?)"
COORD = r"(-?[0-9]{1,4}(?:\.[0-9]{1,6})?)"
HELP = {
    "M106": "Set part, auxiliary or chamber circulation fan",
    "M107": "Stop part, auxiliary or chamber circulation fan",
    "SET_FAN_SPEED": "Set part, auxiliary or chamber circulation fan",
    "SET_HEATER_TEMPERATURE": "Set a commissioned heater target",
    "M104": "Set hotend target",
    "M140": "Set bed target",
    "M141": "Set chamber target with clearance checks",
    "TURN_OFF_HEATERS": "Turn off idle heaters",
    "SET_PIN": "Switch the case light",
    "M220": "Set active print speed to 50–100 percent",
    "M221": "Set active print flow to 90–100 percent",
    "G28": "Home cold idle axes",
    "M84": "Release cold idle external-spool motors",
    "EXCLUDE_OBJECT": "Skip a named part in an active external-spool print",
}


class Operation(NamedTuple):
    kind: str
    name: str
    value: float = 0
    rate: float = 0


def decode(script):
    """Parse the complete gesture. No caller text is run as a G-code script."""
    if not isinstance(script, str) or len(script) > 256 or not script.isascii():
        raise ValueError("Expected a short dashboard gesture")
    text = script.strip(" \r\n").replace("\r\n", "\n")
    match = re.fullmatch(r"EXCLUDE_OBJECT NAME=([A-Z0-9_.+-]{1,128})", text)
    if match:
        return Operation("exclude", match[1])
    if text == "M84":
        return Operation("release", "M84")
    if text == "TURN_OFF_HEATERS":
        return Operation("off", "all")
    if text in ("G28", "G28 X", "G28 Y", "G28 Z", "G28 X Y", "G28 X Y Z"):
        return Operation("home", text)
    match = re.fullmatch("SET_PIN PIN=caselight VALUE=([01])", text)
    if match:
        return Operation("light", "caselight", int(match[1]))
    match = re.fullmatch(r"(M220|M221) S([0-9]{1,3})", text)
    if match and (50 if match[1] == "M220" else 90) <= int(match[2]) <= 100:
        return Operation("factor", match[1], int(match[2]))
    match = re.fullmatch(r"M10(6|7)(?: P([023]))?(?: S([0-9]{1,3}))?", text)
    if match and not (match[1] == "7" and match[3]):
        speed = int(match[3] or (255 if match[1] == "6" else 0))
        if speed <= 255:
            return Operation("fan", match[2] or "0", speed)
    match = re.fullmatch(r"SET_FAN_SPEED FAN=([a-z_]+) SPEED=" + NUMBER, text)
    if match and match[1] in FANS and float(match[2]) <= 1:
        return Operation("fan", str(FANS[match[1]]), round(float(match[2]) * 255))
    match = re.fullmatch(
        r"SET_HEATER_TEMPERATURE HEATER=(extruder|heater_bed|chamber) TARGET=" + NUMBER, text
    )
    if match:
        name = {"extruder": "M104", "heater_bed": "M140", "chamber": "M141"}[match[1]]
        text = name + " S" + match[2]
    match = re.fullmatch(r"(M104|M140|M141) S" + NUMBER, text)
    if match:
        value = float(match[2])
        if (match[1] == "M141" and value <= 65) or (
            match[1] != "M141" and value < {"M104": 370, "M140": 125}[match[1]]
        ):
            return Operation("heat", match[1], value)
    # Studio wraps its single extruder jog in XYZ mode changes. Use our
    # relative E path regardless of which extrusion mode the last job left.
    jog = re.fullmatch(r"G91\nG1 E(-?[0-9]{1,3}) F300\nG90", text)
    if jog:
        text = "M83\nG1 E" + jog[1] + " F300"
    for mode, axes, tail, kind in (
        ("G91", "XYZ", "\nG90", "relative"),
        ("G90", "XYZ", "", "absolute"),
        ("M83", "E", "", "extrude"),
    ):
        match = re.fullmatch(mode + "\nG1 ([" + axes + "])" + COORD + " F" + NUMBER + tail, text)
        if match:
            axis, amount, rate = match[1], float(match[2]), float(match[3])
            if rate <= 0:
                break
            if kind == "relative" and not 0 < abs(amount) <= 100:
                break
            if axis == "E" and not (0 < abs(amount) <= 100 and rate <= 600):
                break
            return Operation(kind, axis, amount, min(rate, 600 if axis in "ZE" else 6000))
    raise ValueError("Unsupported manual command or value")


def number(value):
    # Avoid exponential notation in Klipper's traditional G-code parser.
    return f"{value:.6f}".rstrip("0").rstrip(".")


PANEL_FANS = ("fan", "fan_generic auxiliary_cooling_fan", "fan_generic chamber_circulation_fan")
DISTANCES = (1, 10, 50, 100)
AXES = {
    14: ("Y", 1),
    15: ("Y", -1),
    16: ("X", -1),
    17: ("X", 1),
    18: ("Z", -1),
    19: ("Z", 1),
    20: ("E", -1),
    21: ("E", 1),
}


def panel_operation(widget, value):
    """Page 35 sends a widget and unsigned value, never a command string."""
    if type(widget) is not int or type(value) is not int:
        raise ValueError("Invalid control packet")
    if widget in (0, 1, 2) and (
        value == 0 or (1, 1, 45)[widget] <= value <= (369, 120, 65)[widget]
    ):
        return Operation("heat", ("M104", "M140", "M141")[widget], value)
    if widget in (22, 23, 24) and 0 <= value <= 100:
        return Operation("fan", ("0", "2", "3")[widget - 22], value * 255 // 100)
    if widget == 11 and value == 0:
        return Operation("release", "M84")
    if widget == 10 and value == 0:
        return Operation("home", "G28")
    if widget in AXES and value in DISTANCES:
        axis, direction = AXES[widget]
        if axis == "E":
            return Operation("extrude", axis, direction * value, 300)
        return Operation("relative", axis, direction * value, 600 if axis == "Z" else 6000)
    raise ValueError("Unavailable panel control or value")


class Manual:
    def __init__(self, printer):
        self.printer = printer
        self.lookup = printer.lookup_object
        self.gcode = self.lookup("gcode")
        self.last = -1

    def panel(self, req):
        mutex = self.gcode.get_mutex()
        if mutex.test():
            raise req.error("Printer busy")
        mutex.lock()
        try:
            gesture = req.get_dict("gesture")
            if set(gesture) != {"widget", "value", "target"}:
                raise ValueError("Unexpected control parameters")
            op = panel_operation(gesture["widget"], gesture["value"])
            device = self.lookup("plus4_handover")
            now = self.printer.get_reactor().monotonic()
            panel = self.lookup("plus4_panel", None)
            target = gesture["target"]
            if (
                device.panel != "2.1.3"
                or device.state != "connected"
                or panel is None
                # The base endpoint may have accepted Off since this sample.
                or req.get_float("sample") <= panel.last
                or panel.get_status(now)
                != {"profile": "2.1.3", "instance": req.get_str("panel"), "job": 0}
                or device.thermal_wait is not None
                or req.get_str("state") not in ("standby", "complete", "cancelled")
                or self.lookup("toolhead").get_status(now)["print_time"]
                != req.get_float("print_time")
                or type(target) not in (int, float)
            ):
                raise ValueError("Changed panel or printer state")
            if op.kind == "heat":
                heater = self.lookup(HEATERS[op.name], None)
                if not heater or (op.value != 0 and heater.get_status(now)["target"] != target):
                    raise ValueError("Unavailable heater or changed target")
            elif op.kind == "fan":
                fan = self.lookup(PANEL_FANS[gesture["widget"] - 22], None)
                if not fan or not 0 <= target <= 1 or fan.get_status(now)["speed"] != target:
                    raise ValueError("Unavailable fan or changed speed")
            elif target != 0:
                raise ValueError("Unexpected target")
            self.apply(req, op)
        except (KeyError, TypeError, ValueError, self.printer.command_error) as exc:
            raise req.error(str(exc)) from exc
        finally:
            mutex.unlock(None, None, None)
        req.send({"accepted": True})

    def handle(self, req):
        try:
            op = decode(req.get_str("command"))
        except ValueError as exc:
            raise req.error(str(exc)) from exc
        mutex = self.gcode.get_mutex()
        # A live SD worker can spend most of its time in a single
        # dispatch waiting for buffer space. Let tuning take the next
        # command slot. Never queue motion, or wait behind a heat soak.
        if mutex.test() and (
            op.kind not in ("factor", "fan", "light", "heat", "exclude")
            or req.get_str("state") != "printing"
            or not self.lookup("virtual_sdcard").is_cmd_from_sd()
            or self.lookup("plus4_handover").thermal_wait is not None
        ):
            raise req.error("Printer busy")
        mutex.lock()
        try:
            self.apply(req, op)
        except (KeyError, TypeError, ValueError, self.printer.command_error) as exc:
            raise req.error(str(exc)) from exc
        finally:
            mutex.unlock(None, None, None)
        req.send({"accepted": True})

    def apply(self, req, op):
        now = self.printer.get_reactor().monotonic()
        stamp = req.get_float("sample")
        device = self.lookup("plus4_handover")

        def status(name):
            return self.lookup(name).get_status(now)

        stats = status("print_stats")
        if (
            self.printer.get_state_message()[1] != "ready"
            or req.get_str("instance") != device.instance
            or not self.last < stamp <= now
            or now - stamp >= 2
            or req.get_client_connection().is_closed()
            or stats["state"] != req.get_str("state")
            or stats["filename"] != req.get_str("filename")
        ):
            raise ValueError("Stale dashboard gesture")
        self.last = stamp
        sd = self.lookup("virtual_sdcard")
        pause = self.lookup("pause_resume")
        running = stats["state"] == "printing"
        idle = (
            stats["state"] in ("standby", "complete", "cancelled")
            and not sd.is_active()
            and sd.current_file is None
        )
        run = self.gcode.run_script_from_command
        if op.kind == "light":
            run(f"SET_PIN PIN=caselight VALUE={op.value}")
            return
        if idle and (op.kind == "off" or (op.kind == "heat" and op.value == 0)):
            run("TURN_OFF_HEATERS" if op.kind == "off" else op.name + " S0")
            return
        guard = self.lookup("plus4_box_guard", None)
        if (
            pause.is_paused
            or pause.pause_command_sent
            or status("gcode_macro M600")["pending"] is not False
            or device.preparation["phase"] not in ("idle", "complete", "started")
            or (device.loader and device.loader.phase not in ("idle", "awaiting_confirmation"))
            or (
                device.colours
                and device.colours.phase not in (("printing",) if running else ("idle", "ended"))
            )
            or (guard and guard.get_status(now)["latched"] is not False)
        ):
            raise ValueError("Resolve the pending operation first")
        if running:
            job = status("plus4_job")
            if (
                not sd.is_active()
                or sd.must_pause_work
                or sd.current_file is None
                or Path(sd.current_file.name).name != stats["filename"]
                or job["checked"] is not True
                or job["ok"] is not True
            ):
                raise ValueError("Expected a verified active print")
        elif not idle:
            raise ValueError("Printer is not available for manual control")
        if op.kind == "exclude" and running:
            # Klipper installs a move transform on first exclusion. Keep it
            # separate from service travel and the tuning tower transform.
            if (
                device.slot
                or device.colours
                or device.loader
                or guard
                or device.thermal_wait is not None
                or self.lookup("tuning_tower").is_active()
            ):
                raise ValueError("Object exclusion requires an external-spool print")
            view = status("exclude_object")
            names = [item["name"] for item in view["objects"]]
            available = set(names).difference(view["excluded_objects"])
            if len(set(names)) != len(names) or op.name not in available or len(available) < 2:
                raise ValueError("Choose a unique part and leave another printing")
            run("EXCLUDE_OBJECT NAME=" + op.name)
        elif op.kind == "fan":
            run(f"M106 P{op.name} S{op.value}")
        elif op.kind == "factor" and running:
            run(f"{op.name} S{op.value}")
        elif op.kind == "heat":
            heater = HEATERS[op.name]
            settings = status("configfile")["settings"].get(heater, {})
            if (
                settings.get("control") != "pid"
                or not 0 < op.value < settings["max_temp"]
                or (
                    running
                    and (
                        device.slot
                        or (op.name == "M104" and op.value < settings["min_extrude_temp"])
                    )
                )
            ):
                raise ValueError("Check commissioned PID limits and print mode")
            if op.name == "M141":
                tool = status("toolhead")
                if tool["homed_axes"] != "xyz" or not tool["position"][2] < 270:
                    raise ValueError("Check chamber clearance")
            run(f"{op.name} S{number(op.value)}")
        elif idle and op.kind in ("home", "release", "absolute", "relative", "extrude"):
            if op.kind == "release" and (
                device.slot
                or device.colours
                or device.loader
                or guard
                or device.thermal_wait is not None
            ):
                raise ValueError("Release requires an idle external-spool profile")
            self.move(op, device, status, req.get_float("print_time"), now)
        else:
            raise ValueError("Manual action unavailable in this state")

    def move(self, op, device, status, stamp, now):
        tool = status("toolhead")
        end, clock, empty = self.lookup("toolhead").check_busy(now)
        if (
            stamp != tool["print_time"]
            or empty is not True
            or not end <= clock
            or status("idle_timeout")["state"] not in ("Idle", "Ready")
        ):
            raise ValueError("Wait for motion to finish")
        run = self.gcode.run_script_from_command
        if op.kind in ("home", "release"):
            if any(
                status(name)["target"] != 0 or not 0 < status(name)["temperature"] < 45
                for name in status("heaters")["available_heaters"]
            ):
                raise ValueError("Expected cold heaters")
            run(op.name)
            return
        delta = op.value
        if op.kind == "extrude":
            heater = status("extruder")
            cfg = status("configfile")["settings"]["extruder"]
            if (
                device.slot
                or device.colours
                or heater["can_extrude"] is not True
                or not cfg["min_extrude_temp"] <= heater["target"] < cfg["max_temp"]
                or not cfg["min_extrude_temp"] <= heater["temperature"] < cfg["max_temp"]
            ):
                raise ValueError("Expected a hot external-spool extruder")
            mode = "M83"
        else:
            if tool["homed_axes"] != "xyz":
                raise ValueError("Home the printer first")
            axis = "XYZ".index(op.name)
            if op.kind == "absolute":
                delta -= status("gcode_move")["gcode_position"][axis]
            target = tool["position"][axis] + delta
            if not max(0, tool["axis_minimum"][axis]) <= target <= tool["axis_maximum"][axis]:
                raise ValueError("Move outside the print envelope")
            if axis == 2 and target >= 270:
                chamber = self.lookup("heater_generic chamber", None)
                if chamber and chamber.get_status(now)["target"] != 0:
                    raise ValueError("Check chamber clearance")
            mode = "G90" if op.kind == "absolute" else "G91"
        # Bound nominal travel time as well as distance. A tiny positive
        # feed rate could otherwise occupy the planner for hours.
        if not abs(delta) * 60 <= op.rate * 30:
            raise ValueError("Manual move exceeds 30 seconds at requested speed")
        run("SAVE_GCODE_STATE NAME=plus4_manual")
        try:
            run(
                "M220 S100\nM221 S100\n"
                + mode
                + "\nG1 "
                + op.name
                + number(op.value)
                + " F"
                + number(op.rate)
            )
        finally:
            run("RESTORE_GCODE_STATE NAME=plus4_manual")
