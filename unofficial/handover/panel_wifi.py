"""Opt-in WPA2-Personal onboarding for a dedicated, initially empty wlan0."""

import contextlib
import hashlib
import ipaddress
import re
import socket
import tempfile
import time
import uuid
from pathlib import Path

ENDPOINT = "/run/wpa_supplicant/wlan0"
MAX_ROWS = 50


def check(ok):
    if not ok:
        raise ValueError("Wireless setup unavailable")


def safe_name(value):
    return (
        isinstance(value, str)
        and value.strip() == value
        and re.fullmatch(r"[A-Za-z0-9 _+.,()@#&/-]{1,32}", value) is not None
    )


def names(rows):
    result = []
    for line in rows.split("\n")[1:]:
        fields = line.split("\t")
        if (
            len(fields) == 5
            and "[WPA2-PSK-CCMP]" in fields[3]
            and "[ESS]" in fields[3]
            and safe_name(fields[4])
            and fields[4] not in result
        ):
            result.append(fields[4])
            if len(result) == MAX_ROWS:
                break
    return result


def valid(snapshot):
    return snapshot is None or (
        isinstance(snapshot, dict)
        and snapshot.keys() - {"forget"} == {"id", "names", "available", "connected"}
        and type(snapshot.get("forget", False)) is bool
        and re.fullmatch("[a-f0-9]{32}", snapshot["id"])
        and isinstance(snapshot["names"], list)
        and len(snapshot["names"]) <= MAX_ROWS
        and all(safe_name(name) for name in snapshot["names"])
        and type(snapshot["available"]) is bool
        and (snapshot["connected"] is None or safe_name(snapshot["connected"]))
    )


class Link:
    """Keep the command socket separate from unsolicited scan events."""

    def __init__(self, sock):
        self.sock = sock

    def receive(self):
        data = self.sock.recv(65536)
        check(0 < len(data) < 65536)
        return data.decode("ascii").rstrip("\n")

    def ask(self, command):
        self.sock.settimeout(0.75)
        data = command.encode("ascii")
        check(self.sock.send(data) == len(data))
        return self.receive()

    def run(self, command):
        check(self.ask(command) == "OK")

    def status(self):
        return dict(line.split("=", 1) for line in self.ask("STATUS").splitlines() if "=" in line)

    def empty(self):
        return self.ask("LIST_NETWORKS").splitlines() == ["network id / ssid / bssid / flags"]


@contextlib.contextmanager
def link(work, *, monitor=False):
    with tempfile.TemporaryDirectory(dir=work) as directory:
        path = Path(directory) / "w"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.bind(str(path))
                sock.connect(ENDPOINT)
                channel = Link(sock)
                if monitor:
                    channel.run("ATTACH")
                try:
                    yield channel
                finally:
                    if monitor:
                        with contextlib.suppress(OSError, ValueError):
                            channel.run("DETACH")
        finally:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()


def disconnected(status):
    return (
        status.get("wpa_state") in {"DISCONNECTED", "INACTIVE", "SCANNING"} and "id" not in status
    )


class Controller:
    def __init__(self, work, save, *, forget=False):
        self.work = work
        self.save = save
        self.forget = forget
        self.profile = None
        self.snapshot = None
        self.panel = None
        self.until = 0

    def owned(self, cmd, status):
        number, name = status.get("id", ""), status.get("ssid")
        if not (
            self.forget
            and status.get("wpa_state") == "COMPLETED"
            and re.fullmatch("[0-9]{1,9}", number)
            and safe_name(name)
        ):
            return None
        rows = cmd.ask("LIST_NETWORKS").splitlines()
        if len(rows) != 2 or rows[1].split("\t") != [number, name, "any", "[CURRENT]"]:
            return None
        marker = cmd.ask(f"GET_NETWORK {number} id_str")
        if not re.fullmatch(r'"plus4-panel-(session|saved)-[a-f0-9]{32}"', marker):
            return None
        if "-saved-" in marker and not self.save:
            return None
        return number, name, marker

    def remove(self, panel, request, guard):
        scan, self.snapshot = self.snapshot, None
        check(
            scan
            and scan["forget"]
            and self.profile
            and self.panel == panel
            and request == scan["id"]
            and time.monotonic() < self.until
        )
        with link(self.work) as cmd:
            guard()
            check(self.owned(cmd, cmd.status()) == self.profile)
            number, _, marker = self.profile
            cmd.run("REMOVE_NETWORK " + number)
            if "-saved-" in marker:
                cmd.run("SAVE_CONFIG")

    def scan(self, request, panel):
        self.snapshot = None
        with link(self.work) as cmd, link(self.work, monitor=True) as monitor:
            cmd.run("SCAN")
            deadline = time.monotonic() + 6
            while True:
                remaining = deadline - time.monotonic()
                check(remaining > 0)
                monitor.sock.settimeout(remaining)
                event = monitor.receive()
                if event.startswith("<3>CTRL-EVENT-SCAN-RESULTS"):
                    break
                check("CTRL-EVENT-SCAN-FAILED" not in event)
            rows = cmd.ask("SCAN_RESULTS")
            check(rows.startswith("bssid / frequency / signal level / flags / ssid"))
            status = cmd.status()
            active = status.get("ssid") if status.get("wpa_state") == "COMPLETED" else None
            available = disconnected(status) and cmd.empty()
            self.profile = self.owned(cmd, status)
            found = names(rows)
            if self.profile:
                found = [active] + [name for name in found if name != active][: MAX_ROWS - 1]
            self.panel = panel
            self.until = time.monotonic() + 120
            self.snapshot = {
                "id": request,
                "names": found,
                "forget": self.profile is not None,
                "available": available,
                "connected": active if safe_name(active) else None,
            }

    def join(self, panel, request, index, key, guard):
        scan, self.snapshot = self.snapshot, None
        check(
            scan
            and scan["available"]
            and self.panel == panel
            and request == scan["id"]
            and time.monotonic() < self.until
            and type(index) is int
            and 0 <= index < len(scan["names"])
            and isinstance(key, str)
            and re.fullmatch("[a-f0-9]{64}", key)
        )
        name = scan["names"][index]
        with link(self.work) as cmd:
            check(disconnected(cmd.status()) and cmd.empty())
            guard()
            number = cmd.ask("ADD_NETWORK")
            check(re.fullmatch("[0-9]{1,9}", number))
            complete = False
            try:
                scope = "saved" if self.save else "session"
                for option in (
                    f'id_str "plus4-panel-{scope}-{uuid.uuid4().hex}"',
                    "ssid " + name.encode("ascii").hex(),
                    "proto RSN",
                    "key_mgmt WPA-PSK",
                    "pairwise CCMP",
                    "psk " + key,
                ):
                    cmd.run(f"SET_NETWORK {number} {option}")
                guard()
                cmd.run("ENABLE_NETWORK " + number)
                deadline = time.monotonic() + 15
                while True:
                    status = cmd.status()
                    guard()
                    check(time.monotonic() < deadline)
                    if status.get("wpa_state") == "COMPLETED":
                        check(status.get("id") == number and status.get("ssid") == name)
                        if status.get("ip_address"):
                            ip = ipaddress.IPv4Address(status["ip_address"])
                            if not (
                                ip.is_link_local
                                or ip.is_unspecified
                                or ip.is_loopback
                                or ip.is_multicast
                                or ip.is_reserved
                            ):
                                break
                    time.sleep(0.5)
                if self.save:
                    cmd.run("SAVE_CONFIG")
                complete = True
                self.snapshot = {**scan, "names": [name], "available": False, "connected": name}
                self.until = time.monotonic() + 120
            finally:
                if not complete:
                    cmd.run("REMOVE_NETWORK " + number)


PAGES = (22, 23, 24, 27, 111)


def keyboard(port, first):
    # Page 23 emits the originating list widget on page 22. Consume exactly
    # one bounded frame and never attach its contents to a session report.
    packet = first
    deadline = time.monotonic() + 0.25
    while packet and len(packet) < 69 and not packet.endswith(b"\xff\xff\xff"):
        check(time.monotonic() < deadline)
        part = port.read(1)
        if not part:
            break
        packet += part
    check(packet.endswith(b"\xff\xff\xff") and not port.in_waiting)
    return packet[:-3]


class View:
    def __init__(self):
        self.route = ""
        self.revision = None
        self.rows = None
        self.offset = 0
        self.selected = None
        self.pending = None
        self.until = 0

    def update(self, page, widget, entry, catalog, stamp, panel, ready):
        scan = catalog.wifi
        if (
            page == 62
            or (page == 22 and widget == 6 and not self.pending)
            or (page == 27 and widget == 0)
        ):
            if not ready:
                return page, None
            self.rows = self.revision = self.selected = None
            self.offset = 0
            self.route = catalog.wifi_route
            self.pending = uuid.uuid4().hex
            self.until = stamp + 12
            return 22, [self.pending, stamp, panel, "wifi-scan", None]
        if page == 22 and widget == 10:
            return 62, None
        if self.pending:
            if catalog.response[:1] == [self.pending]:
                accepted = catalog.response[1:] == ["accepted"]
                request, self.pending = self.pending, None
                if page == 24:
                    return (62 if accepted else 27), None
                if page == 111:
                    if accepted and ready:
                        return self.update(62, 8, None, catalog, stamp, panel, ready)
                    return 27, None
                if not accepted or not scan or scan["id"] != request:
                    return 27, None
                self.revision = request
                self.rows = scan
                self.until = stamp + 115
            elif stamp >= self.until:
                self.pending = None
                return 27, None
            return page, None
        if page == 27:
            return page, None
        if not scan or self.rows != scan or stamp >= self.until or not ready:
            return 27, None
        if page == 22:
            names = scan["names"]
            if widget == 17 and not self.offset and scan.get("forget"):
                return 111, None
            if widget == 7 and self.offset:
                self.offset -= 5
            elif widget == 8 and self.offset + 5 < len(names):
                self.offset += 5
            elif widget in range(11, 16) and scan["available"]:
                index = self.offset + widget - 11
                if index < len(names):
                    self.selected = index
                    return 23, None
        if page == 111:
            if widget == 1:
                return 22, None
            if widget == 0 and scan.get("forget"):
                self.pending = uuid.uuid4().hex
                self.until = stamp + 10
                return 111, [self.pending, stamp, panel, "wifi-forget", self.revision]
        if page == 23:
            if widget == 0:
                self.selected = None
                return 22, None
            if entry is not None:
                if entry[:3] != bytes([112, 22, 11 + self.selected % 5]) or not re.fullmatch(
                    rb"[ -~]{8,63}", entry[3:]
                ):
                    return 27, None
                name = self.rows["names"][self.selected].encode("ascii")
                key = hashlib.pbkdf2_hmac("sha1", entry[3:], name, 4096, 32).hex()
                self.pending = uuid.uuid4().hex
                self.until = stamp + 30
                return 24, [
                    self.pending,
                    stamp,
                    panel,
                    "wifi-join",
                    self.revision,
                    [self.selected, key],
                ]
        return page, None

    def lines(self, page, opening):
        if page == 23 and opening:
            yield f't0.txt="{self.rows["names"][self.selected]}"'
        if page != 22:
            return
        yield f"vis b17,{int(bool(self.rows and self.rows.get('forget') and not self.offset))}"
        yield f"vis gm0,{int(bool(self.pending))}"
        names = self.rows["names"] if self.rows else []
        for index in range(5):
            number = index + 1
            name = names[self.offset + index] if self.offset + index < len(names) else ""
            enabled = name and self.rows["available"]
            yield f'wifit{number}.txt="{name}"'
            yield f"wifi{number}.picc={86 if enabled else 85 if name else 84}"
            yield f"wifi{number}.picc2={87 if enabled else 85 if name else 84}"
        for widget, enabled in ((7, self.offset > 0), (8, self.offset + 5 < len(names))):
            yield f"b{widget}.picc={86 if enabled else 85}"
            yield f"b{widget}.picc2={88 if enabled else 85}"
