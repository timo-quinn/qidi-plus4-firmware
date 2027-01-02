"""2.1.3 Network and Server views for operator-provisioned broker regions."""

import re
import uuid

PAGES = (63, 108, 109, 110)


def valid(view):
    if view is None:
        return True
    if not isinstance(view, dict) or set(view) != {
        "route",
        "names",
        "region",
        "enabled",
        "online",
        "busy",
        "token",
    }:
        return False
    names = view["names"]
    return bool(
        isinstance(names, list)
        and 1 <= len(names) <= 32
        and names[0] == "default"
        and all(
            isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", name) for name in names
        )
        and len(names) == len(set(names))
        and view["region"] in names
        and all(type(view[k]) is bool for k in ("enabled", "online", "busy"))
        and (not view["online"] or view["enabled"])
        and isinstance(view["route"], str)
        and re.fullmatch(r"tmp[a-z0-9_]{8}", view["route"])
        and isinstance(view["token"], str)
        and re.fullmatch("[a-f0-9]{32}", view["token"])
    )


class View:
    def __init__(self):
        self.shown = None
        self.offset = 0
        self.pending = None
        self.target = None
        self.until = 0

    def network(self, view):
        self.shown = view
        yield f"vis b10,{int(view is not None)}"
        enabled = bool(view and view["enabled"])
        yield f"vis b21,{int(enabled)}"
        if view:
            yield f"b10.picc={248 if enabled else 249}"
            yield f"b10.picc2={245 if enabled else 247}"
            yield f"b21.picc={249 if enabled else 245}"

    def rows(self, view):
        self.shown = view
        names = view["names"]
        yield "vis t3,0"
        for button, active in ((7, self.offset > 0), (8, self.offset + 5 < len(names))):
            yield f"b{button}.picc={254 if active else 253}"
            yield f"b{button}.picc2={252 if active else 253}"
        for row in range(5):
            index = self.offset + row
            name = names[index] if index < len(names) else " "
            main, pressed = (
                (254, 252) if name == view["region"] else (253, 251) if name != " " else (250, 250)
            )
            yield f'servert{row + 1}.txt="{name}"'
            yield f"server{row + 1}.picc={main}"
            yield f"server{row + 1}.picc2={pressed}"

    def update(self, source, widget, catalog, stamp, panel):
        view = catalog.mqtt
        enabled = view["enabled"]
        if self.pending:
            matched = catalog.response[:1] == [self.pending]
            if stamp < self.until and not matched:
                return source, None
            self.pending = None
            if source == 108:
                ok = (
                    matched
                    and stamp < self.until
                    and catalog.response[1:] == ["accepted"]
                    and view["online"]
                    and not view["busy"]
                    and view["region"] == self.target
                )
                return (109 if ok else 110), None
            return source, None
        if source in (109, 110):
            if widget == 0:
                self.offset = 0
                return (63 if enabled else 62), None
            return source, None
        if source == 63 and (not enabled or widget == 9):
            return 62, None
        if source == 62 and widget == 21 and enabled:
            self.offset = 0
            return 63, None
        if self.shown != view or view["busy"]:
            return source, None
        target = None
        if source == 62 and widget == 10:
            action = "mqtt-disconnect" if enabled else "mqtt-connect"
        elif source == 63:
            names = view["names"]
            if widget == 6:
                self.offset = 0
            elif widget == 7 and self.offset:
                self.offset -= 5
            elif widget == 8 and self.offset + 5 < len(names):
                self.offset += 5
            elif widget in range(10, 15) and self.offset + widget - 10 < len(names):
                target = names[self.offset + widget - 10]
            if not target:
                return 63, None
            action = "mqtt-region"
        else:
            return source, None
        self.pending = uuid.uuid4().hex
        self.target = target
        self.until = stamp + 15
        return (108 if target else 62), [self.pending, stamp, panel, action, view["token"], target]
