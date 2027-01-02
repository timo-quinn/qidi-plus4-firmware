"""Commissioning manifest and private Klipper handover protocol (host Python 3.7)."""

import hashlib
import json
import math
import re
import socket
import struct
import uuid
from decimal import Decimal
from pathlib import Path

BASE_VERSION = "0.1.0-alpha.18"
SOCKET = "/run/plus4-diagnostics/klippy.sock"
MANIFEST = "commission.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(value, message):
    if not value:
        raise ValueError(message)


def box_evidence(box, print_time, loaded):
    return {
        "print_time": print_time,
        "loaded": loaded,
        "present": list(box["present"]),
        "lane_changes": list(box["lane_changes"]),
        "path_changes": box.get("path_changes"),
        "motion_edges": box.get("motion_edges"),
    }


def trace_source(machine, box, slot):
    return digest(json.dumps([machine, box, slot], separators=(",", ":")).encode())


def mm(value):
    """Keep decimal step sums and measured limits in the same units until dispatch."""
    return Decimal(str(value))


def check_feed(feed, machine, box, slot):
    require(
        isinstance(feed, dict)
        and set(feed)
        == {
            "machine",
            "box",
            "slot",
            "rotation_distance",
            "invert_dir",
            "path_max_mm",
            "total_max_mm",
            "gap_mm",
            "step_mm",
            "trace_sha256",
        }
        and slot in ("slot0", "slot1", "slot2", "slot3")
        and (feed["machine"], feed["box"], feed["slot"]) == (machine, box, slot)
        and type(feed["invert_dir"]) is bool
        and isinstance(feed["trace_sha256"], str)
        and re.fullmatch("[a-f0-9]{64}", feed["trace_sha256"]),
        "expected a trace and calibration for this machine, Box and lane",
    )
    require(
        all(
            type(feed[k]) in (int, float)
            for k in ("rotation_distance", "step_mm", "path_max_mm", "total_max_mm", "gap_mm")
        )
        and 10 <= feed["rotation_distance"] <= 20
        and 0.25 <= feed["step_mm"] <= 2
        and feed["step_mm"] <= feed["gap_mm"] <= 30
        and feed["step_mm"] <= feed["path_max_mm"] <= 250
        and feed["total_max_mm"] <= 1600
        and mm(feed["path_max_mm"]) + mm(feed["step_mm"]) <= mm(feed["total_max_mm"]),
        "invalid feed calibration or travel limits",
    )


def lane_order(profile, tool):
    """The primary and its exclusive spares, in the operator's order."""
    spare = profile.get("automatic", {}).get("spares", {}).get(tool, [])
    return [profile["tools"][tool], *(spare if isinstance(spare, list) else [spare])]


def colour_lanes(profile):
    tools = profile["tools"]
    spares = {}
    if "automatic" in profile:
        auto = profile["automatic"]
        require(isinstance(auto, dict), "invalid automatic profile")
        if "spares" in auto:
            spares = auto["spares"]
            require(
                isinstance(spares, dict)
                and spares
                and set(spares) <= set(tools)
                and all(
                    not isinstance(value, list) or 1 <= len(value) <= 2 for value in spares.values()
                ),
                "expected spare lanes for mapped tools",
            )
    lanes = [slot for tool in tools for slot in lane_order(profile, tool)]
    require(
        all(lane in ("slot0", "slot1", "slot2", "slot3") for lane in lanes)
        and len(set(lanes)) == len(lanes),
        "expected distinct primary and spare Box lanes",
    )
    return lanes


def check_transit(plan, service):
    require(
        isinstance(plan, dict)
        and set(plan) == {"area", "travel_z"}
        and isinstance(plan["area"], list)
        and len(plan["area"]) == 4
        and isinstance(service.get("entry"), list)
        and len(service["entry"]) == 2
        and all(
            type(v) in (int, float)
            for v in (
                *plan["area"],
                *service["entry"],
                service.get("z"),
                plan["travel_z"],
            )
        ),
        "expected measured travel area and height",
    )
    left, front, right, back = plan["area"]
    x, y = service["entry"]
    require(
        -1.5 <= left < right <= 305
        and -2 <= front < back <= 305
        and left <= x <= right
        and front <= y <= back
        and 0 <= service["z"] <= plan["travel_z"] - 1
        and plan["travel_z"] <= 285,
        "invalid service travel bounds",
    )


def check_runout(auto, service):
    plan = auto["runout"]
    require(
        auto.get("spares")
        and "motion_distance" in auto
        and isinstance(plan, dict)
        and set(plan) == {"area", "travel_z", "path_max_mm", "tail_min_mm", "tail_max_mm"}
        and all(
            type(plan[k]) in (int, float) for k in ("path_max_mm", "tail_min_mm", "tail_max_mm")
        ),
        "expected measured runout route, spare and print motion limit",
    )
    check_transit({"area": plan["area"], "travel_z": plan["travel_z"]}, service)
    require(
        0.25 <= plan["path_max_mm"] <= 250
        and 0.25 <= plan["tail_min_mm"] < plan["tail_max_mm"] <= 1600,
        "invalid runout travel bounds",
    )


def check_insert(profile):
    limits = profile["automatic"]["insert_mm"]
    require(isinstance(limits, dict) and limits, "Expected measured insert limits")
    for slot, distance in limits.items():
        lane = profile["lanes"].get(slot)
        require(
            lane
            and type(distance) in (int, float)
            and 0.25 <= lane["step_mm"] <= 1
            and lane["step_mm"] <= distance <= 250
            and mm(distance)
            + 2 * mm(lane["path_max_mm"])
            + 3 * (mm(lane["gap_mm"]) + mm(profile["park_mm"]))
            <= mm(lane["total_max_mm"]),
            "Invalid lane insert limit or insufficient travel for three passes",
        )


def check_eject(profile):
    auto = profile["automatic"]
    limits = auto["eject_mm"]
    require(
        "standalone" in auto and isinstance(limits, dict) and limits,
        "Expected measured standalone eject limits",
    )
    for slot, distance in limits.items():
        lane = profile["lanes"].get(slot)
        require(
            lane
            and type(distance) in (int, float)
            and 0.25 <= lane["step_mm"] <= 1
            and lane["step_mm"] <= distance <= min(250, lane["total_max_mm"]),
            "Invalid lane eject limit",
        )


def check_colours(profile, machine, box, slot):
    require(
        isinstance(profile, dict)
        and set(profile) - {"automatic"} == {"tools", "lanes", "service", "hotend", "park_mm"}
        and isinstance(profile["tools"], dict)
        and isinstance(profile["lanes"], dict)
        and isinstance(profile["service"], dict)
        and type(profile["hotend"]) is int
        and 170 <= profile["hotend"] <= 300
        and type(profile["park_mm"]) in (int, float)
        and 0.25 <= profile["park_mm"] <= 30,
        "invalid colour profile",
    )
    if "automatic" in profile:
        auto = profile["automatic"]
        require(
            isinstance(auto, dict)
            and set(auto)
            - {
                "spares",
                "auto_reload",
                "motion_distance",
                "runout",
                "transit",
                "end_unload",
                "standalone",
                "eject_mm",
                "insert_mm",
                "prepare",
                "purge_by_tool_mm",
                "materials",
            }
            == {"engage_mm", "release_mm"}
            and all(
                type(auto[k]) in (int, float) and 0.25 <= auto[k] <= 50
                for k in ("engage_mm", "release_mm")
            )
            and (
                "motion_distance" not in auto
                or (
                    type(auto["motion_distance"]) in (int, float)
                    and 0 < auto["motion_distance"] <= 30
                )
            )
            and (
                "auto_reload" not in auto
                or (type(auto["auto_reload"]) is bool and auto.get("spares"))
            )
            and type(profile["service"].get("purge_mm")) in (int, float),
            "expected measured engagement and release limits",
        )
        if "runout" in auto:
            check_runout(auto, profile["service"])
        for name in ("transit", "end_unload", "prepare", "standalone"):
            if name in auto:
                check_transit(auto[name], profile["service"])
    tools = profile["tools"]
    lanes = profile["lanes"]
    require(
        2 <= len(tools) <= 4
        and tools.get("T0") == slot
        and set(tools) == {"T" + str(n) for n in range(len(tools))}
        and all(isinstance(s, str) for s in tools.values())
        and set(lanes) == set(colour_lanes(profile)),
        "expected distinct consecutive tools starting with the commissioned T0",
    )
    for lane, limits in lanes.items():
        check_feed(limits, machine, box, lane)
        if "automatic" in profile:
            if "runout" in auto and any(lane in lane_order(profile, t)[:-1] for t in tools):
                plan = auto["runout"]
                require(
                    limits["step_mm"] <= plan["path_max_mm"]
                    and plan["tail_max_mm"] <= limits["total_max_mm"]
                    and mm(plan["tail_max_mm"]) - mm(plan["tail_min_mm"]) >= mm(limits["step_mm"]),
                    "runout bounds incompatible with lane calibration",
                )
            require(
                limits["step_mm"] <= min(1, auto["release_mm"])
                and limits["gap_mm"] <= auto["engage_mm"]
                and mm(limits["path_max_mm"]) + mm(limits["step_mm"]) + mm(auto["engage_mm"])
                <= mm(limits["total_max_mm"])
                and 2 * limits["gap_mm"] <= profile["service"]["purge_mm"] <= 100,
                "insufficient automatic travel or purge evidence budget",
            )
        require(
            2 * mm(limits["step_mm"]) + mm(profile["park_mm"]) <= mm(limits["total_max_mm"]),
            "insufficient travel for two switches and parking",
        )

    if "insert_mm" in profile.get("automatic", {}):
        check_insert(profile)
    if "eject_mm" in profile.get("automatic", {}):
        check_eject(profile)
    if "purge_by_tool_mm" in profile.get("automatic", {}):
        check_purges(profile)
    if "materials" in profile.get("automatic", {}):
        check_materials(profile)


def check_materials(profile):
    table = profile["automatic"]["materials"]
    tools = profile["tools"]
    require(
        isinstance(table, dict) and table and set(table) == set(tools),
        "Expected one material per tool",
    )
    for tool, row in table.items():
        gap = max(profile["lanes"][slot]["gap_mm"] for slot in lane_order(profile, tool))
        require(
            isinstance(row, dict)
            and set(row) == {"filament_id", "hotend", "min_temp", "max_temp", "purge_mm"}
            and isinstance(row["filament_id"], str)
            and re.fullmatch("[A-Z0-9]{5}", row["filament_id"])
            and all(type(row[k]) is int for k in ("min_temp", "max_temp", "hotend"))
            and 175 <= row["min_temp"] <= row["hotend"] <= row["max_temp"] <= 300
            and type(row["purge_mm"]) in (int, float)
            and 2 * gap <= row["purge_mm"] <= 100,
            "Invalid material or purge budget",
        )
    # The old strand remains in the hotend until the new one pushes it out.
    # Require a common window across every possible direction and its tolerance.
    low = max(row["min_temp"] for row in table.values())
    high = min(row["max_temp"] for row in table.values())
    require(
        table["T0"]["hotend"] == profile["hotend"]
        and all(low + 5 <= row["hotend"] <= high - 5 for row in table.values()),
        "Incompatible material targets or T0 temperature",
    )


def check_purges(profile):
    table = profile["automatic"]["purge_by_tool_mm"]
    tools = profile["tools"]
    require(isinstance(table, dict) and table and set(table) <= set(tools), "Invalid purge sources")
    for source, row in table.items():
        require(
            isinstance(row, dict) and row and set(row) <= set(tools) - {source},
            "Invalid purge destinations",
        )
        for target, amount in row.items():
            gap = max(profile["lanes"][slot]["gap_mm"] for slot in lane_order(profile, target))
            require(
                type(amount) in (int, float) and 2 * gap <= amount <= 100,
                "Insufficient or excessive purge for destination lanes",
            )


def colour_mode(profile):
    if profile is None:
        return "commissioned-single-spool-v1"
    return "commissioned-automatic-v1" if "automatic" in profile else "commissioned-colour-v1"


def valid_readers(mapping):
    return (
        isinstance(mapping, str)
        and len(mapping) == 4
        and mapping.count("1") == mapping.count("2") == 2
    )


def recovery_capable(slot, feed, colours):
    if slot is None:
        return feed is None and colours is None
    if colours is None:
        return True
    return (
        feed is None
        and isinstance(colours, dict)
        and isinstance(colours.get("automatic"), dict)
        and "transit" in colours["automatic"]
    )


def accessories(doc):
    require(
        isinstance(doc, dict)
        and not set(doc)
        - {
            "mode",
            "host",
            "machine",
            "box",
            "settings",
            "panel",
            "slot",
            "feed",
            "colours",
            "box_environment",
            "box_air_test",
            "reader_map",
            "automatic_tags",
            "power_loss",
        },
        "unknown commissioning field",
    )
    if doc.get("box") == "none":
        require(
            not set(doc).intersection(
                {"slot", "feed", "colours", "box_environment", "reader_map", "automatic_tags"}
            ),
            "Unexpected accessory without a Box",
        )
    if "power_loss" in doc:
        require(
            doc["power_loss"] is True
            and ("slot" not in doc or ("machine" in doc and "box" in doc))
            and recovery_capable(doc.get("slot"), doc.get("feed"), doc.get("colours")),
            "Recovery requires external filament, a guarded lane or automatic colours with measured travel",
        )
    if "automatic_tags" in doc:
        require(
            doc["automatic_tags"] is True and "reader_map" in doc,
            "Automatic tags need a reader map",
        )
    if "reader_map" in doc:
        require(
            "slot" in doc and valid_readers(doc["reader_map"]), "Expected commissioned reader pairs"
        )
    if "box_air_test" in doc:
        require(
            doc["box_air_test"] is True
            and doc.get("box_environment") is True
            and "slot" not in doc,
            "Cold air tests need a passive monitored Box without a commissioned lane",
        )
    if "box_environment" in doc:
        require(doc["box_environment"] is True, "expected explicit Box sensors")
    if "panel" in doc:
        require(doc["panel"] == "2.1.3", "expected a confirmed 2.1.3 panel")
    if "slot" in doc:
        require(
            doc["slot"] in ("slot0", "slot1", "slot2", "slot3"), "expected one retained Box lane"
        )
    if "feed" in doc:
        check_feed(doc["feed"], doc["machine"], doc["box"], doc.get("slot"))
    if "colours" in doc:
        require("feed" not in doc, "choose a single-lane or colour profile")
        check_colours(doc["colours"], doc["machine"], doc["box"], doc.get("slot"))
    options = {
        key: doc[key]
        for key in (
            "panel",
            "slot",
            "feed",
            "colours",
            "box_environment",
            "box_air_test",
            "reader_map",
            "automatic_tags",
            "power_loss",
        )
        if key in doc
    }
    if "slot" in doc:
        options["source"] = trace_source(doc["machine"], doc["box"], doc["slot"])
    return options


def validate(data, profile, host, machine, box):
    require(
        re.fullmatch("[a-f0-9]{64}", profile) and digest(data) == profile,
        "commissioning digest mismatch",
    )
    doc = json.loads(data)
    accessories(doc)
    require(
        re.fullmatch("[a-f0-9]{32}", machine)
        and machine != "0" * 32
        and doc["machine"] == machine
        and doc["box"] == box
        and doc["host"] == host
        and doc["mode"] == colour_mode(doc.get("colours")),
        "commissioning identity mismatch",
    )
    settings = doc["settings"]
    calibration = settings.get("calibration", {})
    required = {"heater_bed", "extruder"}
    if settings["chamber"]:
        required.add("heater_generic chamber")
    if settings["probe"] == "beacon":
        required.add("beacon model default")
    require(
        settings["stage"] == "commission" and required <= set(calibration), "incomplete calibration"
    )
    return settings


def provision(
    root,
    source,
    host,
    machine,
    box,
    *,
    panel=None,
    slot=None,
    feed=None,
    colours=None,
    box_environment=False,
    box_air_test=False,
    reader_map=None,
    automatic_tags=False,
    power_loss=False,
):
    from .. import printer, remote_agent

    require(box == "none" or remote_agent.BOX.fullmatch(box), "unknown retained Box")
    printer.verify(source)
    settings = json.loads((source / "profile.json").read_bytes())["settings"]
    doc = {
        "mode": "commissioned-single-spool-v1",
        "host": host,
        "machine": machine,
        "box": box,
        "settings": settings,
    }
    require(type(box_environment) is bool, "expected boolean Box sensor option")
    require(type(power_loss) is bool, "Expected boolean power-loss permission")
    if power_loss:
        doc["power_loss"] = True
    if box_environment:
        doc["box_environment"] = True
    require(type(box_air_test) is bool, "Expected boolean Box air test permission")
    if box_air_test:
        doc["box_air_test"] = True
    require(type(automatic_tags) is bool, "Expected a boolean tag permission")
    if automatic_tags:
        doc["automatic_tags"] = True
    if reader_map is not None:
        doc["reader_map"] = reader_map
    if panel is not None:
        doc["panel"] = panel
    if slot is not None:
        doc["slot"] = slot
    if colours is not None:
        doc["mode"] = colour_mode(colours)
        doc["colours"] = colours
    if feed is not None:
        doc["feed"] = feed
    data = (json.dumps(doc, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    validate(data, digest(data), host, machine, box)
    (root / MANIFEST).write_bytes(data)


def check_manifest(c, baseline, profile):
    path = c.BASE / MANIFEST
    c.trusted(path)
    require(path.stat().st_size <= 65536, "oversized commissioning manifest")
    data = path.read_bytes()
    validate(
        data,
        profile,
        baseline["sha256"],
        Path("/etc/machine-id").read_text().strip(),
        baseline["box"],
    )
    return "panel" in json.loads(data)


def query(c, record, seal):
    service = c.properties(c.resident.UNIT)
    pid = int(service["MainPID"])
    require(pid > 1 and service["InvocationID"] == record["token"], "print process changed")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(SOCKET)
        peer = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        require(peer == pid, "unexpected print socket owner")
        request = {
            "id": 1,
            "method": "plus4/ownership",
            "params": {"action": "seal" if seal else "inspect"},
        }
        client.sendall(json.dumps(request).encode() + b"\x03")
        buf = bytearray()
        while b"\x03" not in buf:
            chunk = client.recv(4096)
            require(chunk and len(buf) < 8192, "no print ownership reply")
            buf.extend(chunk)
    result = json.loads(buf.split(b"\x03")[0])
    require(
        result == {"id": 1, "result": {"profile": record["profile"], "sealed": seal, "idle": True}},
        "print service must be ready, stationary, idle and cool",
    )


def idle(printer, *, preparing=False, probing=False, selection=None, levelling_bed=None):
    if printer.get_state_message()[1] != "ready":
        return False
    now = printer.get_reactor().monotonic()

    def status(name):
        return printer.lookup_object(name).get_status(now)

    sd = status("virtual_sdcard")
    end, clock, empty = printer.lookup_object("toolhead").check_busy(now)
    if (
        (not probing and not (empty is True and end <= clock))
        or sd["is_active"] is not False
        or (selection is None and sd["file_path"] is not None)
        or (
            selection is not None
            and (
                not preparing
                or printer.lookup_object("virtual_sdcard").current_file is not selection
                or printer.lookup_object("virtual_sdcard").file_position != 0
            )
        )
        or status("print_stats")["state"] not in ("standby", "complete", "cancelled")
        # Klipper reports Printing while our own moves hold the command lock.
        or status("idle_timeout")["state"]
        not in (("Idle", "Ready", "Printing") if preparing else ("Idle", "Ready"))
        or status("pause_resume")["is_paused"] is not False
        or status("gcode_macro M600")["pending"] is not False
    ):
        return False
    return heater_state(printer, now, levelling_bed)


def cold(printer, now):
    return heater_state(printer, now, None)


def heater_state(printer, now, levelling_bed):
    def status(name):
        return printer.lookup_object(name).get_status(now)

    heaters = status("heaters")["available_heaters"]
    if not {"extruder", "heater_bed"} <= set(heaters):
        return False
    for name in heaters:
        if name == "heater_bed" and levelling_bed is not None:
            if not levelling_bed.valid(now):
                return False
            continue
        h = status(name)
        if (
            type(h["target"]) not in (int, float)
            or h["target"] != 0
            or type(h["temperature"]) not in (int, float)
            or not 0 < h["temperature"] < 45
        ):
            return False
    return True


def valid_mesh(matrix, size):
    return len(matrix) == size and all(
        len(row) == size
        and all(type(value) in (int, float) and math.isfinite(value) for value in row)
        for row in matrix
    )


class TagEvents:
    """Consume startup or a single observed insertion at most once."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.starting = True
        self.previous = None
        self.pending = []
        self.previous_time = None

    def reset(self):
        self.pending.clear()
        self.previous = None
        self.starting = False

    def observe(self, now, box, settings, available):
        if (
            not available
            or box.get("online") is not True
            or box.get("path_occupied") is not False
            or type(box.get("present")) is not list
            or type(box.get("lane_changes")) is not list
        ):
            self.reset()
            return None
        present = tuple(box["present"])
        counters = tuple(box["lane_changes"])
        if len(present) != 4 or len(counters) != 4 or any(type(b) is not bool for b in present):
            self.reset()
            return None
        current = (present, counters, box["path_changes"], box["motion_edges"])
        previous = self.previous
        self.previous = current
        if self.previous_time is not None and not 0 <= now - self.previous_time <= 1.5:
            self.reset()
            previous = None
            self.previous = current
        self.previous_time = now
        if current != previous:
            self.pending.clear()
            kind = "boot" if self.starting else "insert"
            self.starting = False
            if settings[kind]:
                for i, r in enumerate(self.mapping):
                    if not present[i] or any(
                        present[j] for j, v in enumerate(self.mapping) if r == v and i != j
                    ):
                        continue
                    if kind == "insert":
                        if not previous or previous[0][i]:
                            continue
                        old = list(present)
                        old[i] = False
                        counts = list(counters)
                        counts[i] -= 1
                        if previous != (tuple(old), tuple(counts), *current[2:]):
                            continue
                    self.pending.append((now, kind, i))
        if self.pending:
            stamp, kind, lane = self.pending[0]
            if not settings[kind] or not 0 <= now - stamp < 5:
                self.pending.clear()
            elif now - stamp >= 2:
                self.pending.pop(0)
                return lane
        return None


class StationaryTags:
    """One explicit lane on a commissioned, shared reader. No spool rotation."""

    def __init__(self, printer, devices, mapping):
        require(devices.slot and valid_readers(mapping), "Invalid Box reader mapping")
        self.printer, self.devices, self.mapping = printer, devices, mapping
        self.last = -1
        self.settings = None
        self.labels = {}
        self.reading = None
        printer.lookup_object("webhooks").register_endpoint("plus4/reader", self.handle)

    def current_labels(self, now):
        if self.labels:
            box = self.printer.lookup_object("plus4_box box1").get_status(now)
            for key, reading in list(self.labels.items()):
                lane = int(key)
                if (
                    box["online"] is not True
                    or box["present"][lane] is not True
                    or box["lane_changes"][lane] != reading["counter"]
                ):
                    del self.labels[key]
        return self.labels.copy()

    def activate(self, profile, directory=None):
        if __package__:
            from . import reload_store
        else:
            import reload_store
        self.preferences = {
            key: reload_store.Preference(directory or reload_store.DIRECTORY, profile, "tag-" + key)
            for key in ("boot", "insert")
        }
        self.settings = {key: item.read() is True for key, item in self.preferences.items()}
        self.events = TagEvents(self.mapping)
        p = self.printer
        p.lookup_object("webhooks").register_endpoint("plus4/reader-setting", self.setting)

        def ready():
            reactor = p.get_reactor()
            reactor.register_timer(self.poll, reactor.monotonic() + 1)

        p.register_event_handler("klippy:ready", ready)

    def available(self, insertion=None):
        d = self.devices
        return (
            d.preparation["phase"] in ("idle", "complete", "started")
            and (
                not d.colours
                or (
                    d.colours.phase in ("idle", "ended")
                    or insertion is not None
                    and d.colours.station is insertion
                    and d.colours.phase == "box_insert_wait"
                )
                and not d.colours.tools.pending
            )
            and (not d.loader or d.loader.phase == "idle")
            and not self.printer.lookup_object("pause_resume").pause_command_sent
            and idle(self.printer)
        )

    def setting(self, req):
        lookup = self.printer.lookup_object
        mutex = lookup("gcode").get_mutex()
        if mutex.test():
            raise req.error("Printer busy")
        mutex.lock()
        try:
            now = self.printer.get_reactor().monotonic()
            stamp = req.get_float("sample")
            name = req.get_str("setting")
            value = req.get_str("enable")
            require(
                req.get_str("instance") == self.devices.instance
                and self.last < stamp <= now
                and now - stamp < 2
                and name in self.preferences
                and value in ("0", "1")
                and not req.get_client_connection().is_closed(),
                "Stale reader preference",
            )
            self.last = stamp
            enabled = value == "1"
            panel = req.get_str("panel", None)
            if panel is not None:
                require(
                    self.devices.state == "connected"
                    and lookup("plus4_panel").get_status(now)
                    == {"profile": "2.1.3", "instance": panel, "job": 0}
                    and self.settings[name] is not enabled,
                    "Reader setting or panel changed",
                )
            if enabled:
                guard = lookup("plus4_box_guard")
                require(
                    self.available()
                    and guard.slot is None
                    and guard.reason is None
                    and not guard._observe(now, require_filament=False)[1]
                    and lookup("filament_switch_sensor filament").get_status(now)[
                        "filament_detected"
                    ]
                    is False,
                    "Expected an idle printer with a clear path",
                )
            self.events.reset()
            try:
                self.preferences[name].write(enabled)
            except OSError as exc:
                self.settings[name] = False
                raise ValueError("Check reader preference storage") from exc
            self.settings[name] = enabled
            req.send(self.settings.copy())
        except ValueError as exc:
            raise req.error(str(exc)) from exc
        finally:
            mutex.unlock(None, None, None)

    def poll(self, eventtime):
        import logging

        p = self.printer
        reactor = p.get_reactor()
        now = reactor.monotonic()
        lookup = p.lookup_object
        mutex = lookup("gcode").get_mutex()
        if p.get_state_message()[1] != "ready":
            return reactor.NEVER
        if not any(self.settings.values()) or mutex.test():
            self.events.reset()
            return now + 0.5
        mutex.lock()
        try:
            box = lookup("plus4_box box1").get_status(now)
            guard = lookup("plus4_box_guard")
            available = (
                guard.slot is None
                and guard.reason is None
                and self.available()
                and lookup("filament_switch_sensor filament").get_status(now)["filament_detected"]
                is False
            )
            lane = self.events.observe(now, box, self.settings, available)
            if lane is not None:
                evidence = box_evidence(box, lookup("toolhead").get_status(now)["print_time"], None)
                result = self.scan(now, lane, evidence, lambda: False)
                self.labels[str(lane)] = dict(result, counter=box["lane_changes"][lane])
        except Exception as exc:  # noqa: BLE001 - optional reader failures cannot restart the printer
            logging.getLogger(__name__).warning(
                "Stationary reader unavailable (%s)", type(exc).__name__
            )
            self.events.reset()
        finally:
            mutex.unlock(None, None, None)
        return reactor.monotonic() + 0.5

    def handle(self, req):
        mutex = self.printer.lookup_object("gcode").get_mutex()
        if mutex.test():
            raise req.error("Printer busy")
        mutex.lock()
        try:
            result = self.read(req)
        except ValueError as exc:
            raise req.error(str(exc)) from exc
        finally:
            mutex.unlock(None, None, None)
        req.send(result)

    def read(self, req):
        p, d = self.printer, self.devices
        sample = req.get_float("sample")
        slot = req.get_str("slot")
        require(
            req.get_str("instance") == d.instance
            and self.last < sample <= p.get_reactor().monotonic()
            and slot in ("slot0", "slot1", "slot2", "slot3"),
            "Stale or unrelated tag request",
        )
        self.last = sample
        lane = int(slot[-1])
        self.labels.pop(str(lane), None)
        if self.settings is not None:
            self.events.reset()
        return self.scan(
            sample, lane, req.get_dict("evidence"), req.get_client_connection().is_closed
        )

    def inserted(self, task, now):
        if not self.settings or not self.settings["insert"]:
            return
        self.events.reset()
        lane = int(task.slot[-1])
        if any(
            task.evidence["present"][i] and i != lane and r == self.mapping[lane]
            for i, r in enumerate(self.mapping)
        ):
            return
        result = self.scan(now, lane, task.evidence, lambda: task.c.abort, insertion=task)
        self.labels[str(lane)] = dict(result, counter=task.evidence["lane_changes"][lane])

    def scan(self, sample, lane, evidence, closed, *, insertion=None):
        p = self.printer
        lookup = p.lookup_object
        index = self.mapping[lane]
        reader = lookup("plus4_box_rfid reader" + index)
        require(reader.retained and reader.query is not None, "Reader not available")
        guard = lookup("plus4_box_guard")
        epoch = guard.epoch
        box = lookup("plus4_box box1")

        def check():
            now = p.get_reactor().monotonic()
            data = box.get_status(now)
            require(
                not closed()
                and 0 <= now - sample < 2
                and self.available(insertion)
                and guard.epoch is epoch
                and guard.slot is None
                and guard.reason is None
                and guard.last is not None
                and 0 <= now - guard.last <= 1
                and box.changed is not None
                and now - box.changed >= 2
                and data["online"] is True
                and data["path_occupied"] is False
                and lookup("filament_switch_sensor filament").get_status(now)["filament_detected"]
                is False,
                "Expected a cold, idle printer and stable empty path",
            )
            guard._observe(now, require_filament=False)
            require(
                evidence
                == box_evidence(data, lookup("toolhead").get_status(now)["print_time"], None)
                and all(
                    data["present"][i] is (i == lane)
                    for i, r in enumerate(self.mapping)
                    if r == index
                ),
                "Changed or ambiguous spool on shared reader",
            )

        check()
        # The two MCU requests yield to Klippy. Advertise just the verified
        # lane and its insertion counter until both samples are complete.
        self.reading = {"lane": lane, "counter": evidence["lane_changes"][lane]}
        try:
            first = reader.sample()
            check()
            second = reader.sample()
            check()
        finally:
            self.reading = None
        require(
            first == second and len(first) >= 2 and 1 <= first[0] <= 99 and 1 <= first[1] <= 24,
            "Invalid or inconsistent spool samples",
        )
        return {"material": first[0], "color": first[1]}


def valid_profile(operation, name):
    return (
        operation in ("LOAD", "SAVE", "REMOVE")
        and isinstance(name, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}", name)
        and name == name.rstrip(" .")
        and (operation != "SAVE" or name.lower() != "default")
    )


def levelling_temperature(value):
    return type(value) is int and 35 <= value <= 120


class LevellingBed:
    """Own the bed target for a single standalone measurement."""

    def __init__(self, printer, target, now):
        self.target = target
        self.settled = False
        lookup = printer.lookup_object
        settings = lookup("configfile").get_status(now)["settings"]["heater_bed"]
        self.limit = settings["max_temp"]
        self.heaters = lookup("heaters")
        self.heater = self.heaters.lookup_heater("heater_bed")
        require(
            self.heater is not None
            and settings.get("control") == "pid"
            and levelling_temperature(target)
            and math.isfinite(self.limit)
            and target < self.limit,
            "Check commissioned bed PID limits",
        )
        self.check_cold(now)

    def check_cold(self, now):
        # The pinned heater returns zero for a stale MCU reading.
        measured, active = self.heater.get_temp(now)
        require(active == 0 and 0 < measured < 45, "Expected a fresh cold bed sample")

    def valid(self, now):
        measured, active = self.heater.get_temp(now)
        return (
            active == self.target
            and 0 < measured < self.limit
            and (abs(measured - self.target) <= 2 if self.settled else measured <= self.target + 5)
        )

    def release(self, now):
        try:
            self.heater.set_temp(0)
            require(self.heater.get_temp(now)[1] == 0, "Bed target did not clear")
        except Exception:
            self.heaters.turn_off_all_heaters()
            raise


class Preparation:
    """One attended stock-probe cycle, optionally holding a staged job."""

    steps = (
        ("clear", "BED_MESH_CLEAR"),
        ("home", "G28"),
        ("tram", "Z_TILT_ADJUST"),
        ("home-z", "G28 Z"),
        ("mesh", "BED_MESH_CALIBRATE"),
    )

    def __init__(self, printer):
        self.printer = printer
        self.last = -1
        self.started = None
        self.bed = None
        self.cancel = False
        self.client = None
        self.selection = self.supply = self.panel = self.ticket = None
        # The pinned Klipper profile manager replaces entries on every save.
        # Keep only entries from this tramming cycle and this Klippy process.
        self.mesh_profiles = {}
        printer.register_event_handler("probe:update_results", self.probe)
        printer.register_event_handler("stepper_enable:motor_off", self.mesh_profiles.clear)

    def interrupt(self):
        self.cancel = True
        if self.bed is not None:
            self.bed.release(self.printer.get_reactor().monotonic())

    def warm(self, device, client, bed):
        reactor = self.printer.get_reactor()
        bed.check_cold(reactor.monotonic())
        self.bed = bed
        device.preparation["step"] = "bed-heating"
        bed.heater.set_temp(bed.target)
        while True:
            self.check(device, client, "clear")
            now = reactor.monotonic()
            if not bed.heater.check_busy(now):
                bed.settled = True
                self.check(device, client, "clear")
                return
            reactor.pause(now + 0.25)

    def profile(self, req, device, client, gcode, now):
        operation = req.get_str("operation")
        name = req.get_str("profile")
        require(valid_profile(operation, name), "Invalid mesh profile")
        bed = self.printer.lookup_object("bed_mesh")
        mesh = bed.get_status(now)
        profiles = mesh["profiles"]
        if operation == "SAVE":
            self.check(device, client, "mesh")
            source = mesh["profile_name"]
            require(
                (name in profiles or len(profiles) < 16)
                and source in profiles
                and self.mesh_profiles.get(source) is profiles[source]
                and mesh["probed_matrix"] == profiles[source]["points"],
                "Expected a verified active mesh and available profile space",
            )
        else:
            require(name in profiles, "Missing profile")
        if operation == "LOAD":
            require(
                self.mesh_profiles.get(name) is profiles[name]
                and self.printer.lookup_object("z_tilt").get_status(now)["applied"] is True,
                "Recalibrate this profile after tramming",
            )
        try:
            gcode.run_script_from_command(f'BED_MESH_PROFILE {operation}="{name}"')
            after = bed.get_status(self.printer.get_reactor().monotonic())
            if operation == "LOAD":
                self.check(device, client, "mesh")
                require(
                    after["profile_name"] == name
                    and after["probed_matrix"] == profiles[name]["points"],
                    "Unexpected loaded mesh",
                )
                device.panel_mesh = None
                device.preparation.update(phase="complete", step=None)
            elif operation == "SAVE":
                saved = after["profiles"][name]
                require(saved["points"] == mesh["probed_matrix"], "Profile save failed")
                self.mesh_profiles[name] = saved
            else:
                require(name not in after["profiles"], "Profile removal failed")
                self.mesh_profiles.pop(name, None)
        except Exception:
            if operation == "LOAD" and self.printer.get_state_message()[1] == "ready":
                device.panel_mesh = None
                device.preparation_fault_id = uuid.uuid4().hex
                device.preparation.update(phase="fault", step="mesh")
                gcode.run_script_from_command("BED_MESH_CLEAR")
            raise
        req.send({"phase": "profile", "step": None})

    def dashboard_steps(self, req, action, now):
        lookup = self.printer.lookup_object
        tool = lookup("toolhead")
        stamp = req.get_float("print_time")
        require(math.isfinite(stamp) and stamp == tool.check_busy(now)[0], "Stale motion sample")
        if action == "dashboard-profile":
            require(tool.get_status(now)["homed_axes"] == "xyz", "Home before using profiles")
            return ()
        steps = dict(self.steps)
        names = ["clear"]
        if action != "dashboard-clear":
            require(tool.get_status(now)["homed_axes"] == "xyz", "Home before levelling")
            previous = lookup("plus4_handover").preparation
            if (
                action == "dashboard-tram"
                or previous.get("step") in ("tram", "home-z")
                or lookup("z_tilt").get_status(now)["applied"] is not True
            ):
                names.extend(("tram", "home-z"))
            if action == "dashboard-mesh":
                names.append("mesh")
        return [(name, steps[name]) for name in names]

    def probe(self, results):
        if self.client is None:
            # Standalone probe sessions (including local tramming) bypass this cycle.
            self.mesh_profiles.clear()
            return
        try:
            self.check(self.printer.lookup_object("plus4_handover"), self.client, probing=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise self.printer.command_error("Preparation interrupted while probing") from exc

    def handle(self, req):
        lookup = self.printer.lookup_object
        device = lookup("plus4_handover")
        now = self.printer.get_reactor().monotonic()
        stamp = req.get_float("sample")
        action = req.get_str("action")
        if (
            req.get_str("instance") != device.instance
            or not self.last < stamp <= now
            or now - stamp >= 2
        ):
            raise req.error("Stale or unrelated preparation request")
        self.last = stamp
        if action in ("abort-prepare", "panel-abort"):
            if action == "panel-abort" and (
                not self.ticket
                or self.ticket != req.get_str("ticket")
                or self.panel != req.get_str("panel")
            ):
                raise req.error("Different panel preparation")
            if self.started is None or stamp < self.started:
                raise req.error("No matching preparation")
            self.interrupt()
            req.send({"phase": "stopping", "step": device.preparation["step"]})
            return
        gcode = lookup("gcode")
        mutex = gcode.get_mutex()
        automatic = action == "prepare-auto"
        start = automatic or action == "prepare-start"
        if start:
            name = req.get_str("filename")
            if not re.fullmatch(r"tmp[a-z0-9_]+\.gcode", name):
                raise req.error("Expected a staged job")
            if automatic:
                colour = device.colours
                if not (
                    device.slot and colour and colour.automatic and "prepare" in colour.automatic
                ):
                    raise req.error(
                        "Expected an automatic profile with measured preparation travel"
                    )
            elif device.slot or device.colours:
                raise req.error("Expected a staged external-spool job")
        dashboard = action in (
            "dashboard-tram",
            "dashboard-mesh",
            "dashboard-clear",
            "dashboard-profile",
        )
        if (
            (
                not dashboard
                and action not in ("prepare", "prepare-start", "prepare-auto", "panel-prepare")
            )
            or mutex.test()
            or lookup("beacon", None) is not None
        ):
            raise req.error("Expected an idle stock probe profile")
        mutex.lock()
        try:
            client = req.get_client_connection()
            self.started, self.cancel = now, False
            self.panel = req.get_str("panel", "") if start or action == "panel-prepare" else ""
            if action == "panel-prepare":
                self.ticket = req.get_str("ticket")
                movement = req.get_float("print_time")
                require(
                    re.fullmatch("[a-f0-9]{32}", self.panel)
                    and re.fullmatch("[a-f0-9]{32}", self.ticket)
                    and math.isfinite(movement)
                    and lookup("toolhead").check_busy(now)[0] == movement,
                    "Changed panel or position before preparation",
                )
            self.check(device, client)
            steps = self.dashboard_steps(req, action, now) if dashboard else self.steps
            target = req.get_str("bed_target", "0")
            heating = None
            if target != "0":
                require(
                    action in ("panel-prepare", "dashboard-mesh")
                    and re.fullmatch("[1-9][0-9]{1,2}", target),
                    "Bed heat requires a standalone calibration",
                )
                heating = LevellingBed(self.printer, int(target), now)
            if action == "dashboard-profile":
                return self.profile(req, device, client, gcode, now)
            self.client = client
            state = device.preparation
            device.panel_mesh = self.ticket
            state.update(phase="running", step=None)
            try:
                if start:
                    from extras.plus4_job import _stamp
                    from extras.plus4_job_check import inspect_job

                    state["step"] = "preflight"
                    sd = lookup("virtual_sdcard")
                    job = lookup("plus4_job")
                    require(sd.current_file is None, "Job already selected")
                    if automatic:
                        self.supply = colour.clear_supply(now)
                    gcode.run_script_from_command("M23 " + name)
                    self.selection = sd.current_file
                    require(
                        self.selection is not None and Path(self.selection.name).name == name,
                        "Unexpected selection",
                    )
                    stamp = _stamp(self.selection)
                    if automatic:
                        plan = colour.scan_selection(self.selection, stamp)
                    else:
                        report = inspect_job(
                            job._lines(self.selection, stamp[-1]), {}, chamber=job.chamber
                        )
                        self.selection.seek(0)
                        require(report["ok"], "Invalid staged job")
                    require(stamp == _stamp(self.selection), "Staged job changed")
                    self.check(device, client, selecting=True)
                for step, command in steps:
                    state["step"] = step
                    if step == "tram":
                        self.mesh_profiles.clear()
                    if step == "mesh":
                        self.mesh_profiles.pop("default", None)
                    gcode.run_script_from_command(command)
                    lookup("toolhead").wait_moves()
                    self.check(device, client, step)
                    if step == "clear" and heating is not None:
                        self.warm(device, client, heating)
                    if step == "mesh":
                        if self.bed is not None:
                            self.bed.release(self.printer.get_reactor().monotonic())
                            self.bed = None
                        measured = lookup("bed_mesh").get_status(
                            self.printer.get_reactor().monotonic()
                        )
                        profile = measured.get("profiles", {}).get("default")
                        if profile and profile.get("points") == measured["probed_matrix"]:
                            self.mesh_profiles["default"] = profile
                if automatic:
                    state["step"] = "entry"

                    def check_entry():
                        self.check(device, client, "mesh")
                        require(stamp == _stamp(self.selection), "Staged job changed")

                    colour.approach(check_entry)
                    check_entry()
                    self.started = self.client = None
                    state.update(phase="dispatching", step="feed")
                    colour.reset_start()
                    try:
                        colour.begin_feed(self.selection, stamp, plan, client)
                    except Exception as exc:
                        colour.fail(exc)
                        raise
                elif start:
                    require(stamp == _stamp(self.selection), "Staged job changed")
                    # From this point use normal SD cancellation. The native
                    # start scans the same descriptor again under this lock.
                    self.started = self.client = None
                    state.update(phase="dispatching", step="start")
                    gcode.run_script_from_command("M24")
            except Exception:
                device.preparation_fault_id = uuid.uuid4().hex
                state["phase"] = "fault"
                if (
                    self.selection is not None
                    and sd.current_file is self.selection
                    and not sd.is_active()
                ):
                    sd._reset_file()
                # A rejected or interrupted last sample must not enable print start.
                if (
                    state["step"] in ("mesh", "entry", "feed", "start")
                    and self.printer.get_state_message()[1] == "ready"
                ):
                    gcode.run_script_from_command("BED_MESH_CLEAR")
                raise
            # A cleared or trammed bed has no mesh and cannot signal readiness.
            phase = "complete" if steps[-1][0] == "mesh" else "idle"
            state.update(phase="started" if start else phase, step=None)
            req.send(state.copy())
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise req.error("Preparation refused or interrupted") from exc
        finally:
            try:
                if self.bed is not None:
                    self.bed.release(self.printer.get_reactor().monotonic())
            finally:
                self.bed = None
                self.started = self.client = self.selection = self.supply = None
                self.panel = self.ticket = None
                mutex.unlock(None, None, None)

    def check(self, device, client, step=None, *, probing=False, selecting=False):
        lookup = self.printer.lookup_object
        now = self.printer.get_reactor().monotonic()
        require(
            not self.cancel
            and not client.is_closed()
            and 0 <= now - self.started < 1800
            and idle(
                self.printer,
                preparing=selecting or probing or step is not None,
                probing=probing,
                selection=self.selection,
                levelling_bed=self.bed,
            )
            and lookup("pause_resume").pause_command_sent is False,
            "Preparation interrupted",
        )
        if self.panel:
            require(
                device.panel == "2.1.3"
                and device.state == "connected"
                and lookup("plus4_panel").get_status(now)
                == {"profile": "2.1.3", "instance": self.panel, "job": 0},
                "Preparation panel disconnected or changed",
            )
        if device.slot:
            guard = lookup("plus4_box_guard").get_status(now)
            require(
                guard["state"] == "disarmed"
                and guard["latched"] is False
                and (not device.colours or device.colours.phase in ("idle", "ended"))
                and (not device.loader or device.loader.phase == "idle"),
                "Check Box state",
            )
        if self.supply is not None:
            require(device.colours.clear_supply(now) == self.supply, "Box supply changed")
        if step is None:
            return
        mesh = lookup("bed_mesh").get_status(now)
        if step == "mesh":
            require(
                # The pinned profile takes 9 points per axis, with two interpolated
                # points in each interval of the resulting bicubic surface.
                valid_mesh(mesh["probed_matrix"], 9) and valid_mesh(mesh["mesh_matrix"], 25),
                "Invalid bed mesh",
            )
        else:
            require(mesh["mesh_matrix"] == [[]], "Mesh still active")
        if step != "clear":
            require(lookup("toolhead").get_status(now)["homed_axes"] == "xyz", "Homing incomplete")
        if step in ("tram", "home-z", "mesh"):
            require(lookup("z_tilt").get_status(now)["applied"] is True, "Tram incomplete")


class Interrupts:
    """Stop a live SD temperature wait without bypassing Klipper's heater controls."""

    def __init__(self, printer, preparation):
        self.printer = printer
        self.preparation = preparation
        self.heating = None
        self.cancelled = False
        printer.register_event_handler("klippy:ready", self.ready)

    def ready(self):
        lookup = self.printer.lookup_object
        gcode = lookup("gcode")
        self.device = lookup("plus4_handover")
        self.heaters = lookup("heaters")
        self.sd = lookup("virtual_sdcard")
        report = self.heaters._get_temp

        # Both wait loops in the pinned Klipper call _get_temp once per
        # second. Interrupt before the next sleep, or at command return if
        # the target just settled. PID check_busy can stay true at target 0.
        def checked_report(eventtime):
            self.check()
            return report(eventtime)

        self.heaters._get_temp = checked_report
        for command in ("M109", "M190", "TEMPERATURE_WAIT"):
            original = gcode.register_command(command, None)
            if original is None:
                raise self.printer.config_error("Missing temperature command " + command)
            gcode.register_command(command, self.wrap(original, command))

    def check(self):
        if self.cancelled:
            raise self.printer.command_error("SD temperature wait interrupted")

    def wrap(self, original, command):
        def run(gcmd):
            if not self.sd.is_cmd_from_sd() or self.sd.current_file is None:
                return original(gcmd)
            if command == "TEMPERATURE_WAIT":
                self.heating = {
                    "heater_generic chamber": "chamber_heating",
                    "heater_bed": "bed_heating",
                    "extruder": "extruder_heating",
                }.get(gcmd.get("SENSOR", ""))
            else:
                self.heating = "extruder_heating" if command == "M109" else "bed_heating"
            self.device.thermal_wait = self.printer.get_reactor().monotonic()
            try:
                original(gcmd)
                self.check()
            finally:
                self.heating = None
                self.device.thermal_wait = None
                self.cancelled = False

        return run

    def stop_wait(self, req, stamp):
        started = self.device.thermal_wait
        if started is None:
            return False
        if stamp < started:
            raise req.error("Stale temperature interrupt")
        if not self.cancelled:
            self.cancelled = True
            self.heaters.turn_off_all_heaters()
        return True

    def panel_interrupt(self, req):
        # The paired endpoint normally acquires the G-code mutex. A waiting
        # SD command owns that mutex, so validate the same event here first.
        if self.device.panel != "2.1.3" or self.printer.get_state_message()[1] != "ready":
            raise req.error("No active paired display")
        event = req.get_dict("event")
        panel = self.printer.lookup_object("plus4_panel")
        now = self.printer.get_reactor().monotonic()
        current = panel.get_status(now)
        if (
            event.keys() != {"action", "value", "job", "sample", "instance"}
            or event["action"] != "cancel"
            or type(event["value"]) is not int
            or event["value"] != 1
            or event["instance"] != current["instance"]
            or type(event["job"]) is not int
            or not event["job"] == current["job"] > 0
            or type(event["sample"]) not in (int, float)
            or not panel.last < event["sample"] <= now
            or now - event["sample"] >= 2
            or self.sd.current_file is None
            or not self.sd.is_active()
            or self.printer.lookup_object("print_stats").get_status(now)["state"] != "printing"
        ):
            raise req.error("Stale panel cancellation")
        interrupted = self.stop_wait(req, event["sample"])
        if interrupted:
            panel.last = event["sample"]
        req.send({"wait_interrupted": interrupted})

    def handle(self, req):
        device = self.device
        action = req.get_str("action")
        stamp = req.get_float("sample")
        if (
            req.get_str("instance") != device.instance
            or action not in ("breakmacro", "breakheater")
            or not 0 <= self.printer.get_reactor().monotonic() - stamp < 2
        ):
            raise req.error("Stale or unrelated interrupt")
        interrupted = self.stop_wait(req, stamp)
        if device.colours and device.colours.phase == "box_heat" and stamp >= device.colours.last:
            device.colours.abort = True
            self.heaters.turn_off_all_heaters()
            interrupted = True
        if self.preparation.started is not None and stamp >= self.preparation.started:
            if self.preparation.bed is not None:
                interrupted = True
                self.preparation.interrupt()
            elif action == "breakmacro":
                self.preparation.cancel = True
        if action == "breakmacro":
            if (
                device.loader
                and device.loader.phase in ("to_path", "to_inlet")
                and stamp >= device.loader.last
            ):
                device.loader.cancel = True
            if (
                device.colours
                and device.colours.phase not in ("idle", "fault", "ended", "printing")
                and stamp >= device.colours.last
            ):
                device.colours.abort = True
        req.send({"accepted": True, "wait_interrupted": interrupted})


def register(printer, profile):
    if __package__:
        from .manual import Manual
        from .print_status import PrintStatus
    else:
        from manual import Manual
        from print_status import PrintStatus

    # Hold the same mutex as virtual SD and gcode/script from the final idle
    # observation until process exit. Never wait behind an in-flight command.
    mutex = printer.lookup_object("gcode").get_mutex()
    sealed = False
    power_ticket = None

    def ownership(req):
        nonlocal sealed, power_ticket
        action = req.get_str("action")
        ok = False
        if action in ("inspect", "seal") and (sealed or not mutex.test()):
            if not sealed:
                mutex.lock()
            try:
                # The standalone controller releases the mutex while waiting
                # for the guard and Klipper idle timer to settle.
                device = printer.lookup_object("plus4_handover")
                colour = getattr(device, "colours", None)
                ok = getattr(colour, "station", None) is None and idle(printer)
                if ok and action == "seal":
                    sealed = True
                    # The supervisor now owns the lock through process exit.
                    power_ticket = None
            except (KeyError, TypeError, ValueError, AttributeError):
                ok = False
            finally:
                if not sealed:
                    mutex.unlock(None, None, None)
        req.send({"profile": profile, "sealed": sealed, "idle": ok})

    last_remote = -1
    preparation = Preparation(printer)
    interrupts = Interrupts(printer, preparation)
    printer.add_object("print_stats_manager", PrintStatus(printer, interrupts))

    def clear_finished(req):
        # Native SDCARD_RESET_FILE can pause and close a live selection.
        # Never enqueue it behind another command or a service handover.
        if mutex.test():
            raise req.error("Printer busy")
        mutex.lock()
        try:
            lookup = printer.lookup_object
            device = lookup("plus4_handover")
            now = printer.get_reactor().monotonic()
            sd = lookup("virtual_sdcard")
            stats = lookup("print_stats").get_status(now)
            if (
                printer.get_state_message()[1] != "ready"
                or req.get_str("instance") != device.instance
                or not 0 <= now - req.get_float("sample") < 2
                or stats["state"] not in ("cancelled", "complete")
                or not stats["filename"]
                or stats["filename"] != req.get_str("filename")
                or sd.current_file is not None
                or sd.is_active()
                or lookup("pause_resume").pause_command_sent
                or lookup("pause_resume").get_status(now)["is_paused"] is not False
                or any(
                    lookup(name).get_status(now)["target"] != 0
                    for name in lookup("heaters").get_status(now)["available_heaters"]
                )
            ):
                raise req.error("Expected the same finished print with heaters off")
            lookup("gcode").run_script_from_command("SDCARD_RESET_FILE")
            device.remote_job = None
            req.send({"cleared": True})
        finally:
            mutex.unlock(None, None, None)

    last_chime = None

    def chime(req):
        """One bounded signal per finished SD selection. Never queue behind a command."""
        nonlocal last_chime
        lookup = printer.lookup_object
        device = lookup("plus4_handover")
        now = printer.get_reactor().monotonic()
        name = req.get_str("filename")
        stats = lookup("print_stats").get_status(now)
        sd = lookup("virtual_sdcard")
        if (
            mutex.test()
            or printer.get_state_message()[1] != "ready"
            or device.panel != "2.1.3"
            or device.state != "connected"
            or req.get_client_connection().is_closed()
            or req.get_str("instance") != device.instance
            or not 0 <= now - req.get_float("sample") < 2
            or not re.fullmatch(r"tmp[a-z0-9_]{8}\.gcode", name)
            or name == last_chime
            or stats["filename"] != name
            or stats["state"] not in ("complete", "cancelled")
            or sd.is_active()
            or sd.current_file is not None
            or lookup("pause_resume").is_paused
            or lookup("pause_resume").pause_command_sent
            or device.thermal_wait is not None
            or device.preparation["phase"] not in ("idle", "complete", "started")
            or (device.colours and device.colours.phase not in ("idle", "ended"))
            or (device.loader and device.loader.phase not in ("idle", "confirmed"))
            or any(
                lookup(h).get_status(now)["target"] != 0
                for h in lookup("heaters").get_status(now)["available_heaters"]
            )
            or lookup("output_pin beeper").get_status(now)["value"] != 0
        ):
            raise req.error("Expected a new finished job with heaters off")
        mutex.lock()
        try:
            last_chime = name
            run = lookup("gcode").run_script_from_command
            for index in range(2):
                if index:
                    run("G4 P500")
                try:
                    run("SET_PIN PIN=beeper VALUE=1")
                    run("G4 P500")
                finally:
                    run("SET_PIN PIN=beeper VALUE=0")
        finally:
            mutex.unlock(None, None, None)
        req.send({"played": True})

    def restart_status(req):
        args = printer.get_start_args()
        req.send(
            {
                "instance": printer.lookup_object("plus4_handover").instance,
                "profile": profile,
                "previous": args.get("plus4_previous"),
                "reason": args.get("start_reason"),
            }
        )

    def restart(req, *, power=False, from_panel=False):
        # Re-enter Klippy's own main loop. Exiting the service would invoke
        # the resident supervisor's rollback path.
        nonlocal sealed, power_ticket
        if sealed or mutex.test():
            raise req.error("Printer busy")
        mutex.lock()
        try:
            device = printer.lookup_object("plus4_handover")
            colour = getattr(device, "colours", None)
            loader = getattr(device, "loader", None)
            reason = "hold" if power else req.get_str("reason")
            if from_panel:
                now = printer.get_reactor().monotonic()
                if (
                    device.panel != "2.1.3"
                    or device.state != "connected"
                    or printer.lookup_object("plus4_panel").get_status(now)
                    != {"profile": "2.1.3", "instance": req.get_str("panel"), "job": 0}
                ):
                    raise req.error("Restart panel changed")
            if (
                (not power and reason not in ("restart", "firmware_restart"))
                or req.get_str("instance") != device.instance
                or req.get_str("profile") != profile
                or not 0 <= printer.get_reactor().monotonic() - req.get_float("sample") < 2
                or req.get_client_connection().is_closed()
                or device.thermal_wait is not None
                or device.preparation["phase"] not in ("idle", "complete")
                or getattr(colour, "station", None) is not None
                or getattr(colour, "phase", "idle") not in ("idle", "ended")
                or getattr(loader, "phase", "idle") != "idle"
                or not idle(printer)
            ):
                raise req.error("Restart requires the same cold idle service")
            if power:
                ticket = req.get_str("ticket")
                if not re.fullmatch("[a-f0-9]{32}", ticket):
                    raise req.error("Invalid power request")
                power_ticket = ticket
                sealed = True
                req.send({"held": ticket})
                return
            printer.get_start_args()["plus4_previous"] = device.instance
            printer.lookup_object("gcode").request_restart(reason)
            sealed = True
            req.send({"accepted": reason})
        finally:
            if not sealed:
                mutex.unlock(None, None, None)

    def reject_power(req):
        nonlocal sealed, power_ticket
        if not (
            sealed
            and power_ticket
            and req.get_str("ticket") == power_ticket
            and req.get_str("instance") == printer.lookup_object("plus4_handover").instance
        ):
            raise req.error("Power reservation unavailable")
        power_ticket = None
        sealed = False
        mutex.unlock(None, None, None)
        req.send({"released": True})

    def emergency_stop(req):
        # Mirror Klipper's emergency_stop webhook, with an additional
        # instance check. Neither SD nor G-code locks may delay shutdown.
        if req.get_str("instance") != printer.lookup_object("plus4_handover").instance:
            raise req.error("Print service changed")
        printer.invoke_shutdown("Shutdown requested by Plus4 dashboard")
        req.send({"shutdown": True})

    def remote_barrier(req):
        # A cancellation may arrive over another socket before the start it
        # supersedes. Reject every outstanding sample through this instant.
        nonlocal last_remote
        if req.get_str("instance") != printer.lookup_object("plus4_handover").instance:
            raise req.error("Print service changed")
        last_remote = printer.get_reactor().monotonic()
        req.send({"accepted": True})

    def remote_start(req):
        # Do not queue a downloaded job behind motion, preparation or a
        # handover. No yield between the final checks and mutex acquisition.
        nonlocal last_remote
        lookup = printer.lookup_object
        device = lookup("plus4_handover")
        now = printer.get_reactor().monotonic()
        stamp = req.get_float("sample")
        action = req.get_str("action")
        name = req.get_str("filename")
        uid = req.get_str("uid")
        expected = (
            ("start-auto" if device.colours.automatic else "start-colour")
            if device.colours
            else "start"
        )
        if (
            mutex.test()
            or action != expected
            or req.get_str("instance") != device.instance
            or not last_remote < stamp <= now
            or now - stamp >= 2
            or uid == "native"
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", uid)
            or not re.fullmatch(r"tmp[a-z0-9_]+\.gcode", name)
            or req.get_client_connection().is_closed()
            or lookup("toolhead").get_status(now)["print_time"] != req.get_float("print_time")
            or lookup("pause_resume").pause_command_sent is not False
            or not idle(printer)
        ):
            raise req.error("Stale or unavailable remote job")
        last_remote = stamp
        device.remote_job = (name, uid)
        if device.colours:
            # Colour handling owns the mutex, inventory and initial loading.
            device.colours.handle(req)
            return
        mutex.lock()
        try:
            lookup("gcode").run_script_from_command("SDCARD_PRINT_FILE FILENAME=" + name)
            req.send({"accepted": action})
        finally:
            mutex.unlock(None, None, None)

    def remote_control(req):
        nonlocal last_remote
        lookup = printer.lookup_object
        device = lookup("plus4_handover")
        sd = lookup("virtual_sdcard")
        now = printer.get_reactor().monotonic()
        stamp = req.get_float("sample")
        action = req.get_str("action")
        commands = {"pause": "PAUSE", "resume": "RESUME", "cancel": "CANCEL_PRINT"}
        if (
            action not in commands
            or req.get_str("instance") != device.instance
            or not last_remote < stamp <= now
            or now - stamp >= 2
            or req.get_client_connection().is_closed()
            or printer.get_state_message()[1] != "ready"
            or sd.current_file is None
            or device.remote_job != (Path(sd.current_file.name).name, req.get_str("uid"))
        ):
            raise req.error("Remote job is not selected")
        last_remote = stamp
        if action == "cancel" and interrupts.stop_wait(req, stamp):
            req.send({"accepted": action})
            return
        colours = device.colours
        if colours and colours.phase != "printing":
            if (
                action != "cancel"
                or colours.phase in ("idle", "fault", "ended")
                or colours.file is not sd.current_file
            ):
                raise req.error("Colour operation in progress")
            # The exchange owns the lock and samples this flag between moves.
            colours.abort = True
            req.send({"accepted": action})
            return
        if mutex.test():
            raise req.error("Printer busy")
        mutex.lock()
        try:
            state = lookup("print_stats").get_status(now)["state"]
            pause = lookup("pause_resume")
            if action == "pause" and (
                state != "printing" or not sd.is_active() or pause.pause_command_sent
            ):
                raise req.error("No running print")
            if action == "resume":
                if (
                    state != "paused"
                    or sd.is_active()
                    or not pause.is_paused
                    or not pause.sd_paused
                    or not pause.pause_command_sent
                    or lookup("gcode_macro M600").get_status(now)["pending"] is not False
                ):
                    raise req.error("Not an ordinary pause")
                if device.slot:
                    guard = lookup("plus4_box_guard").get_status(now)
                    if (
                        guard["state"] != "armed"
                        or guard["latched"] is not False
                        or guard["slot"] != device.slot
                    ):
                        raise req.error("Check the Box locally")
            lookup("gcode").run_script_from_command(commands[action])
            req.send({"accepted": action})
        finally:
            mutex.unlock(None, None, None)

    def frame(gcmd):
        # Record an SD marker only. No I/O, motion, or wait in Klippy.
        sd = printer.lookup_object("virtual_sdcard")
        if gcmd.get_command_parameters() or not sd.is_cmd_from_sd() or sd.current_file is None:
            raise gcmd.error("Expected bare TIMELAPSE_TAKE_FRAME in an SD job")
        state = printer.lookup_object("plus4_handover").timelapse
        filename = Path(sd.current_file.name).name
        count = state["frame"] if state["filename"] == filename else 0
        state.update(filename=filename, frame=count + 1)

    printer.lookup_object("gcode").register_command("TIMELAPSE_TAKE_FRAME", frame)
    printer.lookup_object("webhooks").register_endpoint("plus4/ownership", ownership)
    printer.lookup_object("webhooks").register_endpoint("plus4/restart", restart)
    printer.lookup_object("webhooks").register_endpoint(
        "plus4/panel_restart", lambda req: restart(req, from_panel=True)
    )
    printer.lookup_object("webhooks").register_endpoint(
        "plus4/hold_power", lambda req: restart(req, power=True)
    )
    printer.lookup_object("webhooks").register_endpoint(
        "plus4/panel_hold", lambda req: restart(req, power=True, from_panel=True)
    )
    printer.lookup_object("webhooks").register_endpoint("plus4/reject_power", reject_power)
    printer.lookup_object("webhooks").register_endpoint("plus4/restart_status", restart_status)
    manual = Manual(printer)
    printer.lookup_object("webhooks").register_endpoint("plus4/manual", manual.handle)
    printer.lookup_object("webhooks").register_endpoint("plus4/panel_manual", manual.panel)
    printer.lookup_object("webhooks").register_endpoint("plus4/clear_finished", clear_finished)
    printer.lookup_object("webhooks").register_endpoint("plus4/chime", chime)
    printer.lookup_object("webhooks").register_endpoint("plus4/emergency_stop", emergency_stop)
    printer.lookup_object("webhooks").register_endpoint("plus4/remote_start", remote_start)
    printer.lookup_object("webhooks").register_endpoint("plus4/remote_control", remote_control)
    printer.lookup_object("webhooks").register_endpoint("plus4/remote_barrier", remote_barrier)
    printer.lookup_object("webhooks").register_endpoint("plus4/prepare", preparation.handle)
    printer.lookup_object("webhooks").register_endpoint("plus4/interrupt", interrupts.handle)
    printer.lookup_object("webhooks").register_endpoint(
        "plus4/panel_interrupt", interrupts.panel_interrupt
    )
