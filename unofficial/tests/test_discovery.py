"""QIDI local printer lookup, tested without sending LAN broadcasts."""

import socket

import pytest

from unofficial.handover import discovery

QUERY = b"mkswifi\r\n"
LAN = "192.168.12.5/24"
PEER = ("192.168.12.17", 49152)


@pytest.mark.parametrize("request_bytes", [QUERY, QUERY + b"\x00" + b"x" * 62])
def test_legacy_and_current_local_lookup(request_bytes):
    responder = discovery.Responder(LAN, "Bench-4", PEER[0])
    packet = responder.reply(request_bytes, PEER, 10)
    # QIDISlicer uses the first and third fields. Studio splits name@model.
    fields = packet.decode("ascii").split(",")
    assert len(fields) == 7
    assert fields[0] == "mkswifi:Bench-4@Plus4"
    assert fields[2] == "192.168.12.5"
    assert fields[1:] == ["", "192.168.12.5", "", "", "0", "0"]
    assert not responder.reply(packet, PEER, 11)


def test_ssh_mode_only_advertises_loopback_to_local_requester():
    responder = discovery.Responder(LAN, "Workshop")
    assert responder.reply(QUERY, PEER, 1) is None
    assert b",127.0.0.1," in responder.reply(QUERY, ("192.168.12.5", 50000), 1)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"mkswifi",
        b"mkswifi\n",
        QUERY + b"\x00",
        QUERY + bytes(62),
        QUERY + bytes(64),
        QUERY + b"x" * 63,
        b"mkswifi:printer,foo,127.0.0.1",
    ],
)
def test_discard_unknown_input(raw):
    assert discovery.Responder(LAN, "Bench", PEER[0]).reply(raw, PEER, 1) is None


def test_invalid_peers_do_not_consume_budget_and_rate_limit_follows_ip():
    responder = discovery.Responder(LAN, "Bench", PEER[0])
    for peer in [("192.168.12.19", 50123), (PEER[0], 53), (PEER[0], 8989)]:
        assert responder.reply(QUERY, peer, 3) is None
    assert responder.reply(QUERY, PEER, 3)
    assert responder.reply(QUERY, (PEER[0], 54000), 3.1) is None
    assert responder.reply(QUERY, (PEER[0], 54000), 4)


@pytest.mark.parametrize(
    "address,peer",
    [
        ("0.0.0.0/0", None),
        ("192.168.1.1/8", None),
        ("192.168.12.255/24", None),
        ("192.168.12.0/24", None),
        ("192.168.12.7", None),
        ("224.0.0.1/24", None),
        ("::1/64", None),
        ("8.8.8.8/24", None),
        ("169.254.1.1/16", None),
        (LAN, "192.168.12.255"),
        (LAN, "192.168.12.0"),
        (LAN, "192.168.13.6"),
        (LAN, "localhost"),
        (LAN, "192.168.12.5"),
    ],
)
def test_require_local_unicast_pair(address, peer):
    with pytest.raises(ValueError):
        discovery.Responder(address, "Bench", peer)


@pytest.mark.parametrize("name", ["", "a" * 33, "Bad@Name", "comma,", "x\r\n", "ü", "x y"])
def test_name_cannot_inject_fields(name):
    with pytest.raises(ValueError):
        discovery.Responder(LAN, name)


def test_real_udp_roundtrip_to_ephemeral_port_on_loopback():
    responder = discovery.Responder("127.0.0.1/8", "Studio")
    with responder.listen(0) as server, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        assert server.getsockname()[0] == "127.0.0.1"
        client.settimeout(2)
        server.settimeout(2)
        client.sendto(QUERY, server.getsockname())
        responder.receive(server)
        assert client.recvfrom(100) == (
            b"mkswifi:Studio@Plus4,,127.0.0.1,,,0,0",
            server.getsockname(),
        )


def test_idle_window_expires_and_releases_listener():
    responder = discovery.Responder("127.0.0.1/8", "Timed")
    with responder.listen(0) as server:
        port = server.getsockname()[1]
        responder.serve(server, 0.02)
    with responder.listen(port) as reopened:
        assert reopened.getsockname()[1] == port


def test_busy_workstation_cannot_extend_window(monkeypatch):
    responder = discovery.Responder("127.0.0.1/8", "Timed")
    times = iter((0, 1, 119, 120))
    monkeypatch.setattr(discovery.time, "monotonic", lambda: next(times))
    calls = []
    monkeypatch.setattr(responder, "receive", lambda sock: calls.append(sock.gettimeout()))
    with responder.listen(0) as server:
        responder.serve(server)
    assert calls == [119, 1]
