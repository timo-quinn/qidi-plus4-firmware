#!/usr/bin/env python3
"""Prepare Ghidra exports and compare the two official Plus4 USB xindi executables."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import struct
import subprocess
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parents[1] / "analysis/firmware/2.1.3"
ELF_PATH = "/root/xindi/build/xindi"
VERSIONS = ("2.1.1", "2.1.3")
PRIORITY = re.compile(
    r"(?:check_network|print_log|print_moonraker_users|print_config|print_system_time|"
    r"get_linux_uptime_str|resolve_host_with_timeout|runPeriodicReport|"
    r"QRCodeUtils::(?:generateCommonHeaders|reportDevice)|PrinterDataManager::"
    r"(?:PrinterDataManager|stopP2P|saveUserInfo|tryStartP2PConfig|triggerClearUserInfo)|"
    r"main$|p2pLogCallback)"
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def identities(symbols):
    """One entry per address. Keep aliases together and distinguish repeated local names."""
    grouped = defaultdict(list)
    for name, address, _, _ in symbols:
        grouped[address].append(name)
    occurrences = Counter()
    entries = {}
    for address in sorted(grouped):
        names = tuple(sorted(grouped[address]))
        primary = names[0]
        entries[primary, occurrences[primary]] = address
        occurrences[primary] += 1
    return entries


def export_order(symbols, demangler):
    names = "".join(row[0] + "\n" for row in symbols)
    pretty = subprocess.check_output([demangler], input=names.encode()).decode().splitlines()
    order = []
    for (_, va, _, binding), name in zip(symbols, pretty, strict=True):
        rank = 0 if PRIORITY.match(name) else 2 if binding == "STB_WEAK" else 1
        order.append((rank, va))
    return list(dict.fromkeys(va for _, va in sorted(order)))


def read_export(path):
    lines = {}
    failures = set()
    current = None
    line = ""
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if line.startswith("/* ELF VA "):
                current = int(line.split()[3], 16)
                if current in lines:
                    raise ValueError(f"Duplicate export at {current:#x} in {path}")
                lines[current] = number
            if line.startswith("/* FAILED:"):
                failures.add(current)
    if line.strip() != f"/* Successful {len(lines) - len(failures)}/{len(lines)} */":
        raise ValueError(f"Incomplete Ghidra export {path}")
    return lines, failures


def literal_refs(code, va, rodata, base):
    """Adjacent AArch64 ADRP and ADD using the page register, pointing into .rodata."""
    words = (word for (word,) in struct.iter_unpack("<I", code))
    refs = {}
    for i, (page, add) in enumerate(pairwise(words)):
        if page & 0x9F000000 != 0x90000000 or add & 0xFFC00000 != 0x91000000:
            continue
        if page & 31 != (add >> 5) & 31:
            continue
        pages = ((page >> 5 & 0x7FFFF) << 2) | (page >> 29 & 3)
        if pages & 0x100000:
            pages -= 0x200000
        pos = ((va + 4 * i) & ~4095) + pages * 4096 + (add >> 10 & 4095) - base
        if 0 <= pos < len(rodata):
            end = rodata.find(b"\0", pos)
            if end >= pos + 2 and re.fullmatch(rb"[\x20-\x7e\t\n\r]+", rodata[pos:end]):
                refs[i * 4 + 4] = rodata[pos:end]
    return refs


def direct_calls(code, va):
    """Return direct BL sites and targets, including negative displacements."""
    for i, (word,) in enumerate(struct.iter_unpack("<I", code)):
        if word >> 26 == 0b100101:
            delta = word & 0x3FFFFFF
            if delta & 0x2000000:
                delta -= 0x4000000
            site = va + i * 4
            yield site, site + delta * 4


class Image:
    def __init__(self, directory, expected):
        from elftools.elf.elffile import ELFFile

        self.directory = directory
        binary = directory / "xindi"
        self.sha = digest(binary)
        if self.sha != expected:
            raise ValueError(f"Unexpected USB executable in {directory}")
        with binary.open("rb") as stream:
            elf = ELFFile(stream)
            index = elf.get_section_index(".text")
            text = elf.get_section(index)
            self.base = text["sh_addr"]
            self.text = text.data()
            rodata = elf.get_section_by_name(".rodata")
            self.robase = rodata["sh_addr"]
            self.rodata = rodata.data()
            self.symbols = [
                (s.name, s["st_value"], s["st_size"], s["st_info"]["bind"])
                for s in elf.get_section_by_name(".symtab").iter_symbols()
                if s["st_info"]["type"] == "STT_FUNC" and s["st_shndx"] == index and s["st_size"]
            ]
            plt = elf.get_section_by_name(".plt")["sh_addr"]
            dyn = elf.get_section_by_name(".dynsym")
            self.targets = {
                plt + 32 + i * 16: dyn.get_symbol(reloc["r_info_sym"]).name
                for i, reloc in enumerate(elf.get_section_by_name(".rela.plt").iter_relocations())
            }
            self.targets[elf.get_section_by_name(".init")["sh_addr"]] = ".init"
        self.entries = identities(self.symbols)
        self.targets.update({va: key for key, va in self.entries.items()})
        self.sizes = {va: size for _, va, size, _ in self.symbols}
        if any(size != self.sizes[va] for _, va, size, _ in self.symbols):
            raise ValueError("Inconsistent sizes for aliased functions")

    def code(self, va):
        start = va - self.base
        return self.text[start : start + self.sizes[va]]

    def literals(self, va):
        return literal_refs(self.code(va), va, self.rodata, self.robase)

    def calls(self, va):
        return [
            (site - va, self.targets.get(target, target - va))
            for site, target in direct_calls(self.code(va), va)
        ]

    def coverage(self):
        lines, failures = read_export(self.directory / "decompiled.c")
        retry, missed = read_export(self.directory / "retry.c") if failures else ({}, set())
        if set(lines) != self.sizes.keys() or set(retry) != failures or missed:
            raise ValueError("Incomplete coverage of named .text entries")
        self.lines = {va: ("decompiled.c", line) for va, line in lines.items()}
        self.lines.update({va: ("retry.c", line) for va, line in retry.items()})
        filenames = ["decompiled.c", "retry.c"] if failures else ["decompiled.c"]
        return {
            "sha256": self.sha,
            "text_bytes": len(self.text),
            "function_symbols": len(self.symbols),
            "distinct_entries": len(lines),
            "first_pass_successes": len(lines) - len(failures),
            "retry_successes": [hex(va) for va in retry],
            "local_exports_sha256": {name: digest(self.directory / name) for name in filenames},
        }


# Reviewed entry points. Shared functions are identified by their 2.1.1 address.
BASELINE = {
    0x4D64CC: "main",
    0x5C4F74: "open_update_device",
    0x5C8B64: "open_bind_thread",
    0x4D6164: "runPeriodicReport",
    0x56490C: "json_parse",
    0x719198: "PrinterDataManager::parseConfigItem",
    0x72A8C4: "PrinterDataManager::parseMoonrakerDatabase",
    0x755A7C: "QRCodeUtils::reportDevice",
    0x755A00: "reportDevice success callback",
    0x755A4C: "reportDevice error callback",
    0x77DC24: "Http::priv::http_perform",
    0x753AD0: "QRCodeUtils::generateCommonHeaders",
    0x7563A0: "QRCodeUtils::generateQRCodeData",
    0x77C7A0: "Http::priv constructor",
    0x721788: "PrinterDataManager::startSSE callback",
    0x709DF4: "PrinterDataManager constructor",
    0x709DC8: "Binding observer",
    0x72043C: "PrinterDataManager::saveUserInfo",
    0x721274: "PrinterDataManager::getUserBindingState",
    0x70AD64: "PrinterDataManager::tryStartP2PConfig",
    0x70C404: "PrinterDataManager::notifyObservers",
    0x7208D4: "PrinterDataManager::clearUserInfo",
    0x725BAC: "PrinterDataManager::saveMqttConfig",
    0x7A8770: "P2PManager::initialize",
    0x7A8D40: "P2PManager::stop",
    0x7A8DCC: "P2PManager::stopInternal",
    0x7A0FC0: "P2P::start",
    0x7A0D38: "p2pLogCallback",
    0x7ABB98: "P2P static initializer",
    0x76F308: "tjc_event_clicked_handler",
    0x62BD50: "print_log",
    0x629EBC: "check_network_log",
    0x62926C: "Old system resolver",
    0x62951C: "Old TCP check",
    0x5C32E8: "get_delay",
}
ADDITIONS = {
    0x728DBC: "Clear-user observer",
    0x72B66C: "PrinterDataManager::triggerClearUserInfo",
    0x72B734: "PrinterDataManager::stopP2P",
    0x634268: "get_linux_uptime_str",
    0x634984: "print_config",
    0x634BD8: "print_system_time",
    0x634EF0: "print_moonraker_users",
    0x639784: "check_network",
    0x634764: "resolve_host_with_timeout",
    0x6345C8: "Resolver worker",
    0x6363A8: "System DNS lookup",
    0x6365C0: "Read active nameservers",
    0x636790: "Per-server DNS lookup",
    0x636C10: "Physical link check",
    0x636F7C: "Ping statistics",
    0x63748C: "TCP check",
    0x637A50: "UDP check",
    0x63815C: "Wireless link report",
    0x639568: "HTTP Date extraction",
}


def compare(old, new, output):
    summary = {
        "path": ELF_PATH,
        "inputs": {v: image.coverage() for v, image in zip(VERSIONS, (old, new), strict=True)},
        "scope": "Nonempty STT_FUNC entries in .text. Each address uses the first sorted alias and occurrence in address order.",
        "inventory": "xindi-routines.csv",
    }
    counts = Counter()
    records = []
    reviewed = {}
    for key in sorted(old.entries.keys() | new.entries.keys()):
        left = old.entries.get(key)
        right = new.entries.get(key)
        label = BASELINE.get(left) or ADDITIONS.get(right)
        offsets = []
        if left is None:
            result = "added"
        elif right is None:
            result = "removed"
        elif old.sizes[left] != new.sizes[right]:
            result = "size changed"
        else:
            result = "same size"
            if old.code(left) == new.code(right):
                counts["identical_bytes"] += 1
            if old.calls(left) != new.calls(right):
                counts["different_direct_calls"] += 1
            before, after = old.literals(left), new.literals(right)
            offsets = sorted(
                off for off in before.keys() | after.keys() if before.get(off) != after.get(off)
            )
            if offsets:
                counts["different_ascii_references"] += 1
        counts[result] += 1
        if not label:
            if offsets or result == "size changed":
                raise ValueError(f"Unreviewed change at {key}")
            continue
        reviewed[key] = label
        row = {"routine": label, "comparison": result}
        for suffix, va, image in (("211", left, old), ("213", right, new)):
            row["elf_va_" + suffix] = hex(va) if va else ""
            row["bytes_" + suffix] = image.sizes.get(va, "")
            row["export_" + suffix], row["line_" + suffix] = image.lines.get(va, ("", ""))
            row["changed_literal_sites_" + suffix] = " ".join(hex(va + off) for off in offsets)
        records.append(row)
    if len(records) != len(BASELINE) + len(ADDITIONS):
        raise ValueError("Missing reviewed function")
    summary["entry_counts"] = {
        k: counts[k] for k in ("added", "removed", "size changed", "same size")
    }
    summary["within_same_size"] = {
        k: counts[k]
        for k in ("identical_bytes", "different_direct_calls", "different_ascii_references")
    }
    output.mkdir(parents=True, exist_ok=True)
    with (output / summary["inventory"]).open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(records, key=lambda r: r["routine"]))
    summary["direct_calls"] = {
        version: selected_calls(image, reviewed)
        for version, image in zip(VERSIONS, (old, new), strict=True)
    }
    summary["p2p_start_options"] = {
        version: p2p_options(image, image.entries[old.targets[0x7A0FC0]])
        for version, image in zip(VERSIONS, (old, new), strict=True)
    }
    return summary


def selected_calls(image, reviewed):
    """Keep only direct call sites relevant to the reviewed paths."""
    targets = {"pthread_create", "getaddrinfo", "__res_nquery", "__res_ninit", "system"}
    calls = {}
    for key, name in sorted(reviewed.items(), key=lambda pair: pair[1]):
        va = image.entries.get(key)
        if va is None:
            continue
        out = defaultdict(list)
        for offset, symbol in image.calls(va):
            label = reviewed.get(symbol) or (symbol if symbol in targets else None)
            if label == "system" and name != "print_log":
                continue
            if label == "PrinterDataManager::notifyObservers" and name not in {
                "PrinterDataManager::saveUserInfo",
                "PrinterDataManager::triggerClearUserInfo",
            }:
                continue
            if label:
                out[label].append(hex(va + offset))
        if out:
            calls[name] = dict(out)
    return calls


def p2p_options(image, va):
    config = next(v for v in image.literals(va).values() if v.startswith(b"(ForwardSpeed)"))
    return {name.decode(): int(n) for name, n in re.findall(rb"\((\w+)\)\{(\d+)\}", config)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Parent of 2.1.1/ and 2.1.3/")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--prepare", action="store_true", help="Generate addresses.txt in each directory"
    )
    mode.add_argument("--retry", action="store_true", help="List failed addresses for -noanalysis")
    mode.add_argument("--out", type=Path, help="Write the reviewed CSV and JSON after both passes")
    parser.add_argument("--demangler", default="llvm-cxxfilt", help="LLVM demangler for --prepare")
    args = parser.parse_args()
    package = json.loads((EVIDENCE / "comparison.json").read_text(encoding="utf-8"))
    changes = package["usb_2.1.1_to_usb_2.1.3"]["changed_entries"]
    entry = next(x for x in changes if x["path"] == ELF_PATH)
    images = [
        Image(args.root / v, entry[side]["sha256"])
        for v, side in zip(VERSIONS, ("old", "new"), strict=True)
    ]
    if args.out:
        evidence = compare(*images, args.out)
        (args.out / "xindi-diff.json").write_text(
            json.dumps(evidence, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        return

    for image in images:
        if args.prepare:
            addresses = export_order(image.symbols, args.demangler)
            path = image.directory / "addresses.txt"
        else:
            lines, failures = read_export(image.directory / "decompiled.c")
            if lines.keys() != image.sizes.keys():
                raise ValueError("Ghidra address list does not match xindi")
            addresses = [v for v in lines if v in failures]
            path = image.directory / "retry-addresses.txt"
        path.write_text("".join(f"{va:#x}\n" for va in addresses), encoding="ascii", newline="\n")


if __name__ == "__main__":
    main()
