"""Static checks for tool changes and slicer targets. Never execute input."""

from __future__ import annotations

import re
import shlex
from array import array
from bisect import bisect_right
from collections.abc import Iterable

TOOL = re.compile(r"T(?:[0-9]|1[0-5])")
SLOT = re.compile(r"slot(?:[0-9]|1[0-5])")
LIMIT = 64
SCHEDULE_LIMIT = 65536
JOB_REASONS = (
    "job_invalid",
    "mapping_mismatch",
    "tool_pending",
    "guard_not_armed",
    "initial_tool_mismatch",
    "lane_unavailable",
    "busy",
    "no_file",
    "invalid_selection",
    "file_changed",
    "read_failed",
    "start_failed",
)

# Stock Plus4 Box commands, common automatic tool handling and manual-only controls.
_PREFIXES = (
    "BOX_",
    "_BOX_",
    "QIDI_BOX_",
    "MULTI_COLOR_",
    "MMU_",
    "TOOL_CHANGE",
    "TOOLCHANGE",
    "PLUS_FOUR_TOOL_",
    "PLUS_FOUR_BOX_",
)
_UNSUPPORTED = {
    "ACTIVATE_EXTRUDER",
    "SYNC_EXTRUDER_MOTION",
    "SET_EXTRUDER_ROTATION_DISTANCE",
    "SET_FILAMENT_SENSOR",
    "SELECT_TOOL",
    "SET_TOOL",
    "INIT_MAPPING_VALUE",
    "AUTO_RELOAD_FILAMENT",
    "RELOAD_ALL",
    "CUT_FILAMENT",
    "TIGHTEN_FILAMENT",
    "LOAD_FILAMENT",
    "UNLOAD_FILAMENT",
    "CHANGE_FILAMENT",
    "FILAMENT_CHANGE",
    "E_LOAD",
    "E_UNLOAD",
    "E_BOX",
    "SLOT_RFID_READ",
    "INIT_RFID_READ",
    "QUERY_MULTI_COLOR",
    "QUERY_SAVE_VARIABLES",
    "SET_SAVE_VARIABLE",
    "USER_CONFIRM_CONTINUE",
    "RESET_MULTI_COLOR_VARS",
    "ENABLE_BOX_DRY",
    "DISABLE_BOX_DRY",
    "SET_FILAMENT_DRY",
    "CLEAR_RUNOUT_NUM",
    "CLEAR_FLUSH",
    "CLEAR_OOZE",
    "TRY_RESUME_PRINT",
    "RESUME_PRINT_1",
    "TRY_MOVE_AGAIN",
    "RUN_STEPPER",
    "RESUME",
    "RESUME_BASE",
    "CLEAR_PAUSE",
    "CLEAR_PAUSE_BASE",
    "CANCEL_PRINT_BASE",
    "CANCEL_PRINT",
    "PLUS_FOUR_STOP",
    "SDCARD_PRINT_FILE",
    "SDCARD_PRINT_FILE_BASE",
    "SDCARD_RESET_FILE",
    "SDCARD_RESET_FILE_BASE",
    "SET_GCODE_VARIABLE",
    "START_PRINT",
}
_AUTO = re.compile(r"M0*(?:6|2[3-6]|620|621|628|629|701|702|9902[346]|9910[67])(?![0-9])")
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\ufeff]")

# The two X-7 wiring profiles share hardware.cfg. Direct Klipper setters
# include max_temp. PRINT_START in operations.cfg excludes it.
_HOTEND_MIN, _HOTEND_MAX, _BED_MAX, _CHAMBER_MAX = 175, 370, 125, 65
_CLASSIC = re.compile(r"M\s*0*(104|109|140|190|141|191|106|107|220|221)(?![0-9])")
_EXTENDED = ("PRINT_START", "SET_HEATER_TEMPERATURE", "SET_FAN_SPEED")
_FIELDS = re.compile(r"([A-Z_]+|\*)")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
_START_KEYS = {"EXTRUDER_TEMP": "HOTEND", "BED_TEMP": "BED", "CHAMBER_TEMP": "CHAMBER"}


def _params(name, tail):
    # Follow pinned GCodeDispatch._process_commands and _get_extended_params.
    # Retain every pair until we've checked for collisions and ignored fields.
    if name.startswith("M"):
        parts = _FIELDS.split(tail.upper())
        if parts[0].strip():
            raise ValueError
        pairs = ((parts[i], parts[i + 1].strip()) for i in range(1, len(parts), 2))
    else:
        # Klipper looks up the command before shlex runs. A quote before
        # the first key becomes part of the command, unlike a quoted value.
        if tail and not re.match(r"[ \t]+[A-Za-z_]", tail):
            raise ValueError
        lexer = shlex.shlex(tail, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = "#;"
        pairs = (field.split("=", 1) for field in lexer)
    params = {}
    for key, value in pairs:
        key = key.upper()
        if name == "PRINT_START":
            key = _START_KEYS.get(key, key)
        if key in params or not value:
            raise ValueError
        params[key] = value
    return params


def _number(value, *, emitted_as_mcode=False):
    if not _NUMBER.fullmatch(value.strip()):
        raise ValueError
    number = float(value)
    # A macro expanding a tiny float to S1e-05 would dispatch as S1 E-05.
    if emitted_as_mcode and "e" in str(number):
        raise ValueError
    return number


def _target_issue(text, code, chamber):
    classic = _CLASSIC.match(code)
    if classic:
        name = "M" + classic[1]
    elif code.startswith(_EXTENDED):
        name = next(key for key in _EXTENDED if code.startswith(key))
    else:
        return None
    fan = name in ("M106", "M107", "SET_FAN_SPEED")
    category = "fan_target" if fan else "heater_target"
    if name in ("M220", "M221"):
        category = "print_factor"
    message = f"Check {name} syntax and remove duplicate or unsupported parameters."
    try:
        if not code.startswith(name):
            raise ValueError
        params = _params(name, text[len(name) :])
        if category == "print_factor":
            message = "Use one positive finite speed or flow percentage S."
            valid = 0 < _number(params.pop("S")) < float("inf")
        elif name == "PRINT_START":
            message = "Supply one BED (0 to below 125), HOTEND (175 to below 370) and optional CHAMBER (0 to 65 with heater)."
            bed = _number(params.pop("BED"), emitted_as_mcode=True)
            hotend = _number(params.pop("HOTEND"))
            enclosure = _number(params.pop("CHAMBER", "0"), emitted_as_mcode=True)
            valid = (
                0 <= bed < _BED_MAX
                and _HOTEND_MIN <= hotend < _HOTEND_MAX
                and 0 <= enclosure <= (_CHAMBER_MAX if chamber else 0)
            )
        elif name == "SET_HEATER_TEMPERATURE":
            message = "Supply HEATER=extruder or HEATER=heater_bed and one valid TARGET."
            heater = params.pop("HEATER")
            target = _number(params.pop("TARGET"))
            if heater == "chamber":
                message = "Use M141 or M191 to heat an installed chamber. Only direct shutdown is supported."
                valid = chamber and target == 0
            else:
                valid = 0 <= target <= {"extruder": _HOTEND_MAX, "heater_bed": _BED_MAX}[heater]
        elif name == "SET_FAN_SPEED":
            message = "Specify an auxiliary or circulation fan and SPEED between 0 and 1."
            valid = params.pop("FAN") in ("auxiliary_cooling_fan", "chamber_circulation_fan") and (
                0 <= _number(params.pop("SPEED")) <= 1
            )
        elif fan:
            message = "Use P0, P2 or P3. Only M106 accepts S between 0 and 255."
            port = params.pop("P", "0")
            valid = port in ("0", "2", "3")
            if name == "M106":
                speed = _number(params.pop("S", "255"), emitted_as_mcode=port == "0")
                valid = valid and 0 <= speed <= 255
        elif name in ("M104", "M109"):
            message = "Supply one S between 0 and 370. Only the physical extruder T0 is available."
            valid = int(params.pop("T", "0")) == 0 and 0 <= _number(params.pop("S")) <= _HOTEND_MAX
        elif name in ("M140", "M190"):
            message = "Supply one bed target S between 0 and 125."
            valid = 0 <= _number(params.pop("S")) <= _BED_MAX
        else:
            message = (
                "Supply one chamber target S between 0 and 65. An absent heater accepts only S0."
            )
            target = _number(params.pop("S"), emitted_as_mcode=name == "M191")
            valid = 0 <= target <= (_CHAMBER_MAX if chamber else 0)
        if valid and not params:
            return None
    except (KeyError, ValueError):
        pass
    return category, message


def job_lines(stream, *, expected_bytes=None):
    """Decode Klipper-style complete lines from an open binary stream."""
    limit = 64 * 1024
    while raw := stream.readline(limit + 1):
        if len(raw) > limit:
            raise ValueError("G-code line exceeds the 64 KiB inspection limit")
        if expected_bytes is not None:
            expected_bytes -= len(raw)
            if expected_bytes < 0:
                raise ValueError("G-code file grew during inspection")
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Expected UTF-8 text G-code") from exc
    if expected_bytes:
        raise ValueError("Incomplete G-code file read")


def _mapping(mapping):
    if (
        type(mapping) is not dict
        or any(
            type(key) is not str
            or not TOOL.fullmatch(key)
            or type(slot) is not str
            or not SLOT.fullmatch(slot)
            for key, slot in mapping.items()
        )
        or len(set(mapping.values())) != len(mapping)
    ):
        raise ValueError("Map each T0 through T15 to a distinct slot0 through slot15")
    return mapping.copy()


class JobSchedule:
    """Index each command separately so repeated selections cost one lookup per tool."""

    def __init__(self):
        self.entries = {}
        self.count = 0

    def record(self, command, end, line):
        # At most 1 MiB of offsets and line numbers, plus array overhead.
        # Discard an incomplete index rather than predicting from a prefix.
        if self.count >= SCHEDULE_LIMIT:
            self.entries.clear()
            return
        if command not in self.entries:
            self.entries[command] = array("Q"), array("Q")
        offsets, lines = self.entries[command]
        offsets.append(end)
        lines.append(line)
        self.count += 1

    def upcoming(self, position):
        future = []
        for command, (offsets, lines) in self.entries.items():
            index = bisect_right(offsets, position)
            if index < len(offsets):
                future.append((offsets[index], command, lines[index]))
        return sorted(future)


def inspect_job(
    lines: Iterable[str],
    mapping: dict[str, str],
    *,
    chamber: bool = False,
    schedule: JobSchedule | None = None,
) -> dict:
    """Inspect a UTF-8 text stream with line endings intact. Never return raw job text."""
    if isinstance(lines, (str, bytes)):
        raise TypeError("Pass a text file or iterable of complete lines")
    if type(chamber) is not bool:
        raise ValueError("Expected a boolean chamber selection")
    mapping = _mapping(mapping)
    counts, last_use = {}, {}
    offset = 0
    sequence, issues = [], []
    line_no = pauses = issue_count = 0
    has_commands = False

    def issue(code, message):
        nonlocal issue_count
        issue_count += 1
        if len(issues) < LIMIT:
            issues.append({"line": line_no or None, "code": code, "message": message})

    for line_no, raw in enumerate(lines, 1):
        if not isinstance(raw, str):
            raise TypeError("Expected text lines")
        # The pinned SD worker uses UTF-8 byte positions including CRLF.
        offset += len(raw.encode("utf-8"))
        terminated = raw.endswith("\n")
        line = raw[:-2] if raw.endswith("\r\n") else raw.removesuffix("\n")
        if _CONTROL.search(line):
            issue("invalid_line", "Remove byte order marks and control characters. Use LF or CRLF.")
            continue
        text = line.partition(";")[0].strip()
        code = text.upper()
        if not code:
            continue
        has_commands = True
        if not terminated:
            # Pinned virtual_sdcard.work_handler dispatches complete LF-delimited lines only.
            issue("unterminated_line", "End every command with a newline for virtual SD playback.")
            continue
        command = code.split(None, 1)[0]
        if TOOL.fullmatch(code):
            slot = mapping.get(code)
            counts[code] = counts.get(code, 0) + 1
            last_use[code] = offset
            if slot is None:
                issue("unmapped_tool", f"No lane is mapped to {code}.")
        elif code == "M600":
            slot = None
            pauses += 1
        elif re.match(r"T(?![A-Z_])", code):
            issue("tool_syntax", "Use a bare T0 through T15 without parameters.")
            continue
        elif re.match(r"M0*600(?![0-9])", code):
            issue("m600_syntax", "The manual filament change accepts only bare M600.")
            continue
        # Klipper strips a standalone N token even with spaces or a signed number.
        elif re.match(r"N(?![A-Z_])", code):
            issue("unsupported_command", "Use plain virtual SD commands without line numbers.")
            continue
        elif command.startswith(_PREFIXES) or command in _UNSUPPORTED or _AUTO.match(code):
            issue(
                "unsupported_command",
                "Remove unsupported automation or manual controls from the job.",
            )
            continue
        else:
            error = _target_issue(text, code, chamber)
            if error:
                issue(*error)
            continue
        if schedule is not None:
            schedule.record(code, offset, line_no)
        if len(sequence) < LIMIT:
            sequence.append({"line": line_no, "command": code, "slot": slot})

    if not has_commands and not issue_count:
        issue("empty_job", "No G-code commands found.")
    first = next(iter(counts), None)
    return {
        "ok": not issue_count,
        "lines": line_no,
        "tool_counts": counts,
        "tool_last_byte": last_use,
        "m600_count": pauses,
        "initial_tool": first,
        "initial_slot": mapping.get(first),
        "sequence": sequence,
        "sequence_truncated": sum(counts.values()) + pauses > len(sequence),
        "issue_count": issue_count,
        "issues": issues,
        "issues_truncated": issue_count > len(issues),
    }


def check_supply(report: dict, mapping: dict[str, str], status: dict) -> dict:
    """Compare a complete inspection with one snapshot. Never infer a loaded lane."""
    mapping = _mapping(mapping)
    required = list(report["tool_counts"])
    if any(type(tool) is not str or not TOOL.fullmatch(tool) for tool in required):
        raise ValueError("Invalid tool in inspection")

    def obj(name):
        value = status.get(name)
        return value if isinstance(value, dict) else {}

    def present(tool):
        slot = mapping.get(tool)
        if slot is None:
            return False
        box, lane = divmod(int(slot[4:]), 4)
        data = obj(f"plus4_box box{box + 1}")
        bits = data.get("present")
        return (
            data.get("online") is True
            and isinstance(bits, list)
            and len(bits) == 4
            and bits[lane] is True
        )

    reasons = []
    tools = obj("plus4_tools")
    guard = obj("plus4_box_guard")
    active = tools.get("active_tool")
    if report.get("ok") is not True:
        reasons.append("job_invalid")
    if tools.get("mapping") != mapping:
        reasons.append("mapping_mismatch")
    if tools.get("pending_tool") is not None or tools.get("pending_slot") is not None:
        reasons.append("tool_pending")
    if (
        guard.get("state") != "armed"
        or guard.get("latched") is not False
        or type(active) is not str
        or active not in mapping
        or guard.get("slot") != mapping[active]
        or not present(active)
    ):
        reasons.append("guard_not_armed")
    elif required and active != report["initial_tool"]:
        reasons.append("initial_tool_mismatch")
    missing = [tool for tool in required if not present(tool)]
    if missing:
        reasons.append("lane_unavailable")
    return {
        "ok": not reasons,
        "required_tools": required,
        "missing_tools": missing,
        "reasons": reasons,
    }
