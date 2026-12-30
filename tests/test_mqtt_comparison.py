"""Verify the paired Moonraker evidence without shipping any vendor modules."""

import csv
import json
import runpy
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "analysis/firmware/2.1.3"
tool = runpy.run_path(str(ROOT / "tools/Compare-QidiMqtt.py"))
identities = tool["identities"]


def test_named_references_follow_literal_content():
    # 2.1.1 also had a "/moonraker/status" suffix, shifting this symbol's ordinal.
    old = "__pyx_mstate_global_static.__pyx_n_u_moonraker_status_2"
    new = "__pyx_mstate_global_static.\n   __pyx_n_u_moonraker_status"
    counts = tool["literal_counts"]
    before = counts(old, {"moonraker_status_2": b"moonraker_status"})
    after = counts(new, {"moonraker_status": b"moonraker_status"})
    assert before == after == {b"moonraker_status": 1}
    assert counts(new, {"moonraker_status": b"/moonraker/status"}) != before


def test_ordinal_collision_with_nested_helper():
    # 13 is both a 2.1.3 wrapper ordinal and the length of "_do_reconnect".
    client = "9moonraker_10components_4mqtt_10MQTTClient_"
    started = "__pyx_gb_" + client + "14generator3"
    nested = "__pyx_gb_" + client + "13_do_reconnect_2generator39"
    result = identities(
        [
            "__pyx_pw_" + client + "13_handle_started",
            "__pyx_pw_" + client + "13_do_reconnect_1get_and_decrypt",
            started,
            nested,
        ]
    )
    assert result[started] == ("body", "MQTTClient._handle_started")
    assert result[nested] == ("body", "MQTTClient._do_reconnect_1get_and_decrypt")


def test_published_symbols_pair_by_method_and_role():
    with (EVIDENCE / "mqtt-routines.csv").open(encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == len({(r["role"], r["method"]) for r in rows}) == 134
    assert Counter(r["named_literal_refs"] for r in rows) == {
        "same": 119,
        "set changed": 9,
        "counts changed": 3,
        "": 3,
    }
    assert all(bool(r["named_literal_refs"]) == (r["presence"] == "both") for r in rows)
    assert {(r["role"], r["method"]) for r in rows if r["presence"] == "added"} == {
        ("wrapper", "MQTTClient._apply_report_topics"),
        ("wrapper", "MQTTClient._handle_summary_timer"),
        ("body", "MQTTClient._handle_summary_timer"),
    }
    for version, wrappers, bodies in (("211", 87, 40), ("213", 89, 41)):
        entries = [r for r in rows if r[f"symbol_{version}"]]
        assert Counter(r["role"] for r in entries) == {
            "wrapper": wrappers,
            "body": bodies,
            "implementation": 4,
        }
        names = identities([r[f"symbol_{version}"] for r in entries])
        for row in entries:
            assert names[row[f"symbol_{version}"]] == (row["role"], row["method"])
            assert row["file"] == ("coroutines.c" if row["role"] == "body" else "decompiled.c")
            assert int(row[f"elf_va_{version}"], 16) > 0
            assert int(row[f"line_{version}"]) > 0
            assert int(row[f"bytes_{version}"]) > 0


def test_mqtt_inputs_match_reviewed_usb_packages():
    evidence = json.loads((EVIDENCE / "mqtt-diff.json").read_text(encoding="utf-8"))
    comparison = json.loads((EVIDENCE / "comparison.json").read_text(encoding="utf-8"))
    changes = comparison["usb_2.1.1_to_usb_2.1.3"]["changed_entries"]
    mqtt = next(c for c in changes if c["path"] == evidence["module"])
    for version, side in (("2.1.1", "old"), ("2.1.3", "new")):
        assert evidence["inputs"][version]["module_sha256"] == mqtt[side]["sha256"]
    assert {r["name"]: r["value"] for r in evidence["summary_constants"]} == {
        "_SUMMARY_QOS": 1,
        "_SUMMARY_DEBOUNCE_SEC": 1.0,
        "_SUMMARY_PUBACK_TIMEOUT_SEC": 5.0,
        "_SUMMARY_RETRY_INTERVAL_SEC": 5.0,
        "_SUMMARY_RETRY_WINDOW_SEC": 300.0,
    }
