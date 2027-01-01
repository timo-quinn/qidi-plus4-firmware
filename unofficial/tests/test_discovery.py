"""QIDI local printer lookup, tested without sending LAN broadcasts."""

import socket
import struct
import sys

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


PTR = bytes.fromhex(
    "000000000001000000000000 0a5f6f63746f7072696e74 045f746370 056c6f63616c 00 000c00ff"
)


def records(packet):
    assert len(packet) <= 512
    assert struct.unpack("!6H", packet[:12]) == (0, 0x8400, 1, 1, 0, 3)
    assert packet[12 : len(PTR)] == PTR[12:]
    offset = len(PTR)

    def dns_name():
        nonlocal offset
        parts = []
        while packet[offset]:
            n = packet[offset]
            assert n <= 63
            parts.append(packet[offset + 1 : offset + 1 + n].decode("ascii"))
            offset += 1 + n
        offset += 1
        return ".".join(parts)

    result = {}
    for kind in (12, 33, 16, 1):
        owner = dns_name()
        t, cls, ttl, size = struct.unpack_from("!HHIH", packet, offset)
        assert (t, cls, ttl) == (kind, 1, 10)
        offset += 10
        end = offset + size
        if kind == 12:
            value = dns_name()
        elif kind == 33:
            priority, weight, port = struct.unpack_from("!HHH", packet, offset)
            offset += 6
            value = (priority, weight, port, dns_name())
        elif kind == 16:
            value = []
            while offset < end:
                n = packet[offset]
                value.append(packet[offset + 1 : offset + 1 + n].decode("ascii"))
                offset += 1 + n
        else:
            value = socket.inet_ntoa(packet[offset:end])
            offset = end
        assert offset == end
        result[kind] = (owner, value)
    assert offset == len(packet)
    return result


@pytest.mark.parametrize(
    "client,address,port", [(None, "127.0.0.1", 10088), (PEER[0], "192.168.12.5", 7125)]
)
def test_bonjour_reports_only_authorised_endpoint(client, address, port):
    r = discovery.Bonjour(LAN, "Printer_A", client, port)
    peer = (client or r.local, 49155)
    fields = records(r.reply(PTR, peer, 10))
    service = "_octoprint._tcp.local"
    instance = "Printer_A." + service
    assert fields[12] == (service, instance)
    assert fields[33] == (instance, (0, 0, port, fields[1][0]))
    assert fields[1][1] == address
    assert fields[16] == (instance, ["path=/", "model=Plus4", "version=1.5.0"])
    assert r.reply(PTR, peer, 10.2) is None
    assert r.reply(PTR, (peer[0], 5353), 11)


@pytest.mark.parametrize("port", [-1, 0, True, 65536, 53, 5353, "80"])
def test_reject_unusable_bonjour_endpoint(port):
    with pytest.raises(ValueError):
        discovery.Bonjour(LAN, "Plus4", None, port)


def test_only_answer_exact_stock_bonjour_probe():
    r = discovery.Bonjour(LAN, "x" * 32, PEER[0], 10088)
    for data in (
        QUERY,
        PTR + b"\0",
        PTR[:-1],
        PTR.replace(b"tcp", b"udp"),
        PTR.replace(b"octoprint", b"printer"),
        PTR[:2] + b"\x84" + PTR[3:],
    ):
        assert r.reply(data, PEER, 0) is None
    assert r.reply(PTR, ("192.168.12.4", 49500), 0) is None
    assert r.reply(PTR, (PEER[0], 53), 0) is None
    packet = r.reply(PTR, PEER, 0)
    assert records(packet)[1][1] == "192.168.12.5"
    assert not r.reply(packet, PEER, 2)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux group-specific multicast binding")
@pytest.mark.parametrize("shared_port", [False, True])
def test_bonjour_roundtrip_loopback_only(shared_port):
    from unofficial.handover import octoprint

    r = discovery.Bonjour("127.0.0.1/8", "Bench", None, 10088)
    with r.listen(0) as server, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        group, port = server.getsockname()
        assert group == "224.0.0.251"
        client.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        client.bind(("", port if shared_port else 0))
        client.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("127.0.0.1"))
        client.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 0)
        client.settimeout(2)
        server.settimeout(2)
        client.sendto(PTR, (group, port))
        r.receive(server)
        packet, address = client.recvfrom(512)
        if packet == PTR:  # the client may also see its own question
            packet, address = client.recvfrom(512)
        assert address == ("127.0.0.1", port)
        fields = records(packet)
        assert fields[1][1] == "127.0.0.1" and fields[33][1][2] == 10088
        assert "version=" + octoprint.COMPAT_VERSION in fields[16][1]
