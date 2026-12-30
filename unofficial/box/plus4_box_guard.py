"""Optional supervised Box runout pause for pinned Klipper virtual SD jobs."""

from __future__ import annotations

import logging
import re

LOGGER = logging.getLogger(__name__)


class BoxGuard:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.timer = None
        self._clear()
        self.printer.register_event_handler("klippy:connect", self.connect)
        self.printer.register_event_handler("klippy:ready", self.ready)
        self.printer.register_event_handler("klippy:shutdown", self.stop)
        self.printer.register_event_handler("klippy:disconnect", self.stop)
        for command, callback in (
            ("ARM", self.arm),
            ("DISARM", self.disarm),
            ("GUARD_CHECK", self.check),
            ("GUARD_STATUS", self.status),
        ):
            self.gcode.register_command("PLUS_FOUR_BOX_" + command, callback, desc=callback.__doc__)

    def connect(self):
        # All sections have loaded, irrespective of the order of includes.
        lookup = self.printer.lookup_object
        self.stats = lookup("print_stats")
        self.pause = lookup("pause_resume")
        self.sd = lookup("virtual_sdcard")
        self.switch = lookup("filament_switch_sensor filament")
        self.idle = lookup("idle_timeout")
        boxes = dict(self.printer.lookup_objects("plus4_box"))
        names = [f"plus4_box box{i + 1}" for i in range(len(boxes))]
        if not 1 <= len(names) <= 4 or set(boxes) != set(names):
            raise self.printer.config_error(
                "Box guard requires consecutive Boxes starting with box1"
            )
        self.boxes = [boxes[name] for name in names]

    def _clear(self):
        self.slot = self.lost_slot = self.token = self.reason = None
        self.deferred_pause = None
        self.pause_requested = False
        self.signature = self.last = self.stable_since = None
        self.epoch = object()

    def ready(self):
        self._clear()
        self.timer = self.reactor.register_timer(self.poll, self.reactor.NOW)

    def stop(self):
        if self.timer is not None:
            self.reactor.unregister_timer(self.timer)
            self.timer = None
        self._clear()

    def _mode(self, now):
        job = self.stats.get_status(now).get("state")
        paused = self.pause.get_status(now).get("is_paused")
        active = self.sd.is_active()
        sent = self.pause.pause_command_sent
        if active is True and paused is False and sent is False:
            if job == "printing":
                return "printing"
            # RESUME_BASE activates the SD worker before it updates print_stats.
            if job == "paused" and self.pause.sd_paused is False:
                return "resuming"
        if active is False and self.idle.get_status(now).get("state") in ("Ready", "Idle"):
            if job in ("standby", "complete", "cancelled") and paused is False and sent is False:
                return "idle"
            if job == "paused" and paused is True and sent is True and self.pause.sd_paused is True:
                return "paused"
        return "busy"

    def _read(self, now):
        """Require one path and an enabled, occupied printer switch. Never infer the lane."""
        switch = self.switch.get_status(now)
        if switch.get("enabled") is not True or switch.get("filament_detected") is not True:
            raise ValueError("filament")
        present, paths, changes, inputs = {}, [], [], []
        for i, box in enumerate(self.boxes):
            data = box.get_status(now)
            path = data["path_occupied"]
            lanes, counters = data.get("present"), data.get("lane_changes")
            if (
                data.get("online") is not True
                or type(path) is not bool
                or data.get("motion_mode") != "polling"
                or data.get("auto_insert") is not False
                or not isinstance(lanes, list)
                or len(lanes) != 4
                or any(type(bit) is not bool for bit in lanes)
                or not isinstance(counters, list)
                or len(counters) != 4
                or any(
                    type(value) is not int or value < 0
                    for value in (*counters, data.get("path_changes"), data.get("motion_edges"))
                )
            ):
                raise ValueError("offline")
            if path:
                paths.append(i)
            changes.append(data["path_changes"])
            inputs.append((tuple(counters), data["motion_edges"]))
            for lane in range(4):
                if lanes[lane]:
                    present[f"slot{4 * i + lane}"] = counters[lane]
        if len(paths) != 1:
            raise ValueError("path")
        # A path or lane released and reoccupied between polls changes its counter.
        tokens = {
            slot: (counter, tuple(changes))
            for slot, counter in present.items()
            if int(slot[4:]) // 4 == paths[0]
        }
        return tokens, (present, paths, changes, inputs)

    def _refresh(self, now):
        mode = self._mode(now)
        gap = self.last is not None and not 0 <= now - self.last <= 1
        self.last = now
        try:
            tokens, sample = self._read(now)
            fault = None
        except ValueError as exc:
            tokens, sample, fault = {}, None, str(exc)
        signature = (mode, sample)
        if signature != self.signature or gap:
            self.signature, self.stable_since = signature, now
        if self.slot and (gap or tokens.get(self.slot) != self.token):
            self.reason = "gap" if gap else fault or "changed"
            # Retain the recovery constraint without reporting an active spool.
            self.lost_slot = self.slot
            self.slot = self.token = None
            if mode in ("printing", "resuming") and self.stats.print_start_time is not None:
                self.deferred_pause = self.epoch, self.stats.print_start_time
        if self.deferred_pause is not None:
            epoch, job = self.deferred_pause
            # Keep the request only during this job's uninterrupted resume.
            if epoch is not self.epoch or job != self.stats.print_start_time:
                self.deferred_pause = None
            elif mode != "resuming":
                self.deferred_pause = None
                if mode == "printing":
                    self.reactor.register_callback(lambda _time: self._pause(epoch, job))
        return mode, tokens

    def poll(self, eventtime):
        if self.timer is None:
            return self.reactor.NEVER
        # Klipper reuses an eventtime across callbacks. A command may already
        # have checked the sensors at a slightly later monotonic timestamp.
        self._refresh(self.reactor.monotonic())
        return eventtime + 0.2

    def _pause(self, epoch, job):
        # Wait for the current G-code to finish. Recheck the exact job, lifecycle
        # and Klipper's native pending-pause flag after acquiring the mutex.
        with self.gcode.get_mutex():
            if (
                epoch is not self.epoch
                or self.printer.is_shutdown()
                or self.stats.print_start_time != job
                or self.pause_requested
                or self._mode(self.reactor.monotonic()) != "printing"
            ):
                return
            self.pause_requested = True
            try:
                # Use the pinned native implementation, never a custom PAUSE macro.
                self.pause.cmd_PAUSE(self.gcode.create_gcode_command("PAUSE", "PAUSE", {}))
            except Exception:
                LOGGER.exception("Box guard native pause failed")
                if self.epoch is epoch:
                    self.reason = "pause_failed"

    def arm(self, gcmd):
        """Confirm a manually loaded lane. Does not move or resume."""
        slot = gcmd.get("SLOT")
        if (
            set(gcmd.get_command_parameters()) != {"SLOT", "CONFIRM"}
            or not re.fullmatch(r"slot(?:[0-9]|1[0-5])", slot)
            or gcmd.get("CONFIRM") != "LOADED"
        ):
            raise gcmd.error("Expected SLOT=slot0 through slot15 and CONFIRM=LOADED")
        now = self.reactor.monotonic()
        mode, tokens = self._refresh(now)
        replacement = mode == "paused" and self.reason is not None
        if self.sd.is_cmd_from_sd() or self.slot or (mode != "idle" and not replacement):
            raise gcmd.error("Arm manually while idle or after a latched pause")
        if slot not in tokens or now - self.stable_since < 2:
            raise gcmd.error("Verify the lane, path and printer switch for two stable seconds")
        tools = self.printer.lookup_object("plus4_tools", None)
        if tools is not None:
            tools.validate_arm(gcmd, slot, tokens[slot][1], replacement=replacement)
        self._clear()
        self.slot, self.token = slot, tokens[slot]
        self.last = now
        self.status(gcmd)

    def disarm(self, gcmd):
        """Clear Box supervision manually after the job ends."""
        if (
            gcmd.get_command_parameters()
            or self.sd.is_cmd_from_sd()
            or self._mode(self.reactor.monotonic()) != "idle"
        ):
            raise gcmd.error("Disarm manually while idle, after cancelling or finishing the job")
        self._clear()
        self.status(gcmd)

    def check(self, gcmd):
        """Recheck the supervised lane before starting or resuming a print."""
        if self.slot:
            self._refresh(self.reactor.monotonic())
        if self.reason:
            raise gcmd.error("Box runout guard latched. Check and re-arm before resuming.")
        tools = self.printer.lookup_object("plus4_tools", None)
        if tools is not None and self.slot not in tools.mapping.values():
            raise gcmd.error("Arm a mapped lane before starting or resuming a supervised job")

    def status(self, gcmd):
        """Report Box supervision without changing the latch."""
        data = self.get_status(self.reactor.monotonic())
        gcmd.respond_info(f"Box guard {data['state']} slot={self.slot} reason={self.reason}")

    def get_status(self, eventtime):
        return {
            "state": "runout" if self.reason else "armed" if self.slot else "disarmed",
            "slot": self.slot,
            "reason": self.reason,
            "latched": self.reason is not None,
            "pause_requested": self.pause_requested,
        }


def load_config(config):
    return BoxGuard(config)
