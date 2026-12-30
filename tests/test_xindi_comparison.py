"""Offline checks for xindi comparison evidence. No vendor binary is required."""

import csv
import json
import runpy
import struct
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "analysis/firmware/2.1.3"
TOOL = runpy.run_path(str(ROOT / "tools/Compare-QidiXindi.py"))


def test_aliased_entry_and_repeated_local():
    entries = TOOL["identities"](
        [
            ("init", 24, 4, "STB_LOCAL"),
            ("ctor2", 12, 4, "STB_GLOBAL"),
            ("ctor1", 12, 4, "STB_GLOBAL"),
            ("init", 8, 4, "STB_LOCAL"),
        ]
    )
    assert entries == {("init", 0): 8, ("ctor1", 0): 12, ("init", 1): 24}


def test_calls_decode_signed_offsets_and_exclude_plain_branches():
    code = struct.pack("<III", 0x94000003, 0x97FFFFFE, 0x14000001)
    assert list(TOOL["direct_calls"](code, 0x1000)) == [(0x1000, 0x100C), (0x1004, 0xFFC)]


def test_literal_uses_instruction_page_and_correct_source_register():
    # ADRP x1, -4096 then ADD x0, x1, 2 at the next page boundary.
    code = struct.pack("<II", 0xF0FFFFE1, 0x91000820)
    read = TOOL["literal_refs"]
    assert read(code, 0x2FFC, b"__old\0", 0x1000) == {4: b"old"}
    assert read(code, 0x2FFC, b"__new\0", 0x1000) == {4: b"new"}
    assert read(code, 0x2FFC, b"__new", 0x1000) == {}
    assert read(struct.pack("<II", 0xF0FFFFE1, 0x91000840), 0x2FFC, b"__new\0", 0x1000) == {}


def test_export_requires_footer_and_distinct_addresses(tmp_path):
    path = tmp_path / "decompiled.c"
    text = "/* ELF VA 0x10 */\n/* FAILED: example */\n"
    for bad in (text, text * 2 + "/* Successful 0/1 */\n"):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            TOOL["read_export"](path)
    path.write_text(text + "/* Successful 0/1 */\n", encoding="utf-8")
    assert TOOL["read_export"](path) == ({16: 1}, {16})


def test_reviewed_xindi_coverage_and_comparison():
    diff = json.loads((OUT / "xindi-diff.json").read_text(encoding="utf-8"))
    package = json.loads((OUT / "comparison.json").read_text(encoding="utf-8"))
    entry = next(
        r for r in package["usb_2.1.1_to_usb_2.1.3"]["changed_entries"] if r["path"] == diff["path"]
    )
    with (OUT / diff["inventory"]).open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert (
        len(rows)
        == len({r["routine"] for r in rows})
        == len(TOOL["BASELINE"]) + len(TOOL["ADDITIONS"])
    )
    counts = diff["entry_counts"]
    assert Counter(r["comparison"] for r in rows)["size changed"] == counts["size changed"] == 11
    assert diff["within_same_size"]["different_direct_calls"] == 0
    for version, side, extra, total in (
        ("2.1.1", "old", "removed", 26248),
        ("2.1.3", "new", "added", 26847),
    ):
        source = diff["inputs"][version]
        assert source["sha256"] == entry[side]["sha256"]
        assert (
            source["first_pass_successes"] + len(source["retry_successes"])
            == source["distinct_entries"]
            == total
        )
        assert counts["size changed"] + counts["same size"] + counts[extra] == total
        suffix = version.replace(".", "")
        sites = [r for r in rows if r["changed_literal_sites_" + suffix]]
        assert len(sites) == diff["within_same_size"]["different_ascii_references"] == 4
        for row in sites:
            start = int(row["elf_va_" + suffix], 16)
            assert all(
                start <= int(s, 16) < start + int(row["bytes_" + suffix])
                for s in row["changed_literal_sites_" + suffix].split()
            )
    old, new = (diff["direct_calls"][v] for v in TOOL["VERSIONS"])
    assert [len(c["main"]["pthread_create"]) for c in (old, new)] == [7, 5]
    assert "reportDevice error callback" not in old
    assert new["reportDevice error callback"]["PrinterDataManager::triggerClearUserInfo"] == [
        "0x776690"
    ]
    assert [diff["p2p_start_options"][v]["ForwardSpeed"] for v in TOOL["VERSIONS"]] == [1000000, 0]
