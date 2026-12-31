"""Plus4 events from a stock HMI. Intents are annotations, never executable commands."""

from __future__ import annotations

END = b"\xff\xff\xff"
_MAX_FRAME = 4096
PAGE_QUERY = b"sendme" + END
VERSIONS = {"2.1.1": b"0020101", "2.1.3": b"0020103"}


def check_versions(panel: str, host_ui: str) -> None:
    """Both identities must be supplied independently, even for a host-only update."""
    if panel not in VERSIONS or host_ui not in VERSIONS:
        raise ValueError("Unknown panel or host UI profile")
    if panel != host_ui:
        raise ValueError("Panel and host UI versions differ. Status writes disabled.")


def startup_plan(panel: str, *, host_ui: str | None = None) -> tuple[bytes, ...]:
    """Fixed GLOBAL startup frames for comparison or an explicitly paired bench session."""
    check_versions(panel, panel if host_ui is None else host_ui)
    return (
        b"logo.version.val=" + VERSIONS[panel] + END,
        b"logo.region.val=1" + END,
        b"page 3" + END,
    )


_MAIN = {
    0: "light.toggle",
    1: "network.open",
    2: "motors.off",
    4: "extruder.edit",
    5: "bed.edit",
    6: "chamber.edit",
    34: "control.open",
    35: "files.open",
    36: "adjust.open",
    37: "settings.open",
}
_PRINT = {
    0: "cancel.dialog",
    1: "print.pause_resume",
    2: "flow.edit",
    3: "speed.edit",
    4: "offset.open",
    5: "light.toggle",
    12: "printing.open",
    13: "quiet.toggle",
}
_CONTROL = {
    0: "extruder.edit",
    1: "bed.edit",
    2: "chamber.edit",
    10: "axes.home",
    11: "motors.off",
    14: "y.increase",
    15: "y.decrease",
    16: "x.decrease",
    17: "x.increase",
    18: "z.decrease",
    19: "z.increase",
    20: "extruder.retract",
    21: "extruder.extrude",
    22: "fans.open",
    33: "main.open",
}
_BOX = {1: "control.open", 2: "box.eject", 3: "box.load", 4: "box.unload"}
_CLICKS = {
    3: _MAIN,
    17: _PRINT,
    18: _PRINT,
    19: _PRINT,
    35: _CONTROL,
    36: _CONTROL,
    53: {0: "cancel.confirm", 1: "main.open"},
    114: {
        **_BOX,
        **{16 + i: f"box.select.{i + 1}" for i in range(4)},
        24: "box.retry",
        **{71 + i: "box.rfid" for i in range(4)},
    },
    115: _BOX,
    121: {
        **{3 + i: f"box.select.{i + 1}" for i in range(4)},
        **{7 + i: f"slot.change.{i + 1}" for i in range(4)},
    },
    135: {**{i: f"box.select.{i + 1}" for i in range(4)}, 30: "drying.stop"},
}
_SETTINGS = {
    17: {2: "flow.percent", 3: "speed.percent"},
    35: {
        0: "extruder.target",
        1: "bed.target",
        2: "chamber.target",
        22: "fan0.percent",
        23: "fan2.percent",
        24: "fan3.percent",
    },
}
_NOTICES = {
    0x01: "ack",
    0x86: "sleep",
    0x87: "wake",
    0x88: "ready",
    0x91: "screen.update_page",
    0x92: "network.enter",
    0x93: "network.leave",
    0xF9: "user.enter",
    0xFA: "user.leave",
    0xFC: "qr.leave",
}
_FIXED = {0x65: 4, 0x66: 2, 0x71: 5}


def decode(body: bytes) -> dict:
    """Decode one packet body. Omit keyboard text and other private payloads."""
    if len(body) + len(END) > _MAX_FRAME:
        raise ValueError(f"Panel frame exceeds {_MAX_FRAME} bytes")
    if not body:
        return {"kind": "empty"}
    code = body[0]
    if code in _FIXED and len(body) != _FIXED[code]:
        return {"kind": "malformed", "code": code, "size": len(body)}
    if code == 0x66:
        return {"kind": "page", "page": body[1]}
    if code in (0x65, 0x71):
        page, widget = body[1:3]
        event = {"page": page, "widget": widget}
        if code == 0x65:
            # xindi calls this byte type_id. Preserve it without assuming which
            # edge, if any, should trigger a printer action.
            event.update(kind="touch", type_id=body[3], intent=_CLICKS.get(page, {}).get(widget))
        else:
            # QIDI's page-specific settings do not use Nextion's generic uint32.
            event.update(
                kind="setting",
                value=int.from_bytes(body[3:], "little"),
                intent=_SETTINGS.get(page, {}).get(widget),
            )
        return event
    if code == 0x70:
        return {"kind": "keyboard", "size": len(body) - 1}
    if len(body) == 1 and code in _NOTICES:
        return {"kind": _NOTICES[code]}
    return {"kind": "unknown", "code": code, "size": len(body)}


class PanelDecoder:
    """Decode split or coalesced frames, retaining at most one bounded packet."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, chunk: bytes) -> list[dict]:
        events = []
        for byte in chunk:
            self._buffer.append(byte)
            if len(self._buffer) > _MAX_FRAME:
                self._buffer.clear()
                raise ValueError(f"Panel frame exceeds {_MAX_FRAME} bytes")
            expected = _FIXED.get(self._buffer[0], 0) + len(END)
            if len(self._buffer) < expected:
                continue
            if self._buffer.endswith(END):
                end = len(self._buffer) - len(END)
            elif len(self._buffer) == expected:
                # Only now can we distinguish an early terminator from binary
                # FF fields. Keep any bytes already read from the next packet.
                end = self._buffer.rfind(END)
                if end < 0:
                    continue
            else:
                continue
            events.append(decode(bytes(self._buffer[:end])))
            del self._buffer[: end + len(END)]
        return events

    def finish(self) -> None:
        if self._buffer:
            raise ValueError("Incomplete panel frame")
