"""Stock 2.1.3 local user controls. Keep keyboard input out of reports and catalogues."""

import re
import uuid

PAGES = (88, 89, 90, 91, 92, 93)
NAME = r"[a-zA-Z0-9_.-]{1,64}"


def valid(view):
    if view is None:
        return True
    if not isinstance(view, dict) or set(view) != {"route", "revision", "names"}:
        return False
    names = view["names"]
    return bool(
        isinstance(view["route"], str)
        and re.fullmatch(r"tmp[a-z0-9_]{8}", view["route"])
        and isinstance(view["revision"], str)
        and re.fullmatch("[a-f0-9]{32}", view["revision"])
        and isinstance(names, list)
        and len(names) <= 32
        and all(isinstance(name, str) and re.fullmatch(NAME, name) for name in names)
        and names == sorted(set(names))
    )


class View:
    def __init__(self):
        self.shown = None
        self.offset = 0
        self.clear()

    def clear(self):
        self.target = self.form = self.field = self.pending = None
        self.entries = ["", ""]
        self.until = 0
        self.failed = False

    def ready(self):
        first, second = self.entries
        if self.form == 90:
            return bool(
                re.fullmatch(NAME, first)
                and first not in self.shown["names"]
                and first.lower() not in ("_api_key_", "_trusted_user_")
                and len(second) >= 15
            )
        return self.form == 91 and bool(self.target) and first == second and len(first) >= 15

    def update(self, page, widget, keyboard, catalog, stamp, panel):
        view = catalog.accounts
        if page == 62:
            self.clear()
            self.offset = 0
            self.shown = view
            return 88, None
        if page == 88:
            if widget == 8:
                self.clear()
            if widget == 6:
                return 62, None
            return (89 if widget == 8 else 88), None
        if self.pending:
            accepted = catalog.response == [self.pending, "accepted"]
            if stamp < self.until and (
                catalog.response[:1] != [self.pending] or accepted and view == self.shown
            ):
                return page, None
            failed = not accepted or stamp >= self.until
            self.clear()
            self.failed = failed
            return (88 if failed else 89), None
        if view != self.shown or (page != 89 and stamp >= self.until):
            self.clear()
            self.offset = 0
            return 89, None
        names = view["names"]
        if page == 89:
            if widget == 15:
                return 62, None
            if widget == 14:
                self.offset = 0
            if widget == 16 and self.offset:
                self.offset -= 6
            if widget == 17 and self.offset + 6 < len(names):
                self.offset += 6
            if widget == 12 and len(names) < 32:
                self.form = 90
                self.until = stamp + 120
                return 90, None
            if widget in range(12) and self.offset + widget % 6 < len(names):
                self.target = names[self.offset + widget % 6]
                self.form = 91 if widget < 6 else 93
                self.until = stamp + (120 if widget < 6 else 30)
                return self.form, None
            return 89, None
        if page == 92:
            if keyboard is not None:
                if keyboard[:3] != bytes([112, self.form, self.field]) or not re.fullmatch(
                    rb"[ -~]{1,63}", keyboard[3:]
                ):
                    self.clear()
                    return 89, None
                value = keyboard[3:].decode("ascii")
                if self.form == 90 and self.field == 8 and not re.fullmatch(NAME, value):
                    value = ""
                self.entries[self.field - 8] = value
                return self.form, None
            if widget == (0 if self.form == 90 else 1):
                return self.form, None
            return page, None
        if (page == 93 and widget == 1) or (page in (90, 91) and widget == 6):
            self.clear()
            return 89, None
        if page in (90, 91) and widget in (8, 9):
            self.field = widget
            self.entries[widget - 8] = ""
            return 92, None
        if page == 93 and widget == 0:
            action = "account-delete"
            args = {"username": self.target}
        elif page == 90 and widget == 7 and self.ready():
            action = "account-create"
            args = {"username": self.entries[0], "password": self.entries[1]}
        elif page == 91 and widget == 10 and self.ready():
            action = "account-reset"
            args = {"username": self.target, "new_password": self.entries[0]}
        else:
            return page, None
        self.clear()
        self.pending = uuid.uuid4().hex
        self.until = stamp + 5
        return page, [self.pending, stamp, panel, action, view["revision"], args]

    def lines(self, page, view):
        if page == 88:
            yield 't6.txt="Check users"' if self.failed else 't6.txt="Local"'
            yield "vis gm0,0"
            yield "vis b7,0"
            yield "vis b9,0"
        elif page == 89:
            self.shown = view
            names = view["names"]
            self.offset = min(self.offset, max(0, (len(names) - 1) // 6) * 6)
            for i in range(6):
                index = self.offset + i
                name = names[index] if index < len(names) else ""
                yield f't{i}.txt="{name}"'
                for field in (f"t{i}", f"b{i}", f"b{i + 6}"):
                    yield f"vis {field},{int(bool(name))}"
            for button, active in ((16, self.offset > 0), (17, self.offset + 6 < len(names))):
                yield f"b{button}.picc={310 if active else 311}"
                yield f"b{button}.picc2={309 if active else 311}"
            yield f"vis b12,{int(len(names) < 32)}"
            yield "vis b13,0"
            yield "vis gm0,0"
        elif page in (90, 91):
            for i, text in enumerate(self.entries):
                value = text if page == 90 and i == 0 else "********" if text else ""
                yield f'b{i + 8}.txt="{value}"'
            yield f"b7.picc={312 if self.ready() else 313}"
            yield f"tsw b{7 if page == 90 else 10},{int(self.ready())}"
