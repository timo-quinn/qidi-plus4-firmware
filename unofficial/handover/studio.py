"""Import a reviewed Plus4 slicer sequence into the independent job lifecycle."""

import argparse
import re
from pathlib import Path

NUMBER = r"[0-9]+(?:\.[0-9]+)?"
RETRACT = rf"G1 E-{NUMBER} F{NUMBER}"
ADVANCE = rf"G1 E{NUMBER} F{NUMBER}"
FLICK = ("M400", "M106 S255", "G91", "G1 X-5 F60", "G1 X5 F60", "G90")


def require(condition):
    if not condition:
        raise ValueError("Unrecognised Plus4 profile sequence. Review and re-slice the job.")


def commands(lines):
    for raw in lines:
        require(raw.endswith("\n") and len(raw.encode("utf-8")) <= 65536)
        line = raw.partition(";")[0].strip()
        if line:
            require(line.isascii() and line.isprintable())
            yield line


class Reader:
    def __init__(self, lines):
        self.lines = commands(lines)
        self.code = next(self.lines, None)

    def take(self, pattern):
        match = re.fullmatch(pattern, self.code or "")
        require(match)
        self.code = next(self.lines, None)
        return match.groups()

    def expect(self, *codes):
        for code in codes:
            require(self.code == code)
            self.code = next(self.lines, None)


def exchange(reader, source, hotend):
    """Verify the whole service sequence before replacing it with a single Tn."""
    (target,) = reader.take(r"TOOL_CHANGE_START F=" + source + r" T=([0-3])")
    require(target != source)
    reader.expect("DISABLE_ALL_SENSOR")
    long_cut = reader.code == "MOVE_TO_TRASH"
    if long_cut:
        reader.expect("MOVE_TO_TRASH")
    reader.take(RETRACT)
    if long_cut:
        reader.expect("M400")
    reader.expect("CUT_FILAMENT T=" + source, "MOVE_TO_TRASH", "M400")
    (high,) = reader.take(rf"M104 S({NUMBER})")
    require(float(hotend) <= float(high) < 370)
    reader.expect(
        "M106 S0",
        "M106 P2 S0",
        "UNLOAD_T" + source,
        "G92 E0",
        "M83",
        "G1 E2 F50",
        "T" + target,
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=" + high + " WAIT=1",
    )
    if long_cut:
        reader.take(ADVANCE)
    reader.expect("M400", "M106 S60")
    # Initial purge plus zero to four slicer flush segments. All extrusion
    # here belongs to the station, never to model geometry.
    for segment in range(5):
        if segment:
            reader.expect(*FLICK, "CLEAR_FLUSH", "M400", "M106 S60")
        reader.take(ADVANCE)
        for _ in range(6):
            if not re.fullmatch(ADVANCE, reader.code or ""):
                break
            reader.take(ADVANCE)
        reader.take(RETRACT)
        if reader.code != "M400":
            break
    reader.expect(
        "M104 S" + hotend,
        *FLICK,
        "M109 S" + hotend,
        "G92 E0",
        "M400",
        "CLEAR_FLUSH",
        "CLEAR_OOZE",
        "M400",
        "M106 S0",
        "TOOL_CHANGE_END",
        "G1 Y305 F9000",
        "ENABLE_ALL_SENSOR",
    )
    return target


def convert(lines, mode):
    """Consume one complete profile. Fully materialise the result before use."""
    require(mode in ("start", "start-auto"))
    reader = Reader(lines)
    bed, hotend, chamber, tool = reader.take(
        rf"PRINT_START BED=({NUMBER}) HOTEND=({NUMBER}) CHAMBER=({NUMBER}) EXTRUDER=([0-3])"
    )
    yield f"PRINT_START BED={bed} HOTEND={hotend} CHAMBER={chamber}\n"
    (layers,) = reader.take(r"SET_PRINT_STATS_INFO TOTAL_LAYER=([1-9][0-9]*)")
    yield "SET_PRINT_STATS_INFO TOTAL_LAYER=" + layers + "\n"
    require(tool == "0" or mode == "start-auto")
    reader.expect("M83", "T" + tool)
    yield "M83\n"
    if mode == "start-auto":
        yield f"T{tool}\n"
    while reader.code != "DISABLE_BOX_HEATER":
        code = reader.code
        require(code)
        if re.match(r"M0+(?![0-9])", code.upper()):
            reader.expect("M0")
            yield "PAUSE\n"
        elif code == "TIMELAPSE_TAKE_FRAME":
            reader.expect(code)
            yield code + "\n"
        elif code.startswith("TOOL_CHANGE_START "):
            require(mode == "start-auto")
            tool = exchange(reader, tool, hotend)
            yield f"T{tool}\nM109 S{hotend}\nM83\nG92 E0\nM106 S0\nM106 P2 S0\n"
        else:
            # Preserve model commands for native SD preflight. Never pass
            # fragments of a second lifecycle or a partial exchange.
            name = code.split()[0].upper()
            require(
                name
                not in (
                    "PRINT_START",
                    "PRINT_END",
                    "END_PRINT",
                    "M82",
                    "G91",
                    "DISABLE_ALL_SENSOR",
                    "ENABLE_ALL_SENSOR",
                    "MOVE_TO_TRASH",
                    "CLEAR_FLUSH",
                    "CLEAR_OOZE",
                    "TIMELAPSE_TAKE_FRAME",
                )
            )
            require(not re.match(r"(?:T[0-9]|TOOL_CHANGE|UNLOAD_|CUT_FILAMENT)", name))
            reader.expect(code)
            yield code + "\n"
    reader.expect("DISABLE_BOX_HEATER", "M141 S0", "M140 S0", "DISABLE_ALL_SENSOR", "G1 E-3 F1800")
    (lift,) = reader.take(rf"G0 Z({NUMBER}) F600")
    reader.expect("UNLOAD_FILAMENT T=" + tool, "G0 Y290 F12000", "G0 X90 Y290 F12000")
    (final,) = reader.take(rf"G1 Z({NUMBER})(?: F600)?")
    reader.expect("M104 S0")
    require(reader.code is None and 0 <= float(lift) <= float(final) <= 280)
    # Keep the slicer's final clearance moves. There is no second Box
    # unload or sensor override. Native PRINT_END stops the heaters.
    yield "M141 S0\nM140 S0\nM83\nG1 E-3 F1800\nG90\n"
    yield f"G0 Z{lift} F600\nG0 Y290 F12000\nG0 X90 Y290 F12000\nG1 Z{final} F600\nPRINT_END\n"


def translate(source, destination, mode):
    with source.open("r", encoding="utf-8", newline="") as src:
        lines = iter(lambda: src.readline(65537), "")
        with destination.open("x", encoding="utf-8", newline="\n") as out:
            try:
                out.writelines(convert(lines, mode))
            except Exception:
                out.close()
                destination.unlink()
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("start", "start-auto"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    translate(args.source, args.destination, args.mode)


if __name__ == "__main__":
    main()
