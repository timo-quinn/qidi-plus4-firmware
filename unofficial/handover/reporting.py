"""Read-only 2.1.3 reporting for an externally provisioned MQTT transport.

The caller owns authentication, routing records and the mapping of local
states to the service's workState vocabulary. All calls run on one event
loop. No client is created and no account or identity is read from disk.
"""

import json
import math
import re
import time

if __package__:
    from . import box_view
else:
    import box_view

# Only these synthetic objects may carry the nested Box dictionaries.
# They are rebuilt from our bounded sensor view, never copied from Klippy.
BOX_FIELDS = {
    "multi_color_controller": (
        "task",
        "operation",
        "extra",
        "filament_dry_extra",
        "box_warning_info",
        "box",
        "box_count",
        "enable_box",
        "extruder_limit_state",
        "auto_init_detect",
        "auto_read_rfid",
        "auto_reload_detect",
        "load_retry_num",
    ),
    "box_extras": (
        "boxes",
        "buffer",
        "loaded_slot",
        "last_load_slot",
        "box_button_state",
        "auto_refill",
        "b_endstop_state",
        "e_endstop_state",
    ),
    **{key: ("runout_button",) for key in box_view.STEPPERS},
}

# Restrict even an all-fields subscription to public process values.
PUBLIC = {
    **BOX_FIELDS,
    "aht10 box1": ("temperature", "humidity"),
    "print_stats": (
        "state",
        "total_duration",
        "print_duration",
        "filament_used",
        "info",
        "plateindex",
    ),
    "output_pin caselight": ("value",),
    "virtual_sdcard": ("progress", "is_active", "file_position", "file_size"),
    "display_status": ("progress",),
    "gcode_move": ("speed_factor", "extrude_factor"),
    "fan": ("speed",),
    "fan_generic cooling_fan": ("speed",),
    "print_stats_manager": ("main_status", "current_step"),
    "fan_generic auxiliary_cooling_fan": ("speed",),
    "fan_generic chamber_circulation_fan": ("speed",),
    "temperature_fan adaptive_board_fan": ("temperature", "target", "speed"),
    **{
        "temperature_sensor " + name: ("temperature",)
        for name in (
            "chamber_guard",
            "chamber_probe",
            "mainboard_mcu",
            "toolhead_mcu",
            "host",
            "box1",
            "heater_temp_a_box1",
            "heater_temp_b_box1",
        )
    },
    "pause_resume": ("is_paused",),
    "webhooks": ("state",),
    "toolhead": ("position", "homed_axes"),
    "plus4_box_guard": ("slot", "state", "latched", "lost_slot"),
    "plus4_box box1": ("online", "present", "path_occupied", "motion_edges"),
    "filament_switch_sensor filament": ("enabled", "filament_detected"),
    **{
        k: ("temperature", "target", "power")
        for k in ("extruder", "heater_bed", "heater_generic chamber")
    },
}


BOX_SENSORS = (
    "aht10 box1",
    "temperature_sensor box1",
    "temperature_sensor heater_temp_a_box1",
    "temperature_sensor heater_temp_b_box1",
)


def sensor_values(status, name):
    """Only publish native Box readings while their source is available."""
    if status.get("webhooks", {}).get("state") != "ready" or not box_view.online(
        status.get("plus4_box box1", {})
    ):
        return {}
    if name in ("aht10 box1", "temperature_sensor box1"):
        climate = box_view.climate_values(status.get("aht10 box1", {}))
        if name == "aht10 box1" or not climate:
            return climate
    reading = status[name].get("temperature")
    if type(reading) in (float, int) and math.isfinite(reading):
        return {"temperature": reading}
    return {}


def route(prefix, value):
    if not value:
        return ""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("Invalid report destination")
    return prefix + value


def number(params, name, default):
    value = params.get(name, default)
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("Invalid report timing")
    return value


def selection(objects):
    if not isinstance(objects, dict) or not objects:
        raise ValueError("Missing focus objects")
    # 2.1.3 reads objects twice. Older bridge profiles use the map directly.
    if set(objects) == {"objects"}:
        objects = objects["objects"]
        if not isinstance(objects, dict) or not objects:
            raise ValueError("Missing nested focus objects")
    result = {}
    for key, fields in objects.items():
        if fields is None:
            fields = []
        if (
            key not in PUBLIC
            or not isinstance(fields, list)
            or len(fields) > len(PUBLIC[key])
            or any(f not in PUBLIC[key] for f in fields)
        ):
            raise ValueError("Unsupported focus selection")
        result[key] = tuple(fields) or PUBLIC[key]
    return result


class Session:
    def __init__(self, client, *, serial, version, ver, clock=time.time, studio_box_status=False):
        self.client = client
        self.studio_box_status = studio_box_status
        self.identity = {"v": 1, "serialNumber": serial, "version": version, "ver": ver}
        self.clock = clock
        self.reset()

    def reset(self):
        self.up = self.user = ""
        self.last = self.current = self.pending = self.due = self.deadline = None
        self.instance = self.observed = None
        self.box = box_view.BoxView()
        self.subscriptions = set()
        self.token = None
        self.objects = {}
        self.previous = {}

    def publish(self, topic, data, *, qos=0, retain=False):
        result = self.client.publish(
            topic, json.dumps(data, allow_nan=False), qos=qos, retain=retain
        )
        if getattr(result, "rc", 0) != 0:
            raise OSError("MQTT publish rejected")
        return result

    def connect(self, *, shard, user, materials=None):
        self.reset()
        self.up, self.user = route("up/", shard), route("u/", user)
        if materials is not None and self.user:
            self.box = materials
        if self.up:
            self.publish(self.up, {"server": "online"}, retain=True)

    def close(self):
        try:
            if self.up:
                self.publish(self.up, {"server": "offline"}, retain=True)
        finally:
            self.reset()

    def envelope(self, event, data):
        return dict(self.identity, event=event, ts=int(self.clock() * 1000), data=data)

    def changed(self, now, event, state, *, online=True, bound=False, uid="", fail_cause=""):
        """Call on transitions. Repeated triggers restart the quiet second."""
        if event not in ("summary", "jobState", "klipper"):
            raise ValueError("Invalid summary event")
        data = {"online": online, "workState": state}
        if event == "summary":
            data["bind"] = bound
        elif event == "jobState":
            data["job"] = {"uid": uid or "native", "failCause": fail_cause or ""}
        self.current = ((event, state, online, bound if event == "summary" else None), data)
        self.due = now + 1
        self.deadline = None

    def failure(self, now):
        if self.due is not None:
            return
        if self.deadline is None:
            self.deadline = now + 300
        if now < self.deadline:
            self.due = now + 5
        else:
            self.deadline = None

    def poll(self, now):
        """Nonblocking PUBACK and summary timer. Time is monotonic seconds."""
        if self.pending:
            result, key, expires = self.pending
            try:
                if result.is_published():
                    self.last = key
                    self.deadline = None
                elif now < expires:
                    return
                else:
                    self.failure(now)
            except (OSError, ValueError, RuntimeError):
                self.failure(now)
            self.pending = None
        if self.due is None or now < self.due:
            return
        self.due = None
        key, data = self.current
        if not self.up or key == self.last:
            return
        try:
            result = self.publish(self.up, self.envelope(key[0], data), qos=1)
            self.pending = (result, key, now + 5)
        except (OSError, ValueError, RuntimeError):
            self.failure(now)

    def observe(self, now, sample, mapping, *, bound):
        """Drive one tick from a commissioned Klippy objects/query result."""
        status = sample["status"]
        instance = status.get("plus4_handover", {}).get("instance")
        if not instance or self.instance not in (None, instance):
            self.reset()
            raise ValueError("Print service changed. Reconnect reporting.")
        self.instance = instance
        stats = status.get("print_stats", {})
        state = status["webhooks"]["state"]
        if state == "ready":
            state = stats.get("state", "standby")
        if state not in mapping:
            self.reset()
            raise ValueError("Missing work state mapping")
        event, work = mapping[state]
        transition = (event, work, bound, stats.get("uid"), stats.get("failCause"))
        if transition != self.observed:
            self.changed(
                now,
                event,
                work,
                bound=bound,
                uid=stats.get("uid"),
                fail_cause=stats.get("failCause"),
            )
            self.observed = transition
        self.poll(now)
        return self.report(self.token, now, sample)

    def focus(self, action, params):
        if not isinstance(params, dict):
            raise TypeError("Invalid focus request")
        now_ms = int(self.clock() * 1000)
        if action == "focus.start":
            objects = selection(params.get("objects"))
            expires = number(params, "expireAt", 0)
            interval = number(params, "intervalMs", 0)
            period = number(params, "fullSyncIntervalSec", 0)
            if expires <= now_ms:
                raise ValueError("Expired focus subscription")
            self.token = object()
            self.expires, self.interval, self.period = expires, interval / 1000, period
            self.objects = objects
            self.previous = {}
            self.full = True
            self.last_report = self.last_full = None
        elif self.token is None or self.expires <= now_ms:
            return None
        elif action == "focus.full":
            self.full = True
        elif action == "focus.renew":
            expires = number(params, "expireAt", self.expires)
            interval = number(params, "intervalMs", round(self.interval * 1000))
            period = number(params, "fullSyncIntervalSec", self.period)
            self.expires, self.interval, self.period = expires, interval / 1000, period
        else:
            raise ValueError("Unsupported focus action")
        return self.token

    def project_box(self, sample):
        status = sample["status"]
        service = status.get("plus4_handover", {})
        if "webhooks" not in status or not service.get("instance"):
            return {}
        activity = service.get("box_activity") or {}
        inputs = {
            "slot": service.get("slot"),
            "box_activity": {"drying": activity.get("drying"), "reading": activity.get("reading")},
            "colour": activity.get("colour"),
            "reader_settings": activity.get("reader_settings"),
            "feed": activity.get("feed"),
            "preparation": activity.get("preparation", {}),
        }
        return self.box.observe(
            dict(sample, status=dict(status, plus4_handover=inputs)), studio=self.studio_box_status
        )

    def snapshot(self, sample, objects):
        """Limit both subscription updates and one-off reads to public fields."""
        derived = self.project_box(sample) if objects.keys() & BOX_FIELDS.keys() else {}
        status = sample["status"]
        if not status.get("display_status") and "virtual_sdcard" in status:
            progress = status["virtual_sdcard"].get("progress", 0)
            status = dict(status, display_status={"progress": progress})
        current = {}
        for name, fields in objects.items():
            source = derived if name in BOX_FIELDS else status
            values = source.get(name, {})
            chosen = {k: values[k] for k in fields if k in values}
            if name in BOX_SENSORS and name in status:
                readings = sensor_values(status, name)
                chosen = {k: readings.get(k) for k in fields}
            if name == "print_stats" and "info" in chosen:
                info = chosen.pop("info")
                if isinstance(info, dict):
                    chosen["info"] = {
                        k: info[k]
                        for k in ("total_layer", "current_layer")
                        if k in info and (info[k] is None or type(info[k]) is int)
                    }
            if chosen:
                current[name] = chosen
        return current

    def register(self, identity, objects):
        # The stock subscription ID handshake and focus feed are separate.
        if objects == {}:
            self.subscriptions.discard(identity)
        else:
            selection(objects)
            if identity not in self.subscriptions and len(self.subscriptions) >= 32:
                raise ValueError("Too many subscriptions")
            self.subscriptions.add(identity)
        return {"status": "ok"}

    def report(self, token, now, sample):
        """Publish only the latest authorised selection, including on a quiet printer."""
        if token is None or token is not self.token or not self.user:
            return False
        if self.clock() * 1000 >= self.expires:
            self.token = None
            self.objects = {}
            self.previous = {}
            return False
        if not self.full and now - self.last_report < self.interval:
            return False
        full = self.full or (self.period and now - self.last_full >= self.period)
        try:
            current = self.snapshot(sample, self.objects)
        except box_view.Failure as exc:
            # The HTTP monitor can see a newer lane change while this query
            # is in flight. Retry with a fresh sample, preserving full sync.
            if exc.status == 409:
                return False
            raise
        # Disappearing objects need a clearing delta too. Keep the nulls
        # for full resync without inventing devices in one-off discovery.
        for name in BOX_SENSORS:
            if name in self.previous and name not in current:
                current[name] = dict.fromkeys(self.previous[name])
        status = {}
        for name, values in current.items():
            old = self.previous.get(name, {})
            changed = {k: v for k, v in values.items() if full or k not in old or old[k] != v}
            if changed:
                status[name] = changed
        if not status:
            return False
        data = {"eventtime": sample["eventtime"], "status": status}
        self.publish(self.user, self.envelope("printer_subscribe_status", data))
        self.previous = current
        self.last_report = now
        if full:
            self.last_full = now
            self.full = False
        return True
