"""Stationary, single-tag reads via standard Klipper SPI and the FM17550 M1 engine."""

from functools import reduce
from operator import xor

COMMAND, IRQ, ERROR, STATUS = 0x01, 0x04, 0x06, 0x08
FIFO, LEVEL, CONTROL, FRAMING = 0x09, 0x0A, 0x0C, 0x0D
MODE, TX_MODE, RX_MODE, TX, ASK = 0x11, 0x12, 0x13, 0x14, 0x15
FIELD_OFF = (TX << 1, 0x80)


def _crc_a(data):
    # ISO/IEC 14443-A frame checksum, low byte first.
    crc = 0x6363
    for value in data:
        crc ^= value
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc.to_bytes(2, "little")


class StationaryReader:
    """One fixed spool operation. No raw RF command or tag write API."""

    def __init__(self, spi, reactor):
        self.spi = spi
        self.reactor = reactor

    def _write(self, register, value):
        self.spi.spi_send([register << 1, value])

    def _read(self, register):
        reply = self.spi.spi_transfer([0x80 | register << 1, 0])
        if not isinstance(reply, dict) or reply.get("oid") != self.spi.get_oid():
            raise ValueError("Wrong Box reader reply")
        data = reply.get("response")
        if not isinstance(data, (bytes, bytearray)) or len(data) != 2:
            raise ValueError("Incomplete Box reader reply")
        return data[1]

    def _wait(self, seconds):
        self.reactor.pause(self.reactor.monotonic() + seconds)

    def _exchange(self, frame, size, *, bits=0, crc=False, authenticate=False):
        self._write(COMMAND, 0)
        self._write(IRQ, 0x7F)
        self._write(LEVEL, 0x80)
        self._write(FRAMING, bits)
        if crc:
            frame += _crc_a(frame)
        for value in frame:
            self._write(FIFO, value)
        self._write(COMMAND, 0x0E if authenticate else 0x0C)
        if not authenticate:
            self._write(FRAMING, 0x80 | bits)
        deadline = self.reactor.monotonic() + 0.1
        for _ in range(32):
            flags = self._read(IRQ)
            if self.reactor.monotonic() >= deadline or flags & 0x03:
                raise ValueError("Box tag transaction failed")
            if flags & (0x10 if authenticate else 0x20):
                break
            self._wait(0.002)
        else:
            raise ValueError("Box tag did not respond")
        if self._read(ERROR):
            raise ValueError("RFID collision or invalid frame")
        if authenticate:
            if not self._read(STATUS) & 0x08:
                raise ValueError("Unsupported spool tag")
            return
        length = size + (2 if crc else 0)
        if self._read(LEVEL) != length or self._read(CONTROL) & 7:
            raise ValueError("Invalid tag response length")
        payload = bytes(self._read(FIFO) for _ in range(length))
        if crc and _crc_a(payload[:size]) != payload[size:]:
            raise ValueError("Invalid tag frame checksum")
        return payload[:size]

    def sample(self):
        # FM17550 v1.0 §§3, 14.3. Reset the field between independent samples.
        try:
            self._write(COMMAND, 0x0F)
            self._wait(0.05)
            if self._read(COMMAND) & 0x1F:
                raise ValueError("Box reader did not reset")
            self._write(MODE, 0x3D)
            self._write(TX_MODE, 0)
            self._write(RX_MODE, 0)
            self._write(ASK, 0x40)
            self._write(TX, 0x83)
            if self._read(TX) & 3 != 3:
                raise ValueError("Box reader field unavailable")
            self._wait(0.01)
            if self._exchange(b"\x26", 2, bits=7) != b"\x04\x00":
                raise ValueError("Expected one Classic 1K spool tag")
            identity = self._exchange(b"\x93\x20", 5)
            if reduce(xor, identity):
                raise ValueError("Invalid tag identity checksum")
            if self._exchange(b"\x93\x70" + identity, 1, crc=True) != b"\x08":
                raise ValueError("Unsupported spool tag selection")
            # Standard spool format only. The chip performs normal Key A
            # authentication for block 4. Never try alternate credentials.
            self._exchange(b"\x60\x04" + b"\xff" * 6 + identity[:4], 0, authenticate=True)
            block = self._exchange(b"\x30\x04", 16, crc=True)
            return identity, block
        finally:
            self.spi.spi_send(list(FIELD_OFF))
            self._write(COMMAND, 0)
            self._write(STATUS, 0)
            self._write(LEVEL, 0x80)
            if self._read(TX) & 3:
                raise ValueError("Could not confirm Box reader field off")
