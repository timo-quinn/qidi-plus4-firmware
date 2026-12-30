"""Checks for the published comparison that need neither firmware nor Ghidra."""

import csv
import json
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "analysis/firmware/2.1.3"
normalize = runpy.run_path(str(ROOT / "tools/Compare-QidiController.py"))["normalize"]


def test_relocation_preserves_label_targets_and_string_contents():
    old = "if (x) goto LAB_00120100;\nLAB_00120100: use(0x189000, 0);"
    new = "if (x) goto LAB_00120500;\nLAB_00120500: use(0x189008, 0);"
    expected = normalize(old, b"box\0", 0x189000)
    assert normalize(new, b"box\0", 0x189008) == expected
    assert normalize(new, b"task\0", 0x189008) != expected
    assert normalize(new.replace(", 0", ", 1"), b"box\0", 0x189008) != expected
    redirected = new.replace("goto LAB_00120500", "goto LAB_00120504")
    assert normalize(redirected, b"box\0", 0x189008) != expected


def test_wrapper_index_agrees_with_reviewed_deltas():
    with (EVIDENCE / "controller-wrappers.csv").open(encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    summary = json.loads((EVIDENCE / "controller-diff.json").read_text(encoding="utf-8"))
    counts = summary["wrappers"]
    assert len(rows) == len({r["symbol"] for r in rows}) == counts["total"]
    assert sum(r["normalized_match"] == "yes" for r in rows) == counts["normalized_matches"]
    assert sum(r["bytes_211"] != r["bytes_213"] for r in rows) == counts["size_changes"]
    unexplained_by_inlining = {
        r["method"]
        for r in rows
        if r["normalized_match"] == "no"
        and not r["inline_instances_added"]
        and not r["inline_instances_removed"]
    }
    assert unexplained_by_inlining == {"load_config", "MultiColorController.get_status"}


def test_status_delta_preserves_boolean_and_integer_types():
    status = json.loads((EVIDENCE / "controller-diff.json").read_text(encoding="utf-8"))[
        "get_status"
    ]
    old, new = (status["versions"][v] for v in ("2.1.1", "2.1.3"))
    assert old["initialized_keys"] == new["initialized_keys"] == new["fallback_keys"]
    assert old["initialized_normalized_sha256"] == new["initialized_normalized_sha256"]
    added = {r["key"]: r["default"] for r in status["added_before_initialization"]}
    assert set(added) == set(new["fallback_keys"]) - set(old["fallback_keys"])
    assert added.pop("extruder_limit_state") is False
    assert len(added) == 6
    assert all(type(value) is int and value == 0 for value in added.values())
