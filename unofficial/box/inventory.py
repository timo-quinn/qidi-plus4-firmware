"""Manual slicer tool labels for Box configuration and offline replay."""

from __future__ import annotations

import json
import re
from pathlib import Path


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def read_tools(path: Path) -> dict:
    """Validate the complete operator map before using any lane or material."""
    return Inventory(json.loads(path.read_bytes(), object_pairs_hook=unique_keys)).tools


class Inventory:
    """A tool label is valid only while the same spool could have stayed present."""

    def __init__(self, tools):
        if not isinstance(tools, dict) or not 1 <= len(tools) <= 16:
            raise ValueError("Supply a map of one to sixteen tools")
        self.tools = {}
        self.by_slot = {}
        for tool, spool in tools.items():
            if not _matches(r"T(?:[0-9]|1[0-5])", tool):
                raise ValueError("Expected T0 through T15")
            if not isinstance(spool, dict) or spool.keys() - {"slot", "material", "color"}:
                raise ValueError("Expected slot, material and optional color")
            slot = spool.get("slot")
            if not _matches(r"slot(?:[0-9]|1[0-5])", slot) or slot in self.by_slot:
                raise ValueError("Each tool needs a distinct slot0 through slot15")
            if not _matches(r"[A-Za-z0-9][A-Za-z0-9 .+_-]{0,31}", spool.get("material")):
                raise ValueError("Expected a short material label")
            if "color" in spool and not _matches(r"#[0-9a-fA-F]{6}", spool["color"]):
                raise ValueError("Expected an RGB color in #RRGGBB format")
            self.tools[tool] = spool.copy()
            self.by_slot[slot] = tool
        self.confirmed = set()
        self.present = {}
        self.initial = True

    def invalidate(self):
        self.initial = False
        self.confirmed.clear()
        self.present.clear()

    def observe(self, sample, previous):
        """Return lanes that changed, including transitions hidden between polls."""
        changed = set()
        if previous:
            if sample.changes.keys() != previous.changes.keys():
                raise ValueError("Box membership changed")
            for slot, counter in sample.changes.items():
                delta = counter - previous.changes[slot]
                flipped = (slot in sample.lanes) != (slot in previous.lanes)
                if delta < 0 or bool(delta % 2) != flipped:
                    raise ValueError("Lane counters reset or disagree with presence")
                if delta:
                    changed.add(slot)
        self.present = {slot: slot in sample.lanes for slot in sample.changes}
        if self.initial:
            # The operator supplies the map for the first idle, clear snapshot only.
            self.initial = False
            if sample.idle and not sample.paths and not sample.filament:
                self.confirmed.update(self.by_slot.keys() & sample.lanes)
        self.confirmed.difference_update(changed)
        return changed

    def resolve(self, tool, *, confirm=False):
        if not isinstance(tool, str) or tool not in self.tools:
            raise ValueError("Unknown slicer tool")
        slot = self.tools[tool]["slot"]
        if not self.present.get(slot):
            raise ValueError("Mapped lane unavailable")
        if confirm:
            self.confirmed.add(slot)
        if slot not in self.confirmed:
            raise ValueError("Confirm the spool after checking its lane and material")
        return slot

    def report(self):
        result = {}
        for tool, spool in self.tools.items():
            slot = spool["slot"]
            valid = slot in self.confirmed
            result[tool] = {
                "slot": slot,
                "present": self.present.get(slot),
                "confirmed": valid,
                "material": spool["material"] if valid else None,
                "color": spool.get("color") if valid else None,
            }
        return result
