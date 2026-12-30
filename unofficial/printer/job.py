"""Static checks for manual tool changes in a virtual SD job. Never execute input."""

from __future__ import annotations

import re
from collections.abc import Iterable

TOOL = re.compile(r"T(?:[0-9]|1[0-5])")
SLOT = re.compile(r"slot(?:[0-9]|1[0-5])")
LIMIT = 64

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
    "SDCARD_PRINT_FILE",
    "SDCARD_PRINT_FILE_BASE",
    "SDCARD_RESET_FILE",
    "SDCARD_RESET_FILE_BASE",
    "SET_GCODE_VARIABLE",
}
_AUTO = re.compile(r"M0*(?:6|2[3-6]|620|621|628|629|701|702|9902[346])(?![0-9])")
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\ufeff]")


def inspect_job(lines: Iterable[str], mapping: dict[str, str]) -> dict:
    """Inspect a UTF-8 text stream with line endings intact. Never return raw job text."""
    if isinstance(lines, (str, bytes)):
        raise TypeError("Pass a text file or iterable of complete lines")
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
    mapping = mapping.copy()
    counts = {}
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
        terminated = raw.endswith("\n")
        line = raw[:-2] if raw.endswith("\r\n") else raw.removesuffix("\n")
        if _CONTROL.search(line):
            issue("invalid_line", "Remove byte order marks and control characters. Use LF or CRLF.")
            continue
        code = line.partition(";")[0].strip().upper()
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
            continue
        if len(sequence) < LIMIT:
            sequence.append({"line": line_no, "command": code, "slot": slot})

    if not has_commands and not issue_count:
        issue("empty_job", "No G-code commands found.")
    first = next(iter(counts), None)
    return {
        "ok": not issue_count,
        "lines": line_no,
        "tool_counts": counts,
        "m600_count": pauses,
        "initial_tool": first,
        "initial_slot": mapping.get(first),
        "sequence": sequence,
        "sequence_truncated": sum(counts.values()) + pauses > len(sequence),
        "issue_count": issue_count,
        "issues": issues,
        "issues_truncated": issue_count > len(issues),
    }
