"""Independent wire vectors from synthetic RGB565 images and a page 5 replay."""

import base64
import hashlib
import io
import struct

import pytest

from unofficial.handover import panel_images


def unpack(payload):
    digits = bytes(range(48, 92)) + b"~" + bytes(range(93, 112))
    data = base64.b64decode(
        payload.translate(
            bytes.maketrans(
                digits, b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
            )
        ),
        validate=True,
    )
    version, w, h, marker, size, length, a, b = struct.unpack("<8I", data[:32])
    assert version == 3 and marker == 0x05DDC33C and a == b == 0
    palette = struct.unpack(f"<{size // 2}H", data[32 : 32 + size])
    assert 1 <= len(palette) <= 1024
    stream = iter(data[32 + size : 32 + size + length])
    pixels = []
    bank = 0
    for code in stream:
        count, slot = divmod(code, 32)
        if count == 7:
            bank = slot
        else:
            pixels.extend([palette[bank * 32 + slot]] * (count or next(stream)))
    assert len(pixels) == w * h
    assert data[32 + size + length :] == bytes(3 - (32 + size + length) % 3)
    return pixels


def test_colpic_rgb565_runs_and_palette_banks():
    # SHA-256 of synthetic fixtures encoded by the reference ARM64 library.
    # Include palette ties, bank changes, six/seven-pixel and long runs.
    for width, source, digest in (
        (272, [0] * 272**2, "fd4e5a2d415ae1a9228d73dfb3f01bcda9a07ec7093a54c63c227b1fe298de65"),
        (
            272,
            [0] * 18496 + [0xF800] * 36992 + [0] * 18496,
            "aec0f45da9dd8d26e150b003b0cbecb69c8c711025330784719942d0ac1e0695",
        ),
        (32, list(range(1024)), "e6420ee9783d6d98cd09103836cbe901788d225a888228683b7bbd3c9b507783"),
        (
            32,
            [(i * 73) % 59 for i in range(1024)],
            "a0dc987254771cd202ee00df1f6c8622295c22e3cf6f313a0829e745a6138dfc",
        ),
        (
            16,
            [3] * 7 + [4] * 6 + [1000] * 259,
            "198219fdf3865a2101eaa2123f9f408a0df09adbab1d31de56a8ccc519be7fb3",
        ),
    ):
        payload = panel_images.encode(source, width)
        assert hashlib.sha256(payload).hexdigest() == digest
        assert unpack(payload) == source
    pixels = [0x1234] * 7 + [0x4321] * 6 + list(range(1021)) + [0xFFFF] * 262
    encoded = panel_images.encode(pixels, 8)
    assert unpack(encoded) == pixels
    assert not set(encoded).intersection(b'"\\\xff\r\n')


def test_multicolour_preview_is_bounded():
    pixels = [i % 65536 for i in range(272 * 272)]
    encoded = panel_images.encode(pixels, 272)
    assert len(encoded) <= panel_images.MAX_IMAGE
    actual = unpack(encoded)
    assert len(set(actual)) <= 1024
    assert len(set(actual)) >= 128


def test_single_packet_jpeg_and_crc():
    image = pytest.importorskip("PIL.Image")
    source = io.BytesIO()
    import random

    data = random.Random(14)
    image.frombytes("RGB", (96, 96), bytes(data.randrange(256) for _ in range(96 * 96 * 3))).save(
        source, "PNG"
    )
    jpeg = panel_images.convert(source.getvalue(), icon=True)
    assert image.open(io.BytesIO(jpeg)).size == (96, 96)
    assert 0 < len(jpeg) <= 2034
    assert panel_images.crc16(b"123456789") == b"\x37\x4b"
    wire = panel_images.packet(jpeg)
    assert wire[:10] == bytes.fromhex("3aa1bb447ffffe010000")
    assert int.from_bytes(wire[10:12], "little") == len(jpeg) + 2
    assert wire[12:-2] == jpeg and wire[-2:] == panel_images.crc16(jpeg)
    for bad in (b"page 3", jpeg + b"extra", jpeg[:400] + b"\xff\xff\xff" + jpeg[400:], jpeg * 10):
        with pytest.raises(ValueError):
            panel_images.packet(bad)


@pytest.mark.parametrize(
    "reply", [b"", b"\x04", b"\x24", b"\xfd\x01", b"\x05", b"\xfd\x00\x00\x00"]
)
def test_icon_acknowledgement_or_abort(reply, monkeypatch):
    from unofficial.screen.protocol import END
    from unofficial.screen.session import _Transcript

    image = pytest.importorskip("PIL.Image")
    data = io.BytesIO()
    image.new("RGB", (64, 64)).save(data, "PNG")
    jpeg = panel_images.convert(data.getvalue(), icon=True)
    writes = []
    port = _Transcript({"events_hex": (reply + END if reply else b"").hex()})
    port.write = lambda frame: writes.append(frame) or len(frame)
    monkeypatch.setattr(
        panel_images, "time", type("Clock", (), {"monotonic": lambda: 1, "sleep": lambda _: None})
    )
    assert not panel_images.upload(port, 0, jpeg, lambda: True) and not writes
    if reply in (b"\x05", b"\xfd\x00\x00\x00"):
        assert panel_images.upload(port, 0, jpeg, lambda: False)
        assert len(writes) == 2
    else:
        with pytest.raises(ValueError, match="Unconfirmed"):
            panel_images.upload(port, 0, jpeg, lambda: False)
        assert len(writes) == 3 and writes[-1] == bytes.fromhex("3aa1bb447ffffe00ffff0000") * 3
    assert writes[1] == panel_images.packet(jpeg)


def test_fit_and_center_png_without_stretching():
    image = pytest.importorskip("PIL.Image")
    png = io.BytesIO()
    image.new("RGBA", (160, 80), (255, 0, 0, 255)).save(png, "PNG")
    data = panel_images.convert(png.getvalue())
    assert unpack(data) == [0] * (272 * 68) + [0xF800] * (272 * 136) + [0] * (272 * 68)
    assert not panel_images.convert(png.getvalue()[:36])
    assert not panel_images.convert(b'";page 5\xff\xff\xff')


def test_transfer_yields_between_commands_and_finishes_only_once(tmp_path):
    key = "a" * 32
    transfer = panel_images.Transfer(tmp_path, key)
    payload = panel_images.encode([123, 456] * 36992, 272)
    path = tmp_path / "preview.colpic"
    path.write_bytes(key.encode() + payload)
    sent = []

    def once(command):
        if sent:
            return False
        sent.append(command)
        return True

    assert transfer.send(once) == 1
    assert transfer.offset == 2048
    assert not transfer.visible
    assert not transfer.send(once)

    def chunks(command):
        if command.startswith(b"vis"):
            return False
        sent.append(command)
        return True

    while transfer.send(chunks):
        pass
    assert b"".join(command[11:-2] for command in sent) == payload
    assert not transfer.visible
    assert transfer.send(lambda cmd: cmd == b"vis cp0,1") == 1
    assert transfer.visible
    assert transfer.send(lambda cmd: pytest.fail("repeated")) == 0


def test_invalid_picture_is_not_written_even_with_valid_symbols(tmp_path):
    key = "f" * 32
    transfer = panel_images.Transfer(tmp_path, key)
    picture = panel_images.encode([7] * 272**2, 272)
    for data in (
        b"0" * 96,
        picture[:-4],
        picture[:48] + b"0000" + picture[52:],
        panel_images.encode([1] * 16, 4),
    ):
        (tmp_path / "preview.colpic").write_bytes(key.encode() + data)
        assert not transfer.send(lambda cmd: pytest.fail("sent malformed image"))
    (tmp_path / "preview.colpic").write_bytes(key.encode() + picture)
    assert transfer.send(lambda cmd: True) == 2
