"""A disposable supplicant on a private local socket. No wireless interface."""

import hashlib
import os
import socket
import threading
from types import SimpleNamespace

import pytest

from unofficial.handover import panel_wifi as wifi

HEADER = "network id / ssid / bssid / flags\n"
KEY = hashlib.pbkdf2_hmac("sha1", b"example input", b"Shop 1", 4096, 32).hex()


def networks(*names):
    return "bssid / frequency / signal level / flags / ssid\n" + "".join(
        f"02:00:00:00:00:{n:02x}\t2412\t-46\t[WPA2-PSK-CCMP][ESS]\t{name}\n"
        for n, name in enumerate(names)
    )


def test_scan_filters_unsafe_ambiguous_or_unsupported_names():
    rows = networks("Shop 1", "Shop 1", 'a"b', r"a\x1b", "", "very" * 9, " Cafe", "Cafe ")
    rows += networks("open").split("\n", 1)[1].replace("[WPA2-PSK-CCMP]", "")
    rows += networks("enterprise").split("\n", 1)[1].replace("PSK", "EAP")
    assert wifi.names(rows) == ["Shop 1"]


@pytest.mark.parametrize("bad", [b"\xff\xff", b"x" * 64 + b"\xff" * 3, b"\xff" * 3 + b"trailing"])
def test_reject_incomplete_oversized_and_extra_keyboard_bytes(bad):
    from unofficial.screen.session import _Transcript

    port = _Transcript({"events_hex": (b"\x70\x16\x0b" + bad).hex()})
    with pytest.raises(ValueError, match="Wireless setup unavailable"):
        wifi.keyboard(port, port.read(7))


def test_keyboard_at_upper_bound():
    from unofficial.screen.session import _Transcript

    body = b"\x70\x16\x0b" + b"x" * 63
    port = _Transcript({"events_hex": (body + b"\xff" * 3).hex()})
    assert wifi.keyboard(port, port.read(7)) == body


def test_reject_invalid_ssid_in_cached_view():
    scan = {"id": "d" * 32, "names": ['a"\npage 3'], "connected": None, "available": True}
    assert not wifi.valid(scan)
    assert not wifi.valid({**scan, "names": [], "connected": "bad\\path"})
    assert not wifi.valid({**scan, "names": ["x"] * 51})


@pytest.fixture
def radio(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Linux supplicant socket")
    endpoint = str(tmp_path / "wlan0")
    monkeypatch.setattr(wifi, "ENDPOINT", endpoint)
    data = SimpleNamespace(
        log=[],
        replies={
            "SCAN_RESULTS": networks("Shop 1", "Shop 2"),
            "LIST_NETWORKS": HEADER,
            "ADD_NETWORK": "3",
            "STATUS": "wpa_state=DISCONNECTED\n",
        },
        connected="wpa_state=COMPLETED\nid=3\nssid=Shop 1\nip_address=192.0.2.2\n",
    )
    stop = threading.Event()
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.bind(endpoint)
        sock.settimeout(0.1)

        def run():
            monitor = None
            while not stop.is_set():
                try:
                    line, peer = sock.recvfrom(1024)
                except socket.timeout:  # noqa: UP041 - distinct on Python 3.7
                    continue
                cmd = line.decode()
                data.log.append(cmd)
                if cmd == "ATTACH":
                    monitor = peer
                if cmd == "ENABLE_NETWORK 3":
                    data.replies["STATUS"] = data.connected
                sock.sendto(data.replies.get(cmd, "OK\n").encode(), peer)
                if cmd == "SCAN":
                    sock.sendto(b"<3>CTRL-EVENT-SCAN-RESULTS ", monitor)

        worker = threading.Thread(target=run)
        worker.start()
        try:
            yield data
        finally:
            stop.set()
            worker.join()


@pytest.mark.parametrize("save", [True, False])
def test_real_datagrams_use_only_a_scan_bound_psk(tmp_path, radio, save):
    service = wifi.Controller(tmp_path, save)
    service.scan("a" * 32, "panel")
    assert service.snapshot["names"] == ["Shop 1", "Shop 2"]
    service.join("panel", "a" * 32, 0, KEY, lambda: None)
    assert service.snapshot["connected"] == "Shop 1" and not service.snapshot["available"]
    assert "DETACH" in radio.log
    assert ("SAVE_CONFIG" in radio.log) == save
    assert "SET_NETWORK 3 ssid 53686f702031" in radio.log
    assert f"SET_NETWORK 3 psk {KEY}" in radio.log
    assert "SET_NETWORK 3 proto RSN" in radio.log
    assert any(line.startswith('SET_NETWORK 3 id_str "plus4-panel-') for line in radio.log)
    assert not any("example input" in line or "REMOVE" in line for line in radio.log)


@pytest.mark.parametrize(
    "case", ["saved", "busy", "panel", "revision", "index", "bad-key", "stale"]
)
def test_selection_must_still_be_valid(tmp_path, radio, case):
    service = wifi.Controller(tmp_path, False)
    service.scan("a" * 32, "panel")
    if case == "saved":
        radio.replies["LIST_NETWORKS"] += "4\tOffice\tany\t\n"
    if case == "busy":
        radio.replies["STATUS"] = radio.connected
    if case == "stale":
        service.until = 0
    with pytest.raises(ValueError):
        service.join(
            "other" if case == "panel" else "panel",
            "b" * 32 if case == "revision" else "a" * 32,
            -1 if case == "index" else 0,
            KEY + "\n" if case == "bad-key" else KEY,
            lambda: None,
        )
    assert "ADD_NETWORK" not in radio.log


@pytest.mark.parametrize("case", ["psk", "save", "changed", "other"])
def test_remove_only_the_new_profile_on_failure(tmp_path, radio, case):
    service = wifi.Controller(tmp_path, True)
    service.scan("a" * 32, "panel")
    if case == "psk":
        radio.replies[f"SET_NETWORK 3 psk {KEY}"] = "FAIL\n"
    if case == "save":
        radio.replies["SAVE_CONFIG"] = "FAIL\n"
    if case == "other":
        radio.connected = radio.connected.replace("id=3", "id=4")

    def guard():
        if case == "changed" and "ENABLE_NETWORK 3" in radio.log:
            raise ValueError("no longer idle")

    with pytest.raises(ValueError):
        service.join("panel", "a" * 32, 0, KEY, guard)
    assert [c for c in radio.log if c.startswith("REMOVE")] == ["REMOVE_NETWORK 3"]
    assert ("SAVE_CONFIG" in radio.log) == (case == "save")


def test_no_dhcp_timeout_cleans_up_without_persisting(tmp_path, radio, monkeypatch):
    service = wifi.Controller(tmp_path, True)
    radio.connected = radio.connected.replace("192.0.2.2", "169.254.1.9")
    service.scan("a" * 32, "panel")
    now = [service.until - 100]

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(wifi, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance))
    with pytest.raises(ValueError):
        service.join("panel", "a" * 32, 0, KEY, lambda: None)
    assert radio.log[-1] == "REMOVE_NETWORK 3" and "SAVE_CONFIG" not in radio.log
    assert service.snapshot is None


@pytest.mark.parametrize(
    "case", ["session", "saved", "changed", "disabled", "extra", "different", "expired"]
)
def test_forget_only_the_scanned_panel_profile(tmp_path, radio, case):
    save = case != "session"
    service = wifi.Controller(tmp_path, save, forget=case != "disabled")
    marker = '"plus4-panel-' + ("saved" if save else "session") + "-" + "a" * 32 + '"'
    radio.replies.update(
        {
            "LIST_NETWORKS": HEADER + "3\tShop 1\tany\t[CURRENT]\n",
            "STATUS": radio.connected,
            "GET_NETWORK 3 id_str": marker,
        }
    )
    service.scan("a" * 32, "panel")
    if case == "changed":
        radio.replies["GET_NETWORK 3 id_str"] = '"operator"'
    if case == "extra":
        radio.replies["LIST_NETWORKS"] += "4\tOther\tany\t\n"
    if case == "different":
        radio.replies["STATUS"] = radio.connected.replace("Shop 1", "Shop 2")
    if case == "expired":
        service.until = 0
    if case in {"session", "saved"}:
        assert service.snapshot["forget"]
        service.remove("panel", "a" * 32, lambda: None)
        assert ("SAVE_CONFIG" in radio.log) == save
        assert "REMOVE_NETWORK 3" in radio.log
        assert not service.snapshot
    else:
        with pytest.raises(ValueError):
            service.remove("panel", "a" * 32, lambda: None)
        assert not any(line.startswith("REMOVE") for line in radio.log)
