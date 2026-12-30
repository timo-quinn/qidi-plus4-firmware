#!/usr/bin/env python3
"""Index the paired Plus4 2.1.1/2.1.3 controller exports. Requires pyelftools."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import runpy
from collections import Counter, defaultdict
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
HELPERS = runpy.run_path(str(TOOLS / "Generate-QidiEstimatedSource.py"))
EVIDENCE = TOOLS.parent / "analysis/firmware/2.1.3/comparison.json"
MODULE = "multi_color_controller.so"
GHIDRA_BASE = 0x100000


def inline_counts(elf):
    """Count DWARF inline instances by enclosing compiled function, including nested calls."""
    counts = defaultdict(Counter)
    for unit in elf.get_dwarf_info().iter_CUs():
        for die in unit.iter_DIEs():
            if (
                die.tag != "DW_TAG_inlined_subroutine"
                or "DW_AT_abstract_origin" not in die.attributes
            ):
                continue
            origin = die.get_DIE_from_attribute("DW_AT_abstract_origin")
            owner = die.get_parent()
            while owner and owner.tag != "DW_TAG_subprogram":
                owner = owner.get_parent()
            if owner and "DW_AT_name" in owner.attributes and "DW_AT_name" in origin.attributes:
                name = owner.attributes["DW_AT_name"].value.decode()
                counts[name][origin.attributes["DW_AT_name"].value.decode()] += 1
    return counts


def normalize(chunk, rodata, base):
    """Compare label identities and pointed-to strings without discarding scalar literals."""
    # decompiled_chunks includes the next address banner, or the export footer.
    chunk = re.split(r"\n/\* (?:====|Successfully decompiled)", chunk, maxsplit=1)[0].strip()
    labels = {}

    def label(match):
        return labels.setdefault(match[0], match[1] + str(len(labels)))

    def constant(match):
        offset = int(match[2], 16) - base
        if 0 <= offset < len(rodata):
            end = rodata.find(b"\0", offset)
            if end > offset:
                return match[1] + hashlib.sha256(rodata[offset:end]).hexdigest()
        return match[0]

    chunk = re.sub(r"\b(LAB_|joined_r0x)001[0-9a-f]{5}\b", label, chunk)
    return re.sub(r"(DAT_|0x)(0*18[0-9a-f]{4})\b", constant, chunk)


def index(directory, expected):
    from elftools.elf.elffile import ELFFile

    raw = (directory / MODULE).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"Controller SHA-256 does not match the USB evidence for {directory}")
    elf = ELFFile(io.BytesIO(raw))
    rodata = elf.get_section_by_name(".rodata")
    data = rodata.data()
    base = GHIDRA_BASE + rodata["sh_addr"]
    counts = inline_counts(elf)
    source = directory / "decompiled.c"
    chunks = HELPERS["decompiled_chunks"](source)
    lines = source.read_text(encoding="utf-8").splitlines()
    result = {}
    for symbol in elf.get_section_by_name(".symtab").iter_symbols():
        key = symbol.name
        if not key.startswith("__pyx_pw_"):
            continue
        line, chunk = chunks[key]
        address = symbol["st_value"]
        banner = f" * Address: {address + GHIDRA_BASE:08x}"
        if lines[line - 2] != banner or "DECOMPILATION FAILED" in chunk:
            raise ValueError(f"Missing or mismatched Ghidra output for {key}")
        result[key] = (
            hex(address),
            symbol["st_size"],
            line,
            counts[key],
            normalize(chunk, data, base),
        )
    return result


def describe(counts):
    return " ".join(f"{name}={n}" for name, n in sorted(counts.items()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Directory containing 2.1.1/ and 2.1.3/")
    parser.add_argument("csv", type=Path, help="Output inventory")
    args = parser.parse_args()
    evidence = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    changes = evidence["usb_2.1.1_to_usb_2.1.3"]["changed_entries"]
    entry = next(x for x in changes if x["path"].endswith("/" + MODULE))
    old = index(args.root / "2.1.1", entry["old"]["sha256"])
    new = index(args.root / "2.1.3", entry["new"]["sha256"])
    if old.keys() != new.keys() or len(old) != 146:
        raise ValueError("Expected the same 146 controller wrapper symbols in both inputs")

    with args.csv.open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(
            (
                "method",
                "elf_va_211",
                "elf_va_213",
                "bytes_211",
                "bytes_213",
                "decompiled_line_211",
                "decompiled_line_213",
                "normalized_match",
                "inline_instances_removed",
                "inline_instances_added",
                "symbol",
            )
        )
        for key in sorted(old):
            parts, method = HELPERS["decode_wrapper"](key)
            name = ".".join([*parts[2:], method])
            va1, size1, line1, inline1, text1 = old[key]
            va2, size2, line2, inline2, text2 = new[key]
            writer.writerow(
                (
                    name,
                    va1,
                    va2,
                    size1,
                    size2,
                    line1,
                    line2,
                    "yes" if text1 == text2 else "no",
                    describe(inline1 - inline2),
                    describe(inline2 - inline1),
                    key,
                )
            )


if __name__ == "__main__":
    main()
