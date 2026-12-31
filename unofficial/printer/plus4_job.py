"""Klipper preflight for all independent Plus4 virtual SD profiles."""

import math
import os
import re
import stat

if __package__ == "unofficial.printer":
    from .job import JobSchedule, check_supply, inspect_job, job_lines
else:
    from .plus4_job_check import JobSchedule, check_supply, inspect_job, job_lines


def _stamp(selected):
    """Inspect the open file, never resolve or reopen its path."""
    info = os.fstat(selected.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular file")
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


class JobPreflight:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.reset()
        self.printer.register_event_handler("klippy:connect", self.connect)
        for event in ("virtual_sdcard:reset_file", "klippy:shutdown", "klippy:disconnect"):
            self.printer.register_event_handler(event, self.reset)

    def connect(self):
        lookup = self.printer.lookup_object
        self.sd = lookup("virtual_sdcard")
        self.guard = lookup("plus4_box_guard", None)
        self.tools = lookup("plus4_tools", None)
        if self.tools is not None and self.guard is None:
            raise self.printer.config_error("Mapped Plus4 jobs require a Box guard")
        self.change = lookup("gcode_macro M600")
        self.pause = lookup("pause_resume")
        self.chamber = lookup("heater_generic chamber", None) is not None
        # operations.cfg registers these aliases at connect. Replace both starts
        # so invoking either alias directly still scans the native selection.
        # Native pause_resume uses do_resume() directly and remains unchanged.
        for alias in ("M99024", "SDCARD_PRINT_FILE_BASE"):
            if self.gcode.register_command(alias, None) is None:
                raise self.printer.config_error("Load [plus4_job] after Plus4 operations.cfg")
            self.gcode.register_command(alias, self.start)
        self.native_resume = self.gcode.register_command("RESUME_BASE", None)
        self.resume_macro = self.gcode.register_command("RESUME", None)
        if self.native_resume is None or self.resume_macro is None:
            raise self.printer.config_error("Load [plus4_job] after the Plus4 RESUME macro")
        self.gcode.register_command("RESUME", self.supervised_resume)
        self.gcode.register_command("RESUME_BASE", self.resume)
        # Keep Klipper's display_status handling for P. Standard R is in minutes.
        self.native_progress = self.gcode.register_command("M73", None)
        if self.native_progress is None:
            raise self.printer.config_error("Plus4 operations require [display_status]")
        self.gcode.register_command("M73", self.progress)
        # Upstream M25 stops the SD reader without telling pause_resume.
        # Without sd_paused, a later CANCEL_PRINT could leave the job open.
        self.gcode.register_command("M25", None)
        self.gcode.register_command("M25", self.pause_sd)

    def progress(self, gcmd):
        self.native_progress(gcmd)
        sd = self.sd
        if (
            not sd.is_cmd_from_sd()
            or not sd.is_active()
            or self.selected is None
            or self.selected is not sd.current_file
            or sd.print_stats.print_start_time is None
        ):
            return
        command = gcmd.get_commandline().partition(";")[0].strip().upper()
        if "R" not in command:
            return
        self.estimate = None
        # Ignore malformed estimates without aborting an otherwise valid print.
        if command.count("R") != 1 or not re.fullmatch(r"M73(?:\s*[PQRS]\s*[0-9]+)+", command):
            return
        minutes = re.search(r"R\s*([0-9]{1,6})(?![0-9])", command)
        if minutes is None or int(minutes[1]) >= 600000:
            return
        now = self.reactor.monotonic()
        elapsed = sd.print_stats.get_status(now)["print_duration"]
        self.estimate = sd.print_stats.print_start_time, elapsed, int(minutes[1])

    def pause_sd(self, gcmd):
        if not self.sd.is_active():
            raise gcmd.error("M25 requires an active virtual SD print")
        self.gcode.run_script_from_command("PAUSE")

    def supervised_resume(self, gcmd):
        # Klipper runs the operations macro synchronously under the G-code mutex.
        # Scope one nested restore to this selection and clear it on any error.
        self.resuming = self.selected
        try:
            self.resume_macro(gcmd)
        finally:
            self.resuming = None

    def resume(self, gcmd):
        # Native RESUME restores coordinates before restarting the SD worker.
        # Check the original open descriptor before either operation.
        sd, pause = self.sd, self.pause
        if (
            self.printer.is_shutdown()
            or sd.is_active()
            or sd.is_cmd_from_sd()
            or sd.print_stats.print_start_time is None
            or pause.is_paused is not True
            or pause.sd_paused is not True
            or pause.pause_command_sent is not True
        ):
            raise gcmd.error("Resume requires a paused virtual SD job")
        try:
            valid = (
                self.selected is not None
                and sd.current_file is self.selected
                and _stamp(self.selected) == self.stamp
                and sd.file_size == self.stamp[-1]
                and 0 <= sd.file_position <= sd.file_size
            )
        except (OSError, ValueError):
            valid = False
        if not valid:
            self.selected = None
            self._reject(gcmd, "file_changed")
        if self.resuming is not self.selected:
            raise gcmd.error("Use RESUME so printer and filament checks run before restore")
        self.resuming = None
        self.native_resume(gcmd)

    def reset(self):
        self.selected = self.stamp = self.resuming = None
        self.last_use = {}
        self.schedule = None
        self.estimate = None
        self.result = {
            "checked": False,
            "ok": None,
            "initial_tool": None,
            "initial_slot": None,
            "required_tools": [],
            "missing_tools": [],
            "issue_line": None,
            "reasons": [],
        }

    def get_status(self, eventtime):
        status = self.result.copy()
        if (
            self.selected is not None
            and self.sd.current_file is self.selected
            and self.sd.print_stats.print_start_time is not None
            and self.result["ok"] is True
            and 0 <= self.sd.file_position <= self.sd.file_size
        ):
            if self.estimate is not None:
                job, start, minutes = self.estimate
                stats = self.sd.print_stats.get_status(eventtime)
                delta = stats["print_duration"] - start
                if (
                    job == self.sd.print_stats.print_start_time
                    and stats["state"] in ("printing", "paused")
                    and 0 <= delta < (minutes + 1) * 60
                ):
                    status["slicer_remaining_minutes"] = max(0, minutes - math.floor(delta / 60))
            self._forecast(status, eventtime)
        return status

    def _forecast(self, status, now):
        position = self.sd.file_position
        future = self.schedule.upcoming(position)
        mapping = self.tools.mapping if self.tools is not None else {}
        if self.tools is not None:
            # Even if the schedule exceeded its budget, retain last-use warnings.
            remaining = [cmd for _, cmd, _ in future if cmd in mapping]
            if not future:
                remaining = [t for t, end in self.last_use.items() if end > position]
            status["remaining_tools"] = remaining
            status["refill_tools"] = []
        if (
            (not future and not status.get("remaining_tools"))
            or self.sd.is_active() is not True
            or self.sd.must_pause_work
            or self.pause.pause_command_sent is not False
            or self.change.get_status(now).get("pending") is not False
        ):
            return
        active = None
        if self.guard is not None:
            guard = self.guard.get_status(now)
            if guard.get("state") != "armed" or guard.get("latched") is not False:
                return
            active = guard.get("slot")
        if self.tools is not None:
            if self.tools.pending is not None or active not in mapping.values():
                return
            if remaining:
                status["refill_tools"] = self._refills(now, remaining, active)
        for _, command, line in future:
            slot = mapping.get(command)
            if command == "M600" or slot != active:
                status["next_change"] = {"command": command, "slot": slot, "line": line}
                break

    def _refills(self, now, remaining, active):
        # Keep start-time refusal evidence separate from changing live inputs.
        boxes = {
            name: box.get_status(now) for name, box in self.printer.lookup_objects("plus4_box")
        }
        empty = []
        for tool in remaining:
            slot = self.tools.mapping[tool]
            if slot == active:
                continue
            number, lane = divmod(int(slot[4:]), 4)
            data = boxes.get(f"plus4_box box{number + 1}", {})
            bits = data.get("present")
            if (
                data.get("online") is True
                and isinstance(bits, list)
                and len(bits) == 4
                and all(type(bit) is bool for bit in bits)
                and not bits[lane]
            ):
                empty.append(tool)
        return empty

    def _reject(self, gcmd, reason=None):
        self.result.update(checked=True, ok=False)
        if reason:
            self.result["reasons"] = [reason]
        details = ", ".join(self.result["reasons"])
        if self.result["issue_line"]:
            details += f" at line {self.result['issue_line']}"
        if self.result["missing_tools"]:
            details += " (" + ", ".join(self.result["missing_tools"]) + ")"
        raise gcmd.error("Plus4 job refused: " + details)

    def _idle(self, gcmd):
        now = self.reactor.monotonic()
        if (
            self.printer.is_shutdown()
            or self.sd.is_active()
            or self.sd.is_cmd_from_sd()
            or self.pause.get_status(now).get("is_paused") is not False
            or self.pause.pause_command_sent is not False
            or self.change.get_status(now).get("pending") is not False
            or (self.tools is not None and self.tools.pending is not None)
            or self.sd.print_stats.print_start_time is not None
        ):
            if self.selected is self.sd.current_file and self.selected is not None:
                raise gcmd.error("Plus4 job refused: busy")
            self._reject(gcmd, "busy")

    def _lines(self, selected, size):
        # Klipper opens a TextIOWrapper on an executor-backed buffered reader.
        # Bound lines by bytes and keep the reactor responsive even on cached data.
        for number, line in enumerate(job_lines(selected.buffer, expected_bytes=size), 1):
            if number % 128 == 0:
                self.reactor.pause(self.reactor.NOW)
                if self.printer.is_shutdown() or self.sd.current_file is not selected:
                    raise ValueError("Selection interrupted")
            yield line

    def start(self, gcmd):
        self._idle(gcmd)
        self.reset()
        if gcmd.get_command() == "SDCARD_PRINT_FILE_BASE":
            name = gcmd.get("FILENAME", "").removeprefix("/")
            if not name:
                self._reject(gcmd, "no_file")
            # Match the pinned virtual_sdcard.cmd_SDCARD_PRINT_FILE selection,
            # retaining its case handling, subdirectories and file descriptor.
            self.sd._reset_file()
            try:
                self.sd._load_file(gcmd, name, check_subdirs=True)
            except (self.gcode.error, OSError, ValueError):
                self._reject(gcmd, "no_file")
        selected = self.sd.current_file
        if selected is None:
            self._reject(gcmd, "no_file")
        if self.sd.file_position != 0:
            self._reject(gcmd, "invalid_selection")
        mapping = self.tools.mapping.copy() if self.tools is not None else {}
        schedule = JobSchedule()
        try:
            before = _stamp(selected)
            selected.seek(0)
            try:
                report = inspect_job(
                    self._lines(selected, before[-1]),
                    mapping,
                    chamber=self.chamber,
                    schedule=schedule,
                )
            finally:
                selected.seek(0)
            after = _stamp(selected)
        except (OSError, ValueError):
            self._reject(gcmd, "read_failed")
        self._idle(gcmd)
        if (
            self.sd.current_file is not selected
            or self.sd.file_position != 0
            or before != after
            or after[-1] != self.sd.file_size
        ):
            self._reject(gcmd, "file_changed")
        self.result.update(
            initial_tool=report["initial_tool"],
            initial_slot=report["initial_slot"],
            required_tools=list(report["tool_counts"]),
        )
        if not report["ok"]:
            self.result["issue_line"] = report["issues"][0]["line"]
            self._reject(gcmd, "job_invalid")
        if self.guard is not None:
            try:
                self.guard.check(gcmd)
            except self.gcode.error:
                self._reject(gcmd, "guard_not_armed")
        if self.tools is not None:
            self._check_tools(gcmd, report, mapping)
        try:
            self.sd.do_resume()
        except self.gcode.error:
            self._reject(gcmd, "start_failed")
        self.selected, self.stamp = selected, after
        self.last_use = report["tool_last_byte"]
        self.schedule = schedule
        self.result.update(checked=True, ok=True)

    def _check_tools(self, gcmd, report, mapping):
        now = self.reactor.monotonic()
        status = {
            "plus4_box_guard": self.guard.get_status(now),
            "plus4_tools": self.tools.get_status(now),
        }
        for name, box in self.printer.lookup_objects("plus4_box"):
            status[name] = box.get_status(now)
        self.result.update(check_supply(report, mapping, status))
        if not self.result["ok"]:
            self._reject(gcmd)


def load_config(config):
    return JobPreflight(config)
