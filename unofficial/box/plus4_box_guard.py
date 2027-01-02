"""Optional supervised Box runout pause for pinned Klipper virtual SD jobs."""

from __future__ import annotations

import logging
import re

from .plus4_box_motion import EncoderWatch, validate_motion_distance

LOGGER = logging.getLogger(__name__)


class BoxGuard:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        try:
            distance = validate_motion_distance(config.getfloat("motion_distance", None))
        except ValueError as exc:
            raise config.error(str(exc)) from exc
        observe = config.getboolean("observe_motion", False)
        if observe and distance is not None:
            raise config.error("Choose motion observation or a calibrated motion distance")
        self.motion = EncoderWatch(distance) if observe or distance is not None else None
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
        self.print_stats = lookup("print_stats")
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
        if self.motion:
            self.motion.connect(self.printer)

    def _clear(self, edges=None):
        if self.motion:
            self.motion.reset(edges)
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
        job = self.print_stats.get_status(now).get("state")
        paused = self.pause.get_status(now).get("is_paused")
        active = self.sd.is_active()
        sent = self.pause.pause_command_sent
        if active is True and paused is False and sent is False and not self.sd.must_pause_work:
            started = self.print_stats.print_start_time is not None
            if job == "printing" and started:
                return "printing"
            # do_resume() registers the worker before seek() and note_start().
            # A previous cancellation can leave sd_paused set for the next file.
            if job == "standby" and not started:
                return "starting"
            if job == "paused" and started and self.pause.sd_paused is False:
                return "resuming"
        if active is False:
            idle = self.idle.get_status(now).get("state") in ("Ready", "Idle")
            if job == "paused" and paused is True and sent is True and self.pause.sd_paused is True:
                # Stopping SD dispatch does not drain already queued steps.
                return "paused" if idle else "settling"
            if (
                idle
                and job in ("standby", "complete", "cancelled")
                and paused is False
                and sent is False
            ):
                return "idle"
        return "busy"

    def _observe(self, now, *, require_filament):
        """Read known inputs without updating the guard or requesting a pause."""
        switch = self.switch.get_status(now)
        if (
            not isinstance(switch, dict)
            or switch.get("enabled") is not True
            or type(switch.get("filament_detected")) is not bool
            or (require_filament and not switch["filament_detected"])
        ):
            raise ValueError("filament")
        present, paths, changes, inputs = {}, [], [], []
        for i, box in enumerate(self.boxes):
            data = box.get_status(now)
            if not isinstance(data, dict) or data.get("online") is not True:
                raise ValueError("offline")
            path = data.get("path_occupied")
            lanes, counters = data.get("present"), data.get("lane_changes")
            if (
                type(path) is not bool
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
        return present, paths, changes, inputs

    def _read(self, now):
        """Require one path and an enabled, occupied printer switch. Never infer the lane."""
        sample = self._observe(now, require_filament=True)
        present, paths, changes, _ = sample
        if len(paths) != 1:
            raise ValueError("path")
        # A path or lane released and reoccupied between polls changes its counter.
        tokens = {
            slot: (counter, tuple(changes))
            for slot, counter in present.items()
            if int(slot[4:]) // 4 == paths[0]
        }
        return tokens, sample

    @staticmethod
    def _edges(slot, sample):
        # The last observation field holds (lane counters, encoder count) per Box.
        return sample[3][int(slot[4:]) // 4][1]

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
        if self.slot:
            if gap or tokens.get(self.slot) != self.token:
                fault = "gap" if gap else fault or "changed"
            elif self.motion:
                worker = self.sd.work_timer if mode == "printing" else None
                fault = self.motion.check(
                    now, self._edges(self.slot, sample), worker, self.print_stats.print_start_time
                )
        if self.slot and fault:
            self.reason = fault
            if self.motion:
                self.motion.invalid = fault == "offline"
                self.motion.stop()
            # Retain the recovery constraint without reporting an active spool.
            self.lost_slot = self.slot
            self.slot = self.token = None
            if mode in ("starting", "resuming", "printing") and self.sd.work_timer is not None:
                self.deferred_pause = (
                    self.epoch,
                    self.sd.work_timer,
                    self.print_stats.print_start_time,
                )
        if self.motion and self.motion.stalled:
            self.motion.observe_pause(
                self._edges(self.lost_slot, sample) if mode == "paused" and sample else None
            )
            if self.motion.invalid:
                self.reason = "offline"
        if self.deferred_pause is not None:
            epoch, worker, job = self.deferred_pause
            # A first start acquires its timestamp only after seek succeeds.
            # A resume must retain the original job's timestamp throughout.
            current = self.print_stats.print_start_time
            if (
                epoch is not self.epoch
                or worker is not self.sd.work_timer
                or (job is not None and job != current)
            ):
                self.deferred_pause = None
            elif mode == "printing":
                self.deferred_pause = None
                self.reactor.register_callback(lambda _time: self._pause(epoch, worker, current))
            elif mode != ("starting" if job is None else "resuming"):
                self.deferred_pause = None
        return mode, tokens

    def poll(self, eventtime):
        if self.timer is None:
            return self.reactor.NEVER
        # Klipper reuses an eventtime across callbacks. A command may already
        # have checked the sensors at a slightly later monotonic timestamp.
        self._refresh(self.reactor.monotonic())
        return eventtime + 0.2

    def _pause(self, epoch, worker, job):
        # Wait for the current G-code to finish. Recheck the exact job, lifecycle
        # and Klipper's native pending-pause flag after acquiring the mutex.
        with self.gcode.get_mutex():
            if (
                epoch is not self.epoch
                or worker is not self.sd.work_timer
                or self.printer.is_shutdown()
                or self.print_stats.print_start_time != job
                or self.pause_requested
                or self._mode(self.reactor.monotonic()) != "printing"
            ):
                return
            self.pause_requested = True
            try:
                # Use the pinned native implementation, never a custom PAUSE macro.
                self.pause.cmd_PAUSE(self.gcode.create_gcode_command("PAUSE", "PAUSE", {}))
                if self.epoch is epoch and self.motion and self.motion.stalled:
                    self._refresh(self.reactor.monotonic())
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
        if self.motion and replacement:
            self.motion.validate_recovery(gcmd, slot, self.lost_slot)
        tools = self.printer.lookup_object("plus4_tools", None)
        if tools is not None:
            tools.validate_arm(gcmd, slot, tokens[slot][1], replacement=replacement)
        self._clear(self._edges(slot, self.signature[1]))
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
        if self.motion and not self.slot:
            raise gcmd.error("Arm a Box lane before starting or resuming with motion monitoring")
        tools = self.printer.lookup_object("plus4_tools", None)
        if tools is not None and self.slot not in tools.mapping.values():
            raise gcmd.error("Arm a mapped lane before starting or resuming a supervised job")

    def status(self, gcmd):
        """Report Box supervision without changing the latch."""
        data = self.get_status(self.reactor.monotonic())
        info = f"Box guard {data['state']} slot={self.slot} reason={self.reason}"
        if self.motion:
            info += (
                f" lost_slot={self.lost_slot} motion_active={data['motion_active']}"
                f" motion_advance={self.motion.advance} motion_distance={self.motion.distance}"
            )
            if self.motion.distance is None:
                info += f" motion_observation={self.motion.observation}"
        gcmd.respond_info(info)

    def get_status(self, eventtime):
        data = {
            "state": "runout" if self.reason else "armed" if self.slot else "disarmed",
            "slot": self.slot,
            "reason": self.reason,
            "latched": self.reason is not None,
            "pause_requested": self.pause_requested,
        }
        if self.motion:
            data.update(
                lost_slot=self.lost_slot,
                motion_distance=self.motion.distance,
                motion_advance=self.motion.advance,
                motion_active=self.motion.worker is not None,
            )
            if self.motion.distance is None:
                data["motion_observation"] = self.motion.observation.copy()
        return data


def load_config(config):
    return BoxGuard(config)
