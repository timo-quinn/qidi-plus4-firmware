"""ColPic 3 for the paired 272-pixel preview. Conversion runs only in the bridge."""

import base64
import io
import re
import struct
import tempfile
import zlib
from collections import Counter
from itertools import groupby
from pathlib import Path

SIDE = 272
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


def convert(data):
    """Reject corrupt or oversized previews without rejecting the selected job."""
    from PIL import Image

    if not 0 < len(data) <= 384 * 1024 or not data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8")):
        return b""
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
            w, h = image.size
            if max(w, h) > 1024 or getattr(image, "is_animated", False):
                return b""
            scale = SIDE / max(w, h)
            size = (max(1, round(w * scale)), max(1, round(h * scale)))
            resized = image.convert("RGBA").resize(size)
            canvas = Image.new("RGB", (SIDE, SIDE))
            canvas.paste(resized, ((SIDE - size[0]) // 2, (SIDE - size[1]) // 2), resized)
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


class Publisher:
    """The bridge converts only the selected revision, keeping one transient image."""

    def __init__(self, folder):
        try:
            from PIL import Image

            Image.preinit()
        except ImportError as exc:
            raise ValueError("Panel thumbnails require Pillow in the bridge environment") from exc
        self.folder = folder
        self.last = None

    def refresh(self, library, media):
        request = read(self.folder / "preview.request", 32)
        if request == self.last or not re.fullmatch(b"[a-f0-9]{32}", request):
            return
        picture = b""
        for source in (library, media.library if media and media.online else None):
            if source is None:
                continue
            with source.connect() as db:
                rows = db.execute(
                    "SELECT image FROM previews WHERE job=? AND length(image)<=? "
                    "ORDER BY (width=272 AND height=272) DESC,width*height DESC LIMIT 4",
                    (request.decode("ascii"), 384 * 1024),
                ).fetchall()
            for (image,) in rows:
                picture = convert(image)
                if picture:
                    break
            if picture:
                break
        replace(self.folder / "preview.colpic", request + picture)
        self.last = request


def valid(image):
    """Check the complete run stream before sending even the first serial fragment."""
    if not 48 <= len(image) <= MAX_IMAGE or len(image) % 4 or image.translate(None, ALPHABET):
        return False
    data = base64.b64decode(image.translate(DECODE))
    version, w, h, marker, size, length, reserved, flags = struct.unpack_from("<8I", data)
    end = 32 + size + length
    if (
        (version, w, h, marker, reserved, flags) != (3, SIDE, SIDE, MAGIC, 0, 0)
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
    return pixels == SIDE * SIDE


class Transfer:
    """One selected revision. Only fixed commands and ColPic symbols reach the UART."""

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
                data = read(self.folder / "preview.colpic", 32 + MAX_IMAGE)
            except OSError:
                return 0
            if not data.startswith(self.key):
                return 0
            image = data[32:]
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
