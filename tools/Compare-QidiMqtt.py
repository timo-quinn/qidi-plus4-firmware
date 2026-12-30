#!/usr/bin/env python3
"""Pair Plus4 Moonraker MQTT wrappers and their Ghidra bodies across 2.1.1 and 2.1.3."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import runpy
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
HELPERS = runpy.run_path(str(TOOLS / "Generate-QidiEstimatedSource.py"))
EVIDENCE = TOOLS.parent / "analysis/firmware/2.1.3/comparison.json"
MODULE = "/home/mks/moonraker/moonraker/components/mqtt.so"
PREFIX = "9moonraker_10components_4mqtt_"
# The two nested helpers have their own scope and ordinal sequence.
NESTED = {
    "10MQTTClient_13_do_reconnect_get_and_decrypt": "MQTTClient._do_reconnect_1get_and_decrypt",
    "10MQTTClient_20_process_api_request_special_request": "MQTTClient._process_api_request_1special_request",
}
IMPLEMENTATIONS = {
    "13ExtPahoClient_reconnect": "ExtPahoClient.reconnect",
    "10MQTTClient___init__": "MQTTClient.__init__",
    **NESTED,
}


def identities(symbols):
    """Resolve bodies within each build before pairing by name across builds."""
    result = {}
    wrappers = {}
    for key in symbols:
        if key.startswith("__pyx_pw_"):
            parts, method = HELPERS["decode_wrapper"](key)
            if parts[:3] != ["moonraker", "components", "mqtt"]:
                raise ValueError(f"Unexpected wrapper {key}")
            name = ".".join([*parts[3:], method])
            wrappers[key] = name
            result[key] = ("wrapper", name)
        elif key.startswith("__pyx_pf_"):
            suffix = key.removeprefix("__pyx_pf_" + PREFIX)
            result[key] = ("implementation", IMPLEMENTATIONS[re.sub(r"\.isra\.\d+$", "", suffix)])

    for key in symbols:
        if not key.startswith("__pyx_gb_"):
            continue
        # A coroutine's ordinal follows its wrapper's. The trailing generator
        # number is a module-wide serial that shifts when a routine is inserted.
        scope, ordinal = re.fullmatch(r"__pyx_gb_(.+_)(\d+)generator\d*", key).groups()
        if scope.endswith("_22_async_connect_handler_"):
            parent = "MQTTClient._async_connect_handler"
            name = parent + ".genexpr" + {"2": "1", "5": "2"}[ordinal]
        else:
            prefix = "__pyx_pw_" + scope + str(int(ordinal) - 1)
            candidates = [
                value
                for symbol, value in wrappers.items()
                if symbol.startswith(prefix)
                and not symbol[len(prefix)].isdigit()
                and (
                    value not in NESTED.values()
                    or scope.endswith(("_do_reconnect_", "_process_api_request_"))
                )
            ]
            if len(candidates) != 1:
                raise ValueError(f"Ambiguous owner for {key}: {candidates}")
            name = candidates[0]
        result[key] = ("body", name)
    if len(set(result.values())) != len(result):
        raise ValueError("Duplicate decoded MQTT routine")
    return result


@dataclass(frozen=True)
class Routine:
    symbol: str = ""
    va: str = ""
    size: int | None = None
    export_line: int | None = None
    c_line: int | None = None
    literals: Counter[bytes] = field(default_factory=Counter)


def literal_counts(code, strings):
    """Compare named module-state references by content despite Cython renumbering."""
    pattern = r"__pyx_mstate_global_static\s*\.\s*__pyx_(?:n|kp)_[su]_(\w+)"
    return Counter(strings[name] for name in re.findall(pattern, code))


def compare_literals(before, after):
    if not before.symbol or not after.symbol:
        return ""
    if before.literals.keys() != after.literals.keys():
        return "set changed"
    return "same" if before.literals == after.literals else "counts changed"


def index(directory, expected):
    from elftools.elf.elffile import ELFFile

    raw = (directory / "mqtt.so").read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"Unexpected mqtt.so in {directory}")
    elf = ELFFile(io.BytesIO(raw))
    symbols = {s.name: s for s in elf.get_section_by_name(".symtab").iter_symbols()}
    rodata = elf.get_section_by_name(".rodata")
    constants = rodata.data()
    strings = {}
    for key, sym in symbols.items():
        if key.startswith("__pyx_k_"):
            offset = sym["st_value"] - rodata["sh_addr"]
            end = offset + sym["st_size"]
            if not 0 <= offset < end <= len(constants):
                raise ValueError(f"Expected a constant in .rodata for {key}")
            strings[key.removeprefix("__pyx_k_")] = constants[offset:end]
    declarations = {}
    for unit in elf.get_dwarf_info().iter_CUs():
        for die in unit.get_top_DIE().iter_children():
            attrs = die.attributes
            if (
                die.tag == "DW_TAG_subprogram"
                and "DW_AT_name" in attrs
                and "DW_AT_decl_line" in attrs
            ):
                declarations[attrs["DW_AT_name"].value.decode()] = attrs["DW_AT_decl_line"].value
    exports = {}
    for filename in ("decompiled.c", "coroutines.c"):
        path = directory / filename
        lines = path.read_text(encoding="utf-8").splitlines()
        for key, (line, chunk) in HELPERS["decompiled_chunks"](path).items():
            address = int(lines[line - 2].split()[-1], 16) - 0x100000
            if "FAILED:" in chunk or "DECOMPILATION FAILED" in chunk:
                continue
            # Ghidra can mention nested generators in a wrapper's variable comments.
            code = re.sub(r"/\*.*?\*/", "", chunk, flags=re.DOTALL)
            exports[key] = (line, address, code)

    rows = {}
    for key, identity in identities(symbols).items():
        exported = re.sub(r"\.isra\.\d+$", "", key)
        line, address, chunk = exports[exported]
        if address != symbols[key]["st_value"]:
            raise ValueError(f"Failed export or address mismatch for {key}")
        rows[identity] = Routine(
            key,
            hex(address),
            symbols[key]["st_size"],
            line,
            declarations[exported],
            literal_counts(chunk, strings),
        )

    for (role, name), body in rows.items():
        if role != "body":
            continue
        owner, nested, _ = name.partition(".genexpr")
        caller = "implementation" if owner in NESTED.values() else "wrapper"
        if nested:
            caller = "body"
        parent = rows[caller, owner].symbol
        code = exports[parent][-1]
        if not re.search(r"\b" + re.escape(body.symbol) + r"\b", code):
            raise ValueError(f"Missing Ghidra reference from {owner} to {body.symbol}")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Parent directory of 2.1.1/ and 2.1.3/")
    parser.add_argument("csv", type=Path, help="Output routine inventory")
    args = parser.parse_args()
    package = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    changes = package["usb_2.1.1_to_usb_2.1.3"]["changed_entries"]
    entry = next(x for x in changes if x["path"] == MODULE)
    old = index(args.root / "2.1.1", entry["old"]["sha256"])
    new = index(args.root / "2.1.3", entry["new"]["sha256"])
    for rows, count in ((old, 87), (new, 89)):
        if Counter(role for role, _ in rows) != {
            "wrapper": count,
            "implementation": 4,
            "body": 40 if count == 87 else 41,
        }:
            raise ValueError("Incomplete MQTT export")

    with args.csv.open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(
            [
                "method",
                "role",
                "file",
                "presence",
                "named_literal_refs",
                "elf_va_211",
                "elf_va_213",
                "bytes_211",
                "bytes_213",
                "line_211",
                "line_213",
                "generated_c_line_211",
                "generated_c_line_213",
                "symbol_211",
                "symbol_213",
            ]
        )
        for key in sorted(old.keys() | new.keys(), key=lambda k: (k[1], k[0])):
            role, name = key
            filename = "coroutines.c" if role == "body" else "decompiled.c"
            before = old.get(key, Routine())
            after = new.get(key, Routine())
            presence = "added" if key not in old else "removed" if key not in new else "both"
            writer.writerow(
                [
                    name,
                    role,
                    filename,
                    presence,
                    compare_literals(before, after),
                    before.va,
                    after.va,
                    before.size,
                    after.size,
                    before.export_line,
                    after.export_line,
                    before.c_line,
                    after.c_line,
                    before.symbol,
                    after.symbol,
                ]
            )


if __name__ == "__main__":
    main()
