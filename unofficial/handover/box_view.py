"""Client-only 2.1.3 Box views. Never supply these objects to Klippy."""

import json
import math
import os
import re
import shlex
import stat
import threading
import time
import uuid

if __package__:
    from .job_library import Assignment, Failure
else:
    from job_library import Assignment, Failure


FILE = "filament-0.4.json"
RELOAD = "SET_ENABLE_AUTO_RELOAD"
READERS = {"SET_ENABLE_RFID_READ": "insert", "SET_ENABLE_INIT_READ_RFID": "boot"}
COMMAND = "UPDATE_FILAMENT_INFORMATION"
ENDPOINT = "multi_color_controller/set_filament_info"
MONITOR = "plus4_box box1"
STEPPERS = tuple(f"box_stepper slot{i}" for i in range(4))
OBJECTS = ("box_extras", "multi_color_controller", *STEPPERS)
CORE = {
    "filament_vendor",
    "filament_id",
    "type",
    "nozzle_temperature",
    "box_temperature_range_high",
    "box_temperature_range_low",
}
SCALARS = {"filament_is_support", "chamber_temperatures"}
LENGTHS = {
    "box_temperature_range_high": 1,
    "box_temperature_range_low": 1,
    "filament_dev_ams_drying_ams_limitations": 2,
    "filament_dev_ams_drying_temperature": 4,
    "filament_dev_ams_drying_time": 4,
    "filament_dev_drying_softening_temperature": 1,
    "filament_dev_ams_drying_heat_distortion_temperature": 1,
    "filament_dev_drying_cooling_temperature": 1,
    "filament_dev_chamber_drying_bed_temperature": 1,
    "filament_dev_chamber_drying_time": 1,
}


def require(ok):
    if not ok:
        raise ValueError("Invalid material preset")


def unique(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def validate(name, row):
    require(isinstance(row, dict) and CORE <= row.keys() <= CORE | SCALARS | set(LENGTHS))
    for text in (name, row["type"], row["filament_vendor"]):
        require(
            isinstance(text, str)
            and text == text.strip()
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 .+_/-]{0,95}", text)
        )
    require(name.startswith(row["filament_vendor"] + " "))
    code = row["filament_id"]
    require(isinstance(code, str) and re.fullmatch("[A-Z0-9]{5}", code))
    temps = row["nozzle_temperature"]
    require(
        isinstance(temps, list)
        and len(temps) == 2
        and all(type(t) is int for t in temps)
        and 0 <= temps[0] <= temps[1] <= 999
    )
    for key in SCALARS & row.keys():
        require(isinstance(row[key], str) and re.fullmatch("[0-9]{1,3}", row[key]))
    for key in LENGTHS.keys() & row.keys():
        values = row[key]
        require(
            isinstance(values, list)
            and len(values) == LENGTHS[key]
            and all(
                isinstance(v, str) and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", v)
                for v in values
            )
        )
    require(int(row["box_temperature_range_low"][0]) <= int(row["box_temperature_range_high"][0]))


class Presets:
    def __init__(self, path):
        try:
            flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as source:
                require(stat.S_ISREG(os.fstat(source.fileno()).st_mode))
                raw = source.read(262145)
            require(len(raw) <= 262144)
            rows = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
            require(isinstance(rows, dict) and 1 <= len(rows) <= 256)
            for name, row in rows.items():
                validate(name, row)
            require(len({row["filament_id"] for row in rows.values()}) == len(rows))
        except (OSError, ValueError, RecursionError):
            raise ValueError("Invalid filament presets") from None
        self.rows = rows
        self.data = json.dumps(rows, ensure_ascii=True).encode("ascii")
        self.item = {
            "path": FILE,
            "size": len(self.data),
            "modified": time.time(),
            "permissions": "r",
        }

    def parse(self, script):
        if not script.isprintable() or len(script) > 320:
            raise Failure(400, "Expected one material command")
        words = shlex.split(script)
        args = {}
        for field in words[1:]:
            key, sep, value = field.partition("=")
            if not sep or key.lower() in args:
                raise Failure(400, "Invalid material field")
            args[key.lower()] = value
        if not words or words[0].upper() != COMMAND:
            raise Failure(400, "Expected one material command")
        return self.resolve(args)

    def resolve(self, args):
        if (
            not isinstance(args, dict)
            or set(args) != {"slot", "color", "vendor", "filament"}
            or type(args["slot"]) not in (str, int)
            or str(args["slot"]) not in ("0", "1", "2", "3", "16")
            or not all(isinstance(args[k], str) for k in ("vendor", "filament", "color"))
            or not re.fullmatch("#?[A-Fa-f0-9]{6}", args["color"])
        ):
            raise Failure(400, "Invalid material label")
        vendor = args["vendor"]
        name = args["filament"]
        if not name.startswith(vendor + " "):
            name = vendor + " " + name
        row = self.rows.get(name)
        if not row or vendor != row["filament_vendor"]:
            raise Failure(400, "Unknown material")
        return int(args["slot"]), {
            "filament_id": row["filament_id"],
            "filament_str": name,
            "filament_type": row["type"],
            "vendor_str": vendor,
            "color_rgb_str": ["#" + args["color"][-6:].upper()],
            "min_temp": row["nozzle_temperature"][0],
            "max_temp": row["nozzle_temperature"][1],
            "box_min_temp": int(row["box_temperature_range_low"][0]),
            "box_max_temp": int(row["box_temperature_range_high"][0]),
        }


def online(box):
    lanes = box.get("present")
    counters = box.get("lane_changes")
    return (
        box.get("online") is True
        and type(box.get("path_occupied")) is bool
        and isinstance(lanes, list)
        and isinstance(counters, list)
        and len(lanes) == len(counters) == 4
        and all(type(x) is bool for x in lanes)
        and all(type(n) is int and n >= 0 for n in (*counters, box.get("motion_edges")))
    )


def inlet(status):
    switch = status.get("filament_switch_sensor filament", {})
    value = switch.get("filament_detected")
    return value if switch.get("enabled") is True and type(value) is bool else None


def reload_setting(status):
    colour = status["plus4_handover"].get("colour") or {}
    return colour.get("auto_reload") if colour.get("automatic") is True else None


def busy(service):
    return (
        service.get("preparation", {}).get("phase") in ("running", "dispatching")
        or (service.get("feed") or {}).get("phase") not in (None, "idle", "confirmed")
        or (service.get("colour") or {}).get("phase") not in (None, "idle", "ended", "printing")
    )


def reading_lane(status, box):
    service = status["plus4_handover"]
    reading = (service.get("box_activity") or {}).get("reading")
    guard = status.get("plus4_box_guard", {})
    if not box or not isinstance(reading, dict):
        return None
    lane, counter = reading.get("lane"), reading.get("counter")
    if (
        type(lane) is int
        and 0 <= lane < 4
        and type(counter) is int
        and box["lane_changes"][lane] == counter
        and box["present"][lane]
        and not box["path_occupied"]
        and inlet(status) is False
        and guard.get("state") == "disarmed"
        and guard.get("latched") is False
        and (service.get("colour") or {}).get("phase") in (None, "idle", "ended", "box_insert_wait")
        and (service.get("feed") or {}).get("phase") in (None, "idle")
    ):
        return lane
    return None


def unexpected_release(service, guard):
    # The native guard stays latched between releasing the old path and
    # disarming it or arming its replacement. Only the controller can
    # decide that the transfer succeeded. This affects the display only.
    if guard.get("latched") is not True:
        return False
    slot = service.get("slot")
    if slot not in ("slot0", "slot1", "slot2", "slot3") or guard.get("lost_slot") != slot:
        return True
    phase = (service.get("colour") or {}).get("phase")
    reason = guard.get("reason")
    if phase in ("unloading", "loading", "stabilizing", "check_load"):
        return reason not in ("filament", "path", "changed")
    if phase in ("runout_wait", "parking", "draining", "cleared"):
        return reason != "changed"
    if phase in (
        "box_withdraw",
        "box_clear",
        "box_return",
        "box_done",
        "end_withdrawing",
        "end_clear",
        "end_return",
    ):
        return reason != "filament"
    return True


def studio_activity(status, box, reading):
    """QIDIStudio's per-Box status. Only classify actual lane drive phases."""
    service = status["plus4_handover"]
    phase = (service.get("colour") or {}).get("phase")
    feed = (service.get("feed") or {}).get("phase")
    guard = status.get("plus4_box_guard", {})
    if not box or "fault" in (phase, feed) or unexpected_release(service, guard):
        return 0, 1
    if feed in ("to_path", "to_inlet") or phase in (
        "loading",
        "initial_feed",
        "box_feed",
        "box_insert",
    ):
        return 1, 0
    if phase in ("unloading", "end_withdrawing", "box_withdraw", "box_insert_back", "box_eject"):
        return 2, 0
    return (3 if reading is not None else 0), 0


def empty_material():
    return {
        "filament_id": "",
        "filament_str": "",
        "filament_type": "",
        "vendor_str": "",
        "min_temp": 0,
        "max_temp": 0,
        "box_min_temp": 0,
        "box_max_temp": 0,
        "color_rgb_str": [],
        "filament_per": None,
    }


def clear_external():
    # QIDIStudio ignores missing fields and empty colour arrays on updates.
    return dict(empty_material(), color_rgb_str=[""])


def climate_values(climate):
    temp = climate.get("temperature")
    humidity = climate.get("humidity")
    # Pinned aht10.py resets both fields to zero on a failed read.
    if (
        type(temp) in (int, float)
        and math.isfinite(temp)
        and type(humidity) in (int, float)
        and 0 <= humidity <= 100
        and (temp, humidity) != (0, 0)
    ):
        return {"temperature": temp, "humidity": humidity}
    return {}


def record(index, box, labels, climate):
    connected = bool(box)
    result = {
        "is_online": int(connected),
        "slots": [],
        "filament_info": [],
        "hall_pulses": box.get("motion_edges"),
        "aht20_temp": None,
        "aht20_humidity": None,
        # Live heater telemetry is unavailable. The fixed legacy counters
        # below belong only to the Box V1 client schema, never the guard.
        "box_target_temp": None,
        "dry_state": None,
        "end_time": None,
        "limit_load_change_count": [0] * 4,
        "limit_4in1_change_count": [0] * 4,
        # The spelling is part of the BoxExtras wire format.
        "test_date": {
            "box_instert_state": "0000",
            "filament_instert_state": "0000",
            "box_instert_change_count": "00,00,00,00",
            "filament_instert_change_count": "00,00,00,00",
        },
    }
    values = climate_values(climate) if connected else {}
    if values:
        result["aht20_temp"] = values["temperature"]
        result["aht20_humidity"] = int(values["humidity"])
    for lane in range(4):
        result[f"box_inserted_{lane}"] = int(box["present"][lane]) if connected else None
        # V1 populates box_inserted from the lane switch. Its legacy
        # filament_inserted value is independent of the shared path.
        result[f"filament_inserted_{lane}"] = 0
        slot = 4 * index + lane
        shared = {"index": slot, "info_from_rfid": 0, "read_rfid_state": 0}
        info = dict(shared, **empty_material())
        rgb = None
        if connected and lane in labels:
            info.update(labels[lane][1])
            shared["info_from_rfid"] = info["info_from_rfid"]
            rgb = int(info["color_rgb_str"][0][1:], 16)
        # Stock numeric defaults are placeholders. Labels and temperatures
        # come from filament_info, never from these compatibility values.
        result["slots"].append(dict(shared, color_rgb=rgb, vendor=1, type=1, temp=1))
        result["filament_info"].append(info)
    return result


def refill_groups(boxes):
    """Group current display labels only. Never infer a spare from an unknown spool."""
    groups = {}
    for number, box in enumerate(boxes, 1):
        if not box["is_online"]:
            continue
        for lane, info in enumerate(box["filament_info"]):
            name, colors = info["filament_str"], info["color_rgb_str"]
            if not box[f"box_inserted_{lane}"] or not name or not colors:
                continue
            key = name, tuple(colors)
            groups.setdefault(key, []).append(str(number) + "ABCD"[lane])
    # Walking physical lanes in order also orders groups by their first slot.
    return [
        {"type": name, "color": colors[0] if len(colors) == 1 else list(colors), "slot": slots}
        for (name, colors), slots in groups.items()
        if len(slots) >= 2
    ]


def flatten(extras, count):
    """Project the V1 client schema from our fixed, bounded Box records."""
    result = {"identity": "box_v1", "box_count": count}

    def emit(prefix, value):
        if isinstance(value, dict):
            for field, item in value.items():
                key = f"{prefix}_{field}"
                if field == "color_rgb_str":
                    # Clear a previously displayed colour in QIDIStudio
                    # without changing the nested BoxExtras representation.
                    result[key] = item or [""]
                else:
                    emit(key, item)
        elif isinstance(value, list):
            for lane, item in enumerate(value):
                emit(f"{prefix}_{lane}", item)
        else:
            result[prefix] = value

    for key, value in extras.items():
        if key == "boxes":
            for i, box in enumerate(value):
                emit(f"box{i}", box)
        elif key == "buffer":
            emit(key, value)
        else:
            result[key] = value
    return result


class BoxView:
    """Remember human labels only for the current service and unchanged lane counters."""

    def __init__(self, path=None):
        self.presets = Presets(path) if path else None
        self.lock = threading.Lock()
        self.labels = {}
        self.catalog = None
        self.applied = {}
        self.external = None
        self.last_load = None
        self.last = -1
        self.seen = False

    def panel_labels(self, *, include_external=False):
        with self.lock:
            labels = {
                str(lane): [counter, info["filament_type"], info["color_rgb_str"][0]]
                for lane, (counter, info) in self.labels.items()
            }

            if include_external and self.external:
                labels["16"] = [
                    self.external_revision,
                    self.external["filament_type"],
                    self.external["color_rgb_str"][0],
                ]
            return labels

    def tag_label(self, catalog, lane, sample):
        # The retained Box protocol returns two indices. Vendor 1 is a
        # catalogue convention, not proof of the spool's manufacturer.
        try:
            material, colour = sample["material"], sample["color"]
            if (
                type(material) is not int
                or type(colour) is not int
                or not 1 <= material <= 99
                or not 1 <= colour <= 24
            ):
                raise ValueError
            key = str(material)
            vendor = catalog["vendor_list"]["1"]
            name = catalog["filament"][key]
            if not name.startswith(vendor + " "):
                name = vendor + " " + name
            preset = self.presets.rows.get(name) if self.presets else None
            return lane, {
                "info_from_rfid": 1,
                "filament_id": preset["filament_id"]
                if preset and preset["filament_vendor"] == vendor
                else "",
                "filament_str": name,
                "vendor_str": vendor,
                "filament_type": catalog["type"][key],
                "color_rgb_str": [catalog["colordict"][str(colour)].upper()],
                **{
                    field: catalog[field][key]
                    for field in ("min_temp", "max_temp", "box_min_temp", "box_max_temp")
                },
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise Failure(409, "Unknown spool tag or catalogue entry") from exc

    def forget_tag(self, lane):
        with self.lock:
            if lane in self.labels and self.labels[lane][1].get("info_from_rfid"):
                del self.labels[lane]

    def observe(self, report, material=None, *, monitor=False, tag=None, studio=False):
        status = report["status"]
        service = status["plus4_handover"]
        box = status.get(MONITOR, {})
        guard = status.get("plus4_box_guard", {})
        with self.lock:
            if report["eventtime"] < self.last:
                if monitor:
                    return None
                raise Failure(409, "Box sample superseded")
            self.last = report["eventtime"]
            self.seen = self.seen or bool(box)
            ready = status["webhooks"]["state"] == "ready"
            external = (
                self.presets is not None
                and "slot" in service
                and service["slot"] is None
                and service.get("colour") is None
            )
            # External profiles can retain a passive Box monitor. Its
            # shared path must be known clear before attributing the inlet.
            supplied = (
                ready
                and external
                and inlet(status) is True
                and (not self.seen or online(box) and box["path_occupied"] is False)
            )
            if not supplied:
                self.external = None
            if not ready or not online(box):
                self.labels.clear()
                self.last_load = None
                box = {}
            else:
                for lane, (counter, _) in list(self.labels.items()):
                    if not box["present"][lane] or box["lane_changes"][lane] != counter:
                        del self.labels[lane]
            if self.catalog and box:
                for key, reading in service.get("reader_labels", {}).items():
                    if key not in ("0", "1", "2", "3") or not isinstance(reading, dict):
                        continue
                    lane = int(key)
                    counter = box["lane_changes"][lane]
                    if (
                        not box["present"][lane]
                        or reading.get("counter") != counter
                        or self.applied.get(lane) == counter
                    ):
                        continue
                    self.applied[lane] = counter
                    if lane not in self.labels:
                        try:
                            _, info = self.tag_label(self.catalog.public, lane, reading)
                        except Failure:
                            continue
                        self.labels[lane] = (counter, info)
            if monitor:
                return None
            if material is not None or tag is not None:
                if tag is not None:
                    lane, info = self.tag_label(*tag)
                elif not self.presets:
                    raise Failure(409, "Load material presets first")
                elif isinstance(material, str):
                    lane, info = self.presets.parse(material)
                else:
                    lane, info = self.presets.resolve(material)
                sd = status.get("virtual_sdcard", {})
                if (
                    not ready
                    or busy(service)
                    or status["print_stats"]["state"] not in ("standby", "cancelled", "complete")
                    or status.get("idle_timeout", {}).get("state") not in ("Idle", "Ready")
                    or status.get("pause_resume", {}).get("is_paused") is not False
                    or sd.get("is_active") is not False
                    or sd.get("file_path", True) is not None
                ):
                    raise Failure(409, "Expected a stationary printer with no job selected")
                if lane == 16:
                    if not supplied:
                        raise Failure(409, "Check external spool and inlet switch")
                    self.external_revision = uuid.uuid4().hex
                    self.external = dict(info, filament_per=None)
                    return None
                if (
                    not box
                    or not box["present"][lane]
                    or box["path_occupied"]
                    or inlet(status) is not False
                    or service.get("slot") not in ("slot0", "slot1", "slot2", "slot3")
                    or guard.get("state") != "disarmed"
                    or guard.get("latched") is not False
                ):
                    raise Failure(409, "Check stationary Box, spool and clear path")
                self.labels[lane] = (box["lane_changes"][lane], info)
                return None
            if external:
                return self.project(status, box, None, external=True, studio=studio)
            if not self.seen:
                return {}
            slot = guard.get("slot")
            loaded = None
            phase = (service.get("colour") or {}).get("phase") or ""
            if (
                box
                and phase != "fault"
                and not phase.startswith("box_")
                and guard.get("state") == "armed"
                and guard.get("latched") is False
                and slot in ("slot0", "slot1", "slot2", "slot3")
                and box["present"][int(slot[-1])]
                and box["path_occupied"]
                and inlet(status) is True
            ):
                loaded = self.last_load = slot
            return self.project(status, box, loaded, studio=studio)

    def project(self, status, box, loaded, *, external=False, studio=False):
        service = status["plus4_handover"]
        moving = int(busy(service))
        detected = inlet(status)
        operating = (service.get("colour") or {}).get("operation_slot")
        if (service.get("feed") or {}).get("phase") in ("to_path", "to_inlet"):
            operating = service.get("slot")
        if not moving or not box or operating not in ("slot0", "slot1", "slot2", "slot3"):
            operating = "slot16"
        operation = {"active_slot": operating, "box_button_state": moving, "operate_state": moving}
        controller = {
            "task": {},
            "operation": operation,
            "extra": {},
            "filament_dry_extra": {},
            "box_warning_info": [],
            "box": {},
            "box_count": int(bool(box)),
            "enable_box": int(bool(service.get("slot"))),
            "extruder_limit_state": detected,
            "auto_init_detect": int((service.get("reader_settings") or {}).get("boot") is True),
            "auto_read_rfid": int((service.get("reader_settings") or {}).get("insert") is True),
            "auto_reload_detect": int(reload_setting(status) is True),
            "load_retry_num": 0,
        }
        if external:
            controller["extra"] = {
                "identity": "external",
                "filament_info": self.external or clear_external(),
            }
            if not self.seen:
                return {"multi_color_controller": controller}
        boxes = [record(0, box, self.labels, status.get("aht10 box1", {}))]
        reading = reading_lane(status, box)
        if reading is not None:
            for group in ("slots", "filament_info"):
                boxes[0][group][reading]["read_rfid_state"] = 1
        # Only explicit, consistent timer readings can replace unknown
        # dryer fields. An ordinary climate sample never implies drying.
        drying = (service.get("box_activity") or {}).get("drying")
        if box and isinstance(drying, dict):
            active, target, minutes = (
                drying.get(k) for k in ("dry_state", "box_target_temp", "end_time")
            )
            if all(type(n) is int for n in (active, target, minutes)) and (
                (active, target, minutes) == (0, 0, 0)
                or (active == 1 and 30 <= target <= 50 and 1 <= minutes <= 1440)
            ):
                boxes[0].update(dry_state=active, box_target_temp=target, end_time=minutes)
        boxes.extend(record(i, {}, {}, {}) for i in range(1, 4))
        extras = {
            "boxes": boxes,
            "buffer": {
                "hall0_adc": 0,
                "hall1_adc": 0,
                "photo0": False,
                "photo1": False,
                "version": "",
            },
            "loaded_slot": loaded,
            "last_load_slot": self.last_load,
            "box_button_state": moving,
            "auto_refill": refill_groups(boxes),
            "b_endstop_state": int(not box["path_occupied"]) if box else None,
            "e_endstop_state": int(detected) if detected is not None else None,
        }
        controller["box"] = flatten(extras, controller["box_count"])
        if studio:
            flow, error = studio_activity(status, box, reading)
            # The desktop caches all four entries, including disconnected
            # Boxes. Explicitly reset unused positions on every full sample.
            for i in range(4):
                controller["box"][f"box{i}_flow_state"] = flow if i == 0 else 0
                controller["box"][f"box{i}_error_status"] = error if i == 0 else 0
        view = {"box_extras": extras, "multi_color_controller": controller}
        for lane, key in enumerate(STEPPERS):
            view[key] = {"runout_button": int(not box["present"][lane]) if box else None}
        return view


class FluiddBox:
    """One QIDI Tech dashboard connection, never a Klipper variable store."""

    def __init__(self, server):
        self.server = server
        self.files = {}
        self.shown = None
        self.pending = None

    def describe(self, name, item):
        tools = item.get("box_tools", [])
        if not tools or "uuid" not in item:
            return dict(item, used_extruders=[], preset_colours=[])
        if len(self.files) >= 512 and name not in self.files:
            del self.files[next(iter(self.files))]
        self.files[name] = (item["uuid"], tuple(tools))
        colours = [s.strip() for s in item.get("filament_colour", "").split(";")]
        types = [s.strip() for s in item.get("filament_type", "").split(";")]
        width = max(tools) + 1
        return dict(
            item,
            used_extruders=tools,
            filament_type=";".join((types + [""] * width)[:width]),
            preset_colours=[
                c if re.fullmatch("#[a-fA-F0-9]{6}", c) else ""
                for c in (colours + [""] * width)[:width]
            ],
        )

    def sample(self, report):
        status = report["status"]
        box = status.get(MONITOR, {})
        variables = {"enable_box": 1, "box_count": 0}
        if not online(box) or not self.server.job_mapping:
            return variables, None
        view = self.server.box_view
        with view.lock:
            # Labels are replaced as a unit. Keep the full material identity,
            # even when two presets have the same type and colour.
            labels = view.labels.copy()
        catalog = self.server.catalog.public
        for lane, present in enumerate(box["present"]):
            if not present:
                continue
            label = labels.get(lane)
            if not label or label[0] != box["lane_changes"][lane]:
                return variables, None
            info = label[1]
            vendor = info["vendor_str"]
            rgb = info["color_rgb_str"][0]
            matches = [
                int(k)
                for k, name in catalog["filament"].items()
                if info["filament_str"] in (name, vendor + " " + name)
                and catalog["type"][k] == info["filament_type"]
            ]
            colour = next(
                (int(k) for k, v in catalog["colordict"].items() if v.upper() == rgb.upper()), None
            )
            if len(matches) != 1 or colour is None:
                return variables, None
            variables[f"filament_slot{lane}"] = matches[0]
            variables[f"color_slot{lane}"] = colour
        variables["box_count"] = 1
        if (
            status["print_stats"]["state"] not in ("standby", "complete", "cancelled")
            or status["webhooks"]["state"] != "ready"
            or box["path_occupied"]
            or type(box.get("path_changes")) is not int
        ):
            return variables, None
        return variables, (
            tuple(box["present"]),
            tuple(box["lane_changes"]),
            box["path_changes"],
            box["motion_edges"],
            labels,
        )

    def variables(self, report):
        values, self.shown = self.sample(report)
        return {"variables": values}

    def verify(self, report, expected):
        self.server.box_view.observe(report)
        if not expected or self.sample(report)[1] != expected:
            raise Failure(409, "Check Box labels and filament path")

    def select(self, report, script):
        self.pending = None
        values = [-1] * 16
        if not 0 < len(script) <= 1024:
            raise Failure(400, "Expected a dashboard tool selection")
        for line in script.splitlines():
            match = re.fullmatch(
                "SAVE_VARIABLE VARIABLE=value_t([0-9]|1[0-5]) VALUE=\"'slot([0-3])'\"", line
            )
            if not match or values[int(match[1])] != -1:
                raise Failure(400, "Expected one slot selection per tool")
            values[int(match[1])] = int(match[2])
        expected = self.shown
        self.verify(report, expected)
        assignment = Assignment(report["status"]["plus4_handover"], values)
        if not all(expected[0][lane] for lane in assignment.requested if lane >= 0):
            raise Failure(409, "Selected spool unavailable")
        # The filename arrives in the next RPC. Freeze the revisions the
        # client saw before its choice, even if a file refresh intervenes.
        self.pending = (time.monotonic() + 5, assignment, expected, self.files.copy())

    def start(self, params):
        pending, self.pending = self.pending, None
        if not pending or set(params) != {"filename"} or not isinstance(params["filename"], str):
            raise Failure(409, "Choose Box lanes for this print")
        deadline, assignment, expected, files = pending
        name = params["filename"]
        revision, tools = files.get(name, (None, ()))
        if not revision or tuple(assignment.tools) != tools or time.monotonic() >= deadline:
            raise Failure(409, "Reselect the file and Box lanes")

        def checked():
            self.verify(self.server.snapshot(), expected)

        with self.server.exclusive():
            checked()
            self.server.start(name, revision, assignment=assignment, before_dispatch=checked)
        return "ok"
