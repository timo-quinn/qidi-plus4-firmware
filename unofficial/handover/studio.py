"""Import a reviewed Plus4 slicer sequence into the independent job lifecycle."""

import argparse
import json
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
        self.progress = None
        self.lines = self.without_progress(commands(lines))
        self.code = next(self.lines, None)

    def without_progress(self, lines):
        # Slicers insert status lines after calculating motion times, including
        # inside station sequences. Never let them hide a missing service step.
        for line in lines:
            if not line.startswith("M73 "):
                yield line
                continue
            main = re.fullmatch(r"M73 P([0-9]{1,3})(?: R[0-9]{1,6})?", line)
            if main:
                require(int(main[1]) <= 100)
                self.progress = line
            else:
                # Silent mode, next pause and remaining filament changes
                # have no matching field in the pinned Klipper display.
                require(
                    re.fullmatch(
                        r"M73 (?:Q(?:100|[0-9]{1,2}) S[0-9]{1,6}|[CD][0-9]{1,6}(?:\.[0-9]{1,3})?|E[0-9]{1,6})",
                        line,
                    )
                )

    def report(self):
        if self.progress:
            yield self.progress + "\n"
            self.progress = None

    def take(self, pattern):
        match = re.fullmatch(pattern, self.code or "")
        require(match)
        self.code = next(self.lines, None)
        return match.groups()

    def expect(self, *codes):
        for code in codes:
            require(self.code == code)
            self.code = next(self.lines, None)


def definition(code):
    match = re.fullmatch(
        r"EXCLUDE_OBJECT_DEFINE NAME=([A-Za-z0-9_.+-]{1,128}) CENTER=([^ ]+) POLYGON=([^ ]+)", code
    )
    require(match)
    try:
        center = json.loads("[" + match[2] + "]")
        polygon = json.loads(match[3])
    except RecursionError as exc:
        raise ValueError("Invalid object coordinates") from exc
    require(isinstance(polygon, list) and 3 <= len(polygon) <= 4096)
    for point in [center, *polygon]:
        require(
            isinstance(point, list)
            and len(point) == 2
            and all(type(v) in (int, float) and -10 <= v <= 320 for v in point)
        )
    return match[1].upper()


def prelude(reader):
    # Klippy must see PRINT_START first and an automatic nonzero tool
    # before anything that might be motion. Defer these non-motion lines.
    deferred, names, fans = [], set(), set()
    size = 0
    while reader.code and not reader.code.startswith("PRINT_START "):
        code = reader.code
        size += len(code)
        require(size <= 2 * 1024**2)
        if code == "DISABLE_BOX_HEATER":
            reader.expect(code)
            if (reader.code or "").startswith("BOX_TEMP_SET "):
                # The independent host has no dryer actuation. A real heat
                # request must not silently become an unheated print.
                fields = reader.code.split()[1:]
                require(fields and all(re.fullmatch("VT[0-3]=0", field) for field in fields))
                tools = {field[2] for field in fields}
                require(len(tools) == len(fields))
                reader.expect(reader.code)
                return deferred, tools
            break
        if code.startswith("EXCLUDE_OBJECT_DEFINE "):
            name = definition(code)
            require(name not in names and len(names) < 256)
            names.add(name)
        else:
            match = re.fullmatch(r"M106 (?:P([0123]) )?S([0-9]{1,3}(?:\.[0-9]{1,6})?)", code)
            require(match and float(match[2]) <= 255)
            port = match[1] if match[1] in ("2", "3") else "0"
            require(port not in fans)
            fans.add(port)
        reader.expect(code)
        deferred.append(code.replace("M106 P1 ", "M106 P0 ", 1) + "\n")
    return deferred, None


def exchange(reader, source, hotend, late, hotends):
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
    reader.expect("CUT_FILAMENT T=" + source, "MOVE_TO_TRASH")
    slicer = reader.code != "M400"
    if slicer:
        require(late and not long_cut)
    else:
        reader.expect("M400")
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
        advances = 1
        while advances < 7 and re.fullmatch(ADVANCE, reader.code or ""):
            reader.take(ADVANCE)
            advances += 1
        if slicer:
            require(advances == (7 if segment else 6))
        reader.take(RETRACT)
        if reader.code != "M400":
            break
    if hotends is not None:
        (hotend,) = reader.take(rf"M104 S({NUMBER})")
        require(float(hotend) == hotends.get("T" + target) and float(hotend) <= float(high))
    else:
        reader.expect("M104 S" + hotend)
    reader.expect(
        *FLICK,
        "M109 S" + hotend,
        "G92 E0",
        "M400",
        "CLEAR_FLUSH",
        "CLEAR_OOZE",
        "M400",
    )
    if slicer:
        require(segment == 2)
        (part,) = reader.take(r"M106 S([0-9]{1,3})")
        (auxiliary,) = reader.take(r"M106 P2 S([0-9]{1,3})")
        require(int(part) <= 255 and int(auxiliary) <= 255)
    else:
        reader.expect("M106 S0")
        part = auxiliary = "0"
    reader.expect(
        "TOOL_CHANGE_END",
        "G1 Y305 F9000",
        "ENABLE_ALL_SENSOR",
    )
    return target, slicer, part, auxiliary, hotend


def convert(lines, mode, *, hotends=None):
    """Consume one complete profile. Fully materialise the result before use."""
    require(mode in ("start", "start-auto"))
    reader = Reader(lines)
    deferred, tools = prelude(reader)
    bed, hotend, chamber, tool = reader.take(
        rf"PRINT_START BED=({NUMBER}) HOTEND=({NUMBER}) CHAMBER=({NUMBER}) EXTRUDER=([0-3])"
    )
    if hotends is not None:
        require(
            mode == "start-auto"
            and isinstance(hotends, dict)
            and hotends.get("T" + tool) == float(hotend)
        )
    yield f"PRINT_START BED={bed} HOTEND={hotend} CHAMBER={chamber}\n"
    (layers,) = reader.take(r"SET_PRINT_STATS_INFO TOTAL_LAYER=([1-9][0-9]*)")
    yield "SET_PRINT_STATS_INFO TOTAL_LAYER=" + layers + "\n"
    require(tool == "0" or mode == "start-auto")
    require(tools is None or tool in tools)
    reader.expect("M83")
    late = (reader.code or "").startswith("M140 ")
    warmup = ("M140 S" + bed, "M104 S" + hotend, "M141 S" + chamber, "G4 P3000")
    if late:
        reader.expect(*warmup)
    reader.expect("T" + tool)
    yield "G90\nM83\n"
    if mode == "start-auto":
        yield f"T{tool}\n"
    yield from deferred
    yield from reader.report()
    if late:
        yield "\n".join(warmup) + "\n"
    slicer = None
    while reader.code != "DISABLE_BOX_HEATER":
        code = reader.code
        require(code)
        yield from reader.report()
        if re.match(r"M0+(?![0-9])", code.upper()):
            reader.expect("M0")
            # Finish buffered model moves before handing control to the operator.
            yield "M400\nPAUSE\n"
        elif code == "TIMELAPSE_TAKE_FRAME":
            reader.expect(code)
            yield code + "\n"
        elif code.startswith("TOOL_CHANGE_START "):
            require(mode == "start-auto")
            tool, variant, part, auxiliary, hotend = exchange(reader, tool, hotend, late, hotends)
            require(tools is None or tool in tools)
            require(slicer is None or slicer == variant)
            slicer = variant
            yield f"T{tool}\nM109 S{hotend}\nM83\nG92 E0\nM106 S{part}\nM106 P2 S{auxiliary}\n"
        elif code == "T" + tool:
            # A slicer can reselect the initial tool after its own preamble.
            reader.expect(code)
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
                    "BOX_TEMP_SET",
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
            yield re.sub(r"^M10([67]) P1(?= |$)", r"M10\1 P0", code) + "\n"
    reader.expect("DISABLE_BOX_HEATER", "M141 S0", "M140 S0", "DISABLE_ALL_SENSOR", "G1 E-3 F1800")
    (lift,) = reader.take(rf"G0 Z({NUMBER}) F600")
    reader.expect("UNLOAD_FILAMENT T=" + tool, "G0 Y290 F12000")
    short = reader.code == "G0 X90 F12000"
    require((not short or late) and slicer in (None, short))
    reader.expect("G0 X90 F12000" if short else "G0 X90 Y290 F12000")
    (final,) = reader.take(rf"G1 Z({NUMBER})(?: F600)?")
    reader.expect("M104 S0")
    if reader.code == "M141 S0":
        reader.expect("M141 S0")
    require(reader.code is None and 0 <= float(lift) <= float(final) <= 280)
    # Keep the slicer's final clearance moves. There is no second Box
    # unload or sensor override. Native PRINT_END stops the heaters.
    yield "M141 S0\nM140 S0\nM83\nG1 E-3 F1800\nG90\n"
    yield f"G0 Z{lift} F600\nG0 Y290 F12000\nG0 X90 Y290 F12000\nG1 Z{final} F600\n"
    yield from reader.report()
    yield "PRINT_END\n"


def translate(source, destination, mode, *, hotends=None):
    with source.open("r", encoding="utf-8", newline="") as src:
        lines = iter(lambda: src.readline(65537), "")
        with destination.open("x", encoding="utf-8", newline="\n") as out:
            try:
                out.writelines(convert(lines, mode, hotends=hotends))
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
