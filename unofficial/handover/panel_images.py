"""Paired ColPic and RAM JPEG artwork. Conversion runs only in the bridge."""

import base64
import io
import json
import re
import struct
import tempfile
import time
import zlib
from collections import Counter
from itertools import groupby
from pathlib import Path

SIDE = 272
ICON = 96
BLOCK = 2034
MAX_IMAGE = 200 * 1024
# TJC six-bit symbols start at '0', with '~' replacing the escape character.
ALPHABET = bytes(range(48, 92)) + b"~" + bytes(range(93, 112))
BASE64 = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
SYMBOLS = bytes.maketrans(BASE64, ALPHABET)
DECODE = bytes.maketrans(ALPHABET, BASE64)
MAGIC = 0x05DDC33C


def encode(pixels, width):
    """Encode row-major RGB565 using 32 banks of 32 colours each."""
    if not 0 < width <= SIDE or not 0 < len(pixels) <= width * SIDE or len(pixels) % width:
        raise ValueError("Invalid ColPic dimensions")
    counts = Counter(pixels)
    if len(counts) > 1024:
        # Restrict photos and gradients to 3 red, 4 green, 3 blue bits.
        pixels = [pixel & 0xE79C for pixel in pixels]
        counts = Counter(pixels)
    # Equal frequencies use reverse first appearance on the stock encoder.
    palette = sorted(counts, key=counts.get)[::-1]
    indices = {colour: i for i, colour in enumerate(palette)}
    runs = bytearray()
    bank = 0
    for colour, group in groupby(pixels):
        page, slot = divmod(indices[colour], 32)
        if page != bank:
            runs.append(224 + page)
            bank = page
        left = sum(1 for _ in group)
        while left:
            n = min(left, 255)
            if n <= 6:
                runs.append(n * 32 + slot)
            else:
                runs.extend((slot, n))
            left -= n
    header = struct.pack(
        "<8I", 3, width, len(pixels) // width, MAGIC, 2 * len(palette), len(runs), 0, 0
    )
    raw = header + struct.pack(f"<{len(palette)}H", *palette) + runs
    return base64.b64encode(raw + bytes(3 - len(raw) % 3)).translate(SYMBOLS)


def convert(data, *, icon=False):
    """Reject corrupt or oversized previews without rejecting the selected job."""
    from PIL import Image

    if not 0 < len(data) <= 384 * 1024 or not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8")):
        return b""
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
            w, h = image.size
            if max(w, h) > 1024 or getattr(image, "is_animated", False):
                return b""
            side = ICON if icon else SIDE
            scale = side / max(w, h)
            size = (max(1, round(w * scale)), max(1, round(h * scale)))
            resized = image.convert("RGBA").resize(size)
            canvas = Image.new("RGB", (side, side))
            canvas.paste(resized, ((side - size[0]) // 2, (side - size[1]) // 2), resized)
            if icon:
                # Fit one complete baseline JPEG in a single panel RAM packet.
                for quality in (85, 65, 40, 30, 25):
                    if quality <= 30:
                        canvas = canvas.resize((48, 48)).resize((side, side))
                    buffer = io.BytesIO()
                    canvas.save(buffer, "JPEG", quality=quality, optimize=True)
                    jpeg = buffer.getvalue()
                    if len(jpeg) <= BLOCK and b"\xff\xff\xff" not in jpeg:
                        return jpeg
                return b""
            rgb = canvas.tobytes()
    except (
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
        OverflowError,
        struct.error,
        zlib.error,
        IndexError,
    ):
        return b""
    channels = iter(rgb)
    return encode(
        [
            ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            for r, g, b in zip(channels, channels, channels)
        ],
        SIDE,
    )


def replace(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        source = Path(folder) / "next"
        source.write_bytes(data)
        source.chmod(0o600)
        source.replace(path)


def read(path, limit):
    if path.is_symlink() or not path.is_file():
        return b""
    with path.open("rb") as source:
        data = source.read(limit + 1)
        return data if len(data) <= limit else b""


def plate_key(revision, index):
    # The prefix prevents a delayed default image from matching a plate (or vice versa).
    return f"p{int(index):04d}:{revision}"


def split_key(key):
    match = re.fullmatch(r"(?:p([0-9]{4}):)?([a-f0-9]{32})", key)
    if not match or match[1] == "0000":
        raise ValueError("Invalid panel job key")
    return match[2], str(int(match[1])) if match[1] else None


class Publisher:
    """Keep one temporary response per artwork size, keyed by upload revision."""

    def __init__(self, folder, *, icons=False):
        try:
            from PIL import Image

            Image.preinit()
        except ImportError as exc:
            raise ValueError("Panel thumbnails require Pillow in the bridge environment") from exc
        self.folder = folder
        self.icons = icons
        self.last = {}

    def refresh(self, library, media):
        self.publish(library, media, "preview")
        if self.icons:
            self.publish(library, media, "icon")

    def publish(self, library, media, kind):
        request = read(self.folder / (kind + ".request"), 38)
        if request == self.last.get(kind) or not request:
            return
        try:
            revision, plate = split_key(request.decode("ascii"))
        except ValueError:
            return
        picture = b""
        for source in (library, media.library if media and media.online else None):
            if source is None:
                continue
            side = ICON if kind == "icon" else SIDE
            with source.connect() as db:
                db.execute("BEGIN")
                row = db.execute("SELECT details FROM jobs WHERE id=?", (revision,)).fetchone()
                if not row:
                    continue
                extra = (
                    "" if plate is None or plate == json.loads(row[0]).get("plateindex") else plate
                )
                rows = db.execute(
                    "SELECT image FROM all_previews WHERE job=? AND plate=? AND length(image)<=? "
                    "ORDER BY (width=? AND height=?) DESC,width*height DESC LIMIT 4",
                    (revision, extra, 384 * 1024, side, side),
                ).fetchall()
            for (image,) in rows:
                picture = convert(image, icon=kind == "icon")
                if picture:
                    break
            if picture:
                break
        replace(
            self.folder / ("preview.colpic" if kind == "preview" else "icon.jpg"), request + picture
        )
        self.last[kind] = request


def valid(image, side=SIDE):
    """Check the complete run stream before sending even the first serial fragment."""
    if not 48 <= len(image) <= MAX_IMAGE or len(image) % 4 or image.translate(None, ALPHABET):
        return False
    data = base64.b64decode(image.translate(DECODE))
    version, w, h, marker, size, length, reserved, flags = struct.unpack_from("<8I", data)
    end = 32 + size + length
    if (
        (version, w, h, marker, reserved, flags) != (3, side, side, MAGIC, 0, 0)
        or not 2 <= size <= 2048
        or size % 2
        or len(data) != end + 3 - end % 3
        or any(data[end:])
    ):
        return False
    pixels = base = 0
    runs = iter(data[32 + size : end])
    for code in runs:
        count, slot = divmod(code, 32)
        if count == 7:
            base = slot * 32
            continue
        if base + slot >= size // 2:
            return False
        if not count:
            count = next(runs, 0)
            if not count:
                return False
        pixels += count
    return pixels == side * side


class Transfer:
    """One selected revision. Only fixed commands and ColPic symbols reach the UART."""

    @classmethod
    def qr(cls, folder, revision):
        data = read(folder / ("pair-" + revision), MAX_IMAGE)
        if not valid(data, 256):
            raise ValueError("Invalid pairing artwork")
        transfer = cls.__new__(cls)
        transfer.image = data
        transfer.offset = 0
        transfer.visible = False
        return transfer

    def __init__(self, folder, revision):
        self.folder = folder
        self.key = revision.encode("ascii")
        self.image = None
        self.offset = 0
        self.visible = False
        try:
            if folder.is_symlink():
                self.image = b""
                return
            replace(folder / "preview.request", self.key)
        except OSError:
            self.image = b""

    def send(self, emit):
        if self.visible:
            return 0
        if self.image is None:
            try:
                data = read(self.folder / "preview.colpic", len(self.key) + MAX_IMAGE)
            except OSError:
                return 0
            if not data.startswith(self.key):
                return 0
            image = data[len(self.key) :]
            if image and not valid(image):
                return 0
            self.image = image
        if not self.image:
            return 0
        count = 0
        for _ in range(2):
            chunk = self.image[self.offset : self.offset + 2048]
            if not chunk:
                break
            if not emit(b'cp0.write("' + chunk + b'")'):
                return count
            self.offset += len(chunk)
            count += 1
        if self.offset == len(self.image) and emit(b"vis cp0,1"):
            self.visible = True
            self.image = b""
            count += 1
        return count


def crc16(data):
    value = 0xFFFF
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0xA001 if value & 1 else 0)
    return struct.pack("<H", value)


class InvalidIcon(ValueError):
    pass


def packet(jpeg):
    if (
        not 0 < len(jpeg) <= BLOCK
        or not jpeg.startswith(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00")
        or b"\xff\xc0\x00\x11\x08\x00\x60\x00\x60\x03" not in jpeg
        or not jpeg.endswith(b"\xff\xd9")
        or b"\xff\xff\xff" in jpeg
    ):
        raise InvalidIcon("Invalid file icon")
    return (
        bytes.fromhex("3aa1bb447ffffe01")
        + struct.pack("<HH", 0, len(jpeg) + 2)
        + jpeg
        + crc16(jpeg)
    )


def upload(port, row, jpeg, interrupted):
    from unofficial.screen.protocol import END

    if type(row) is not int or not 0 <= row < 6:
        raise ValueError("Invalid panel row")
    payload = packet(jpeg)

    def write(data):
        if port.write(data) != len(data):
            raise OSError("Short file icon write")

    if interrupted():
        return False
    try:
        write(f'twfile "ram/file{row}.jpg",{len(jpeg)}'.encode("ascii") + END)
        time.sleep(0.105)
        if interrupted():
            raise ValueError("Interrupted panel RAM write")
        write(payload)
        reply = b""
        until = time.monotonic() + 0.6
        while len(reply) < 8 and time.monotonic() < until:
            byte = port.read(1)
            if not byte:
                break
            reply += byte
            if reply.endswith(END):
                if reply == b"\x05" + END or (reply[0] == 0xFD and len(reply) in (4, 7)):
                    return True
                break
        raise ValueError("Unconfirmed panel RAM write")
    except (ValueError, OSError):
        # End binary mode before the session stops. Never retry an uncertain block.
        write(bytes.fromhex("3aa1bb447ffffe00ffff0000") * 3)
        raise


class Icons:
    """Only one visible row can have a pending RAM transfer."""

    def __init__(self):
        self.view = None
        self.pending = []
        self.visible = False
        self.until = 0

    def refresh(self, folder, rows, port, write, interrupted, quiet):
        from unofficial.screen.protocol import END

        view = (folder.name, rows)
        if folder.is_symlink() or not folder.is_dir():
            return 0
        if self.view != view:
            self.visible = False
            self.view = view
            self.pending = [
                (i, revision.encode("ascii")) for i, (_, revision) in enumerate(rows) if revision
            ]
            for row in range(6):
                write(f'delfile "ram/file{row}.jpg"'.encode("ascii") + END)
            self.request(folder)
            return 6
        count = 0
        if self.pending and quiet and not interrupted():
            row, revision = self.pending[0]
            result = read(folder / "icon.jpg", len(revision) + BLOCK)
            if result.startswith(revision) and result[len(revision) :]:
                try:
                    if not upload(port, row, result[len(revision) :], interrupted):
                        return 0
                except InvalidIcon:
                    pass
                else:
                    count += 2
                    self.visible = True
            if result.startswith(revision) or time.monotonic() >= self.until:
                self.pending.pop(0)
                self.request(folder)
        if self.visible and not interrupted():
            write(b"vis q1,1" + END)
            count += 1
        return count

    def request(self, folder):
        if self.pending:
            replace(folder / "icon.request", self.pending[0][1])
            self.until = time.monotonic() + 8
