"""Temporary local QIDI slicer discovery for one workstation. No printer access."""

import argparse
import ipaddress
import re
import socket
import struct
import sys
import time

PORT = 8989
QUERY = b"mkswifi\r\n"
PRIVATE = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


class Responder:
    def __init__(self, interface, name, client=None):
        local = ipaddress.IPv4Interface(interface)
        network = local.network
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            raise ValueError("Use a short ASCII printer name without punctuation except - and _")
        peer = ipaddress.IPv4Address(client) if client is not None else local.ip
        if (
            not (network.is_loopback or any(network.subnet_of(n) for n in PRIVATE))
            or network.prefixlen > 30
            or peer not in network
            or (client is not None and peer == local.ip)
            or any(
                ip in (network.network_address, network.broadcast_address)
                for ip in (peer, local.ip)
            )
        ):
            raise ValueError(
                "Expected private IPv4 interface/prefix and optional distinct workstation on that subnet"
            )
        self.local = str(local.ip)
        self.peer = str(peer)
        self.bind_address = self.local if network.is_loopback else ""
        self.address = self.local if client is not None else "127.0.0.1"
        # Legacy identity, address in field three, no hardware or account identifiers.
        self.packet = f"mkswifi:{name}@Plus4,,{self.address},,,0,0".encode("ascii")
        self.next_reply = 0.0

    def matches(self, data):
        # QIDISlicer's fixed-length datagram includes the terminating NUL.
        # Never interpret, retain, log or echo the trailing bytes.
        return data == QUERY or (len(data) == 72 and data.startswith(QUERY + b"\0"))

    def reply(self, data, peer, now):
        host, port = peer
        if host != self.peer or port < 1024 or port == PORT or now < self.next_reply:
            return None
        if not self.matches(data):
            return None
        self.next_reply = now + 0.5
        return self.packet

    def listen(self, port=PORT):
        # Verify local ownership before binding the broadcast receive socket.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as check:
            check.bind((self.local, 0))
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((self.bind_address, port))
            return listener
        except BaseException:
            listener.close()
            raise

    def receive(self, listener):
        data, peer = listener.recvfrom(65535)
        packet = self.reply(data, peer, time.monotonic())
        if packet:
            listener.sendto(packet, peer)

    def serve(self, listener, seconds=120):
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            listener.settimeout(remaining)
            try:
                self.receive(listener)
            except socket.timeout:  # noqa: UP041 - also support Python 3.7-3.9
                return


def label(value):
    return bytes([len(value)]) + value


SERVICE = b"\x0a_octoprint\x04_tcp\x05local\0"
QUESTION = SERVICE + struct.pack("!HH", 12, 255)
LOOKUP = struct.pack("!6H", 0, 0, 1, 0, 0, 0) + QUESTION


def resource(owner, kind, data):
    return owner + struct.pack("!HHIH", kind, 1, 10, len(data)) + data


class Bonjour(Responder):
    """One unicast DNS-SD reply format for the QIDI clients' PTR lookup."""

    def __init__(self, interface, name, client, port):
        super().__init__(interface, name, client)
        if (
            type(port) is not int
            or port == 5353
            or not (1024 <= port <= 65535 or port in (80, 443))
        ):
            raise ValueError("Use the bridge or gateway HTTP port")
        instance = label(name.encode("ascii")) + SERVICE
        host = label(("plus4-" + self.address.replace(".", "-")).encode("ascii")) + b"\x05local\0"
        # The clients read SRV, TXT and IPv4 from this same response.
        # Match the bridge's OctoPrint API compatibility version.
        properties = label(b"path=/") + label(b"model=Plus4") + label(b"version=1.5.0")
        self.packet = (
            struct.pack("!6H", 0, 0x8400, 1, 1, 0, 3)
            + QUESTION
            + resource(SERVICE, 12, instance)
            + resource(instance, 33, struct.pack("!HHH", 0, 0, port) + host)
            + resource(instance, 16, properties)
            + resource(host, 1, socket.inet_aton(self.address))
        )

    def matches(self, data):
        return data == LOOKUP

    def listen(self, port=5353):
        # On Linux share only the group address. QIDISlicer binds the
        # wildcard port and must receive unicast replies on its own socket.
        group = "224.0.0.251"
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif sys.platform == "linux":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("" if hasattr(socket, "SO_EXCLUSIVEADDRUSE") else group, port))
            listener.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                socket.inet_aton(group) + socket.inet_aton(self.local),
            )
            listener.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 255)
            return listener
        except BaseException:
            listener.close()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True, help="Local private IPv4 address/prefix")
    parser.add_argument("--name", required=True, help="Printer name shown to the client")
    parser.add_argument(
        "--client", help="Only on an existing gateway, the workstation IPv4 address"
    )
    parser.add_argument(
        "--bonjour-port",
        type=int,
        help="Answer the slicer Bonjour lookup with this HTTP port instead of the legacy UDP lookup",
    )
    args = parser.parse_args()
    try:
        if args.bonjour_port is None:
            responder = Responder(args.interface, args.name, args.client)
        else:
            responder = Bonjour(args.interface, args.name, args.client, args.bonjour_port)
        with responder.listen() as listener:
            print("Answering QIDI discovery for one workstation for 120 seconds.", flush=True)
            responder.serve(listener)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
