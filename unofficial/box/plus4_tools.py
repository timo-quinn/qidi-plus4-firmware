"""Supervised virtual SD tool changes using the Plus4 Box guard and M600."""

from __future__ import annotations

import re

CHANGE_STAGES = (
    "settling",
    "refill",
    "release",
    "load",
    "filament",
    "stabilizing",
    "confirm",
    "armed",
    "check",
)


class SupervisedTools:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.gcode = self.printer.lookup_object("gcode")
        self.reactor = self.printer.get_reactor()
        self.mapping = {}
        for name in config.get_prefix_options(""):
            slot = config.get(name)
            if not re.fullmatch("t(?:[0-9]|1[0-5])", name) or not re.fullmatch(
                "slot(?:[0-9]|1[0-5])", slot
            ):
                raise config.error("Expected t0 through t15 mapped to slot0 through slot15")
            if slot in self.mapping.values():
                raise config.error("Each supervised tool requires a distinct lane")
            self.mapping[name.upper()] = slot
        if not self.mapping:
            raise config.error("At least one supervised tool is required")
        self._reset()
        self.printer.register_event_handler("klippy:connect", self.connect)
        self.printer.register_event_handler("klippy:shutdown", self._reset)
        self.printer.register_event_handler("klippy:disconnect", self._reset)
        # Klipper normally logs unknown commands and continues the file. Claim
        # every supported number so an unmapped tool aborts the job instead.
        for number in range(16):
            self.gcode.register_command(f"T{number}", self.select, desc=self.select.__doc__)
        self.gcode.register_command("PLUS_FOUR_TOOL_CHECK", self.check, desc=self.check.__doc__)
        self.gcode.register_command("PLUS_FOUR_TOOL_CLEAR", self.clear, desc=self.clear.__doc__)

    def connect(self):
        if self.printer.lookup_object("plus4_job", None) is None:
            raise self.printer.config_error(
                "Mapped tools require [plus4_job] and current operations.cfg"
            )
        self.guard = self.printer.lookup_object("plus4_box_guard")
        self.m600 = self.printer.lookup_object("gcode_macro M600")
        for slot in self.mapping.values():
            index = int(slot[4:]) // 4 + 1
            if self.printer.lookup_object(f"plus4_box box{index}", None) is None:
                raise self.printer.config_error("Tool map refers to an unconfigured Box")

    def _reset(self):
        self.pending = self.job = self.source_slot = self.source_changes = self.checked = None

    def get_status(self, eventtime):
        return {
            "mapping": self.mapping.copy(),
            "active_tool": next((t for t, s in self.mapping.items() if self.guard.slot == s), None),
            "pending_tool": self.pending,
            "pending_slot": self.mapping.get(self.pending),
            "source_slot": self.source_slot,
            "change_stage": self._change_stage(eventtime) if self.pending else None,
        }

    def _change_stage(self, now):
        """Describe the paused transfer without polling, arming or changing guard state."""
        g = self.guard
        if g.last is None or not 0 <= now - g.last <= 1:
            return "check"
        mode = self._pause_mode(now)
        if mode == "settling":
            return "settling"
        if (
            mode != "paused"
            or g.reason not in (None, "changed", "path", "filament")
            or (g.motion and (g.motion.invalid or g.motion.stalled))
        ):
            return "check"
        try:
            sample = g._observe(now, require_filament=False)
        except ValueError:
            return "check"
        present, paths, changes, _ = sample
        target = self.mapping[self.pending]
        destination = int(target[4:]) // 4
        origin, before = int(self.source_slot[4:]) // 4, self.source_changes
        if (
            len(paths) > 1
            or changes[origin] < before
            or any(p not in (origin, destination) for p in paths)
        ):
            return "check"
        if target not in present:
            return "refill" if g.slot != target else "check"
        if changes[origin] == before:
            return "release" if paths == [origin] else "check"
        if not paths:
            return "load"
        if paths != [destination]:
            return "check"
        if not g.switch.get_status(now)["filament_detected"]:
            return "filament"
        if g.slot == target and g.token == (present[target], tuple(changes)):
            return "armed"
        if not g.reason or g.slot is not None:
            return "check"
        if g.signature != ("paused", sample) or now - g.stable_since < 2:
            return "stabilizing"
        return "confirm"

    def select(self, gcmd):
        """Check the loaded tool or pause for manual replacement."""
        tool = gcmd.get_command()
        # Traditional Klipper commands include their own letter in params.
        if gcmd.get_commandline().split(";", 1)[0].strip().upper() != tool:
            raise gcmd.error("Use a bare tool number without parameters")
        if tool not in self.mapping:
            raise gcmd.error(f"No Box lane mapped to {tool}")
        g = self.guard
        now = self.reactor.monotonic()
        if (
            self.pending
            or self.m600.get_status(now).get("pending") is not False
            or g.sd.is_cmd_from_sd() is not True
            or g.print_stats.print_start_time is None
            or g._mode(now) != "printing"
        ):
            raise gcmd.error("Tool selection requires an active, unpaused virtual SD job")
        g.check(gcmd)
        target = self.mapping[tool]
        if target == g.slot:
            return
        # A parked spool can disappear after preflight. The guard has
        # verified the current feed and all inputs. Pause even if the new
        # lane is empty. Re-arming still requires the replacement to be present.
        origin = int(g.slot[4:]) // 4
        self.source_slot, self.source_changes = g.slot, g.token[1][origin]
        self.pending, self.job = tool, g.print_stats.print_start_time
        self.gcode.run_script_from_command("M600")
        if (
            self.m600.get_status(now).get("pending") is not True
            or g.pause.get_status(now).get("is_paused") is not True
            or g.pause.sd_paused is not True
        ):
            raise gcmd.error("M600 failed to pause the tool change")
        gcmd.respond_info(f"Manually load {tool} in {target} and re-arm the Box guard")

    def _pause_mode(self, now):
        if (
            self.guard.print_stats.print_start_time == self.job
            and self.m600.get_status(now).get("pending") is True
        ):
            return self.guard._mode(now)
        return None

    def _same_pause(self, now):
        return self._pause_mode(now) == "paused"

    def validate_arm(self, gcmd, slot, paths, *, replacement):
        """Called only after the guard has verified stable inputs."""
        if slot not in self.mapping.values():
            raise gcmd.error("Choose a mapped lane")
        if self.pending:
            origin = int(self.source_slot[4:]) // 4
            if (
                slot != self.mapping[self.pending]
                or not self.guard.reason
                or not self._same_pause(self.reactor.monotonic())
                or paths[origin] <= self.source_changes
            ):
                raise gcmd.error("Verify the pending tool and release of the previous Box path")
        elif replacement and slot != self.guard.lost_slot:
            raise gcmd.error("Re-arm the original lane for this paused tool")

    def check(self, gcmd):
        """Require a verified replacement before the resume macro restores state."""
        self.checked = None
        self.guard.check(gcmd)
        if self.pending:
            if self.guard.slot != self.mapping[self.pending] or not self._same_pause(
                self.reactor.monotonic()
            ):
                raise gcmd.error("Re-arm the requested tool for this M600 pause")
            self.checked = self.guard.epoch

    def clear(self, gcmd):
        """Forget the request only after a verified resume or job termination."""
        if not self.pending:
            return
        g = self.guard
        now = self.reactor.monotonic()
        # Native RESUME_BASE arms the SD timer before its callback changes
        # print_stats from paused to printing. A pending pause is never enough.
        resumed = (
            self.checked is g.epoch
            and self.job == g.print_stats.print_start_time
            and g.slot == self.mapping[self.pending]
            and g.sd.is_active() is True
            and g.pause.sd_paused is False
        )
        ended = g.print_stats.print_start_time is None and g.print_stats.get_status(now).get(
            "state"
        ) in (
            "cancelled",
            "complete",
            "standby",
            "error",
        )
        if (
            g.pause.get_status(now).get("is_paused") is not False
            or g.pause.pause_command_sent is not False
            or not (resumed or ended)
        ):
            raise gcmd.error("Resume or cancel before clearing the pending tool")
        self._reset()


def load_config(config):
    return SupervisedTools(config)
