"""Transactional storage for the slicer bridge. Names are labels, never paths."""

import base64
import binascii
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import struct
import tempfile
import time
import uuid
import zipfile
from decimal import Decimal
from pathlib import Path


class Failure(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


RESERVE = 32 * 1024**2
MAX_JOB = 256 * 1024**2


def consumables(value, limit=16):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            raise Failure(400, "Invalid consumable list") from None
    if not (
        isinstance(value, list)
        and len(value) <= limit
        and all(type(v) is int and -1 <= v <= 3 for v in value)
    ):
        raise Failure(400, "Invalid consumable list")
    while value and value[-1] == -1:
        value = value[:-1]
    return value


class Assignment:
    """Bind file tools to commissioned primary lanes for one private SD copy."""

    def __init__(self, state, requested):
        self.lanes = self.profile(state)
        self.requested = tuple(consumables(requested))
        used = [v for v in self.requested if v >= 0]
        if not used or len(set(used)) != len(used) or not set(used) <= set(self.lanes):
            raise Failure(409, "Select distinct commissioned primary lanes")
        self.tools = {i: self.lanes.index(v) for i, v in enumerate(self.requested) if v >= 0}

    @staticmethod
    def profile(state):
        lanes = state.get("lanes")
        if not (
            (state.get("colour") or {}).get("automatic") is True
            and isinstance(lanes, list)
            and 2 <= len(lanes) <= 4
            and all(type(v) is int and 0 <= v <= 3 for v in lanes)
            and len(set(lanes)) == len(lanes)
        ):
            raise Failure(409, "Expected an automatic Box profile")
        return tuple(lanes)

    def verify(self, state):
        if self.profile(state) != self.lanes:
            raise Failure(409, "Box assignment changed")

    @staticmethod
    def file_tools(path):
        """Preview only. Dispatch parses the verified copy again."""
        used = set()
        with path.open("rb") as source:
            for line in iter(lambda: source.readline(65537), b""):
                if len(line) > 65536:
                    return []
                tool = re.fullmatch(rb"[tT]([0-9]|1[0-5])", line.partition(b";")[0].strip())
                if tool:
                    used.add(int(tool[1]))
        return sorted(used)

    def translate(self, path, metadata):
        # Only bare tool commands change. The ordinary SD admission checks
        # still validate the resulting physical sequence and material targets.
        size = path.stat().st_size
        if not 0 < size <= MAX_JOB or shutil.disk_usage(path.parent).free < size + RESERVE:
            raise Failure(507, "Insufficient runtime storage")
        target = path.with_suffix(".mapped.gcode")
        selected = False
        with path.open("rb") as source, target.open("xb") as out:
            for line in iter(lambda: source.readline(65537), b""):
                if len(line) > 65536 or not line.endswith(b"\n") or b"\r" in line[:-2]:
                    raise Failure(400, "Invalid mapped job line")
                command = line.partition(b";")[0].strip()
                if command:
                    if not command.isascii():
                        raise Failure(400, "Expected ASCII commands")
                    tool = re.fullmatch(rb"[tT]([0-9]|1[0-5])", command)
                    if tool:
                        physical = self.tools.get(int(tool[1]))
                        if physical is None:
                            raise Failure(409, "Missing tool assignment")
                        line = line.replace(command, command[:1] + str(physical).encode(), 1)
                        selected = True
                    elif re.match(rb"[TN](?![A-Z_])", command.upper()):
                        raise Failure(400, "Expected unnumbered commands and bare tools")
                    elif not selected and command.split()[0].upper() not in (
                        b"PRINT_START",
                        b"SET_PRINT_STATS_INFO",
                        b"G90",
                        b"M82",
                        b"M83",
                        b"M73",
                    ):
                        raise Failure(409, "Select a tool before motion")
                out.write(line)
            if not selected:
                raise Failure(409, "Missing tool selection")
        metadata.update(consumable=list(self.requested), size=target.stat().st_size)
        return target


def estimate(data):
    """Read the slicer's estimate in seconds without interpreting print commands."""
    for field in (
        rb"total estimated time:",
        rb"estimated printing time \(normal mode\) =",
        rb"model printing time:",
    ):
        match = re.search(
            rb"(?m)^;[^\r\n]{0,128}?" + field + rb"[ \t]*([^;\r\n]{1,48})(?:;|\r?$)", data
        )
        if match:
            duration = re.fullmatch(
                rb"(?:(\d{1,3})d *)?(?:(\d{1,4})h *)?(?:(\d{1,5})m *)?(?:(\d{1,6})s)?",
                match[1].strip(),
            )
            if duration:
                return sum(
                    int(value or 0) * unit
                    for value, unit in zip(duration.groups(), (86400, 3600, 60, 1))
                )
    duration = re.search(rb"(?m)^;TIME:(\d{1,7})\r?$", data)
    return int(duration[1]) if duration else None


def jpeg_size(data):
    """Walk length-delimited header segments up to the first frame."""
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    position = 2
    while position + 4 <= len(data):
        if data[position] != 255:
            break
        marker = data[position + 1]
        if marker in (0xDA, 0xD9):
            break
        if marker == 255:
            position += 1
            continue
        length = int.from_bytes(data[position + 2 : position + 4], "big")
        if length < 2 or position + 2 + length > len(data):
            break
        if marker in (0xC0, 0xC1, 0xC2) and length >= 8:
            height, width = struct.unpack_from(">HH", data, position + 5)
            return width, height
        position += 2 + length
    return None


def preview_size(data):
    if len(data) > 384 * 1024:
        return None
    if data.startswith(b"\xff\xd8"):
        size = jpeg_size(data)
        if size and min(size) > 0 and max(size) <= 1024:
            return size
        return None
    if (
        24 <= len(data) <= 384 * 1024
        and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")
    ):
        w, h = struct.unpack(">II", data[16:24])
        if 0 < w <= 1024 and 0 < h <= 1024:
            return w, h
    return None


def studio_png(data):
    """Studio requests PNG even when the slicer only supplied a JPEG."""
    if data.startswith(b"\x89PNG"):
        return data
    try:
        from PIL import Image
    except ImportError:
        raise Failure(404, "JPEG conversion unavailable") from None
    size = preview_size(data)
    if not size:
        raise Failure(404, "Invalid plate preview")
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
            if image.size != size or getattr(image, "is_animated", False):
                raise Failure(404, "Invalid plate dimensions")
            with image.convert("RGB") as rgb:
                rgb.info.clear()
                output = io.BytesIO()
                rgb.save(output, format="PNG")
                return output.getvalue()
    except (
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
        OverflowError,
        struct.error,
        IndexError,
    ):
        raise Failure(404, "Invalid plate preview") from None


def inspect_job(path):
    """Read bounded slicer comments before translation strips them."""
    with path.open("rb") as stream:
        window = 2 * 1024**2
        size = os.fstat(stream.fileno()).st_size
        if size <= 2 * window:
            data = stream.read(2 * window)
        else:
            # The QIDI presets put some statistics and thumbnails after
            # the model. Never turn a partial line into a field or splice
            # thumbnail fragments across the omitted middle.
            head = stream.read(window).rpartition(b"\n")[0]
            stream.seek(size - window - 1)
            tail = stream.read(window + 1).partition(b"\n")[2]
            data = head + b"\n\n" + tail
    details = {}
    seconds = estimate(data)
    if seconds:
        details["estimated_time"] = seconds
    weight = re.search(
        rb"(?m)^; total filament (?:weight|used) \[g\] [=:] ([0-9., ]{1,256})\r?$", data
    )
    if weight:
        grams = [v.strip() for v in weight[1].split(b",")]
        if len(grams) <= 16 and all(re.fullmatch(rb"\d{1,6}(?:\.\d{1,6})?", v) for v in grams):
            details["filament_weight_total"] = float(sum(Decimal(v.decode()) for v in grams))
    for key in (
        "used_extruders",
        "filament_colour",
        "filament_type",
        "filament_name",
        "curr_bed_type",
    ):
        field = re.search(
            rb"(?m)^; " + key.encode() + rb" = ([a-zA-Z0-9 _.,;#()+/-]{1,256})\r?$", data
        )
        if field:
            details[key] = field[1].decode().strip()
    images = []
    generated = re.search(
        rb"(?m)^; generated by (QIDIStudio|QIDISlicer|OrcaSlicer|PrusaSlicer) ([\w.+-]{1,64})", data
    )
    if generated:
        details.update(slicer=generated[1].decode(), slicer_version=generated[2].decode())
    for key in ("layer_height", "first_layer_height", "nozzle_diameter", "filament_diameter"):
        field = re.search(
            rb"(?m)^; " + key.encode() + rb" = ([0-9]{1,3}(?:\.[0-9]{1,6})?)\r?$", data
        )
        if field:
            details[key] = float(field[1])
    # Index bounded images without decoding pixels or trusting embedded names.
    # Renderers decode pixels only when an image is requested.
    encoded = None
    for line in io.BytesIO(data):
        if len(images) >= 4:
            break
        if not line.startswith(b";"):
            encoded = None
            continue
        line = line[1:].strip()
        if line.startswith((b"thumbnail begin ", b"thumbnail_JPG begin ", b"thumbnail_PNG begin ")):
            encoded = None
            match = re.fullmatch(
                rb"(thumbnail(?:_JPG|_PNG)?) begin (\d{1,4})x(\d{1,4}) (\d{1,6})", line
            )
            if match:
                end = match[1] + b" end"
                width, height, length = map(int, match.groups()[1:])
                if 0 < width <= 1024 and 0 < height <= 1024 and 0 < length <= 512 * 1024:
                    encoded = bytearray()
        elif encoded is not None:
            if line == end:
                if len(encoded) == length:
                    try:
                        preview = base64.b64decode(encoded, validate=True)
                    except binascii.Error:
                        preview = b""
                    if preview_size(preview) == (width, height):
                        images.append((width, height, preview))
                encoded = None
            elif len(encoded) + len(line) <= length:
                encoded.extend(line)
            else:
                encoded = None
    return details, images


def display_time(seconds):
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    duration = " ".join(
        x for x in (f"{hours}h" if hours else "", f"{minutes}m" if minutes else "") if x
    )
    if not duration and seconds:
        duration = f"{seconds}s"
    return duration


def client_plate(metadata):
    seconds = metadata.get("estimated_time", 0)
    grams = metadata.get("filament_weight_total")
    weight = "" if grams is None else f"{int(grams)}g"
    return {
        "plate_index": metadata.get("plateindex", "1"),
        "filament_weight": weight,
        "print_time": display_time(seconds).replace(" ", ""),
        "print_time_seconds": seconds,
        "used_extruders": metadata.get("used_extruders", ""),
        "filament_colour": metadata.get("filament_colour", ""),
        "filament_type": metadata.get("filament_type", ""),
        "bed_type": metadata.get("curr_bed_type", ""),
        "nozzle_diameter": str(metadata.get("nozzle_diameter", "")),
    }


def totals(plates):
    seconds = sum(p.get("estimated_time", 0) for p in plates)
    weights = [
        Decimal(str(p["filament_weight_total"])) for p in plates if "filament_weight_total" in p
    ]
    return seconds, int(sum(weights)) if weights else None


def client_file(metadata, others=()):
    name = metadata["filename"]
    plates = sorted([metadata, *others], key=lambda p: int(p.get("plateindex", "1")))
    seconds, grams = totals(plates)
    return {
        "filepath": "/gcodes/" + name,
        "filename": name.rsplit("/", 1)[-1],
        "extension": Path(name).suffix,
        "plate_count": str(len(plates)),
        "show_filament_weight": "" if grams is None else f"{grams}g",
        "show_print_time": display_time(seconds),
        "plates": [client_plate(p) for p in plates],
        "thumbnails": [
            {"width": image["width"], "height": image["height"], "data_size": image["size"]}
            for image in metadata["thumbnails"]
        ],
        "print_objects": metadata.get("print_objects", []),
    }


def validate_parts(parts):
    if not 1 <= len(parts) <= 16 or not all(
        0 < len(p) <= 255
        and p.strip() == p
        and p not in (".", "..", ".thumbs")
        and p.isprintable()
        and "/" not in p
        and "\\" not in p
        for p in parts
    ):
        raise Failure(400, "Invalid library path")


def relative(value, allow_root=False):
    if not isinstance(value, str):
        raise Failure(400, "Expected a library path")
    if allow_root and value in ("gcodes", "gcodes/"):
        return ""
    if not value.startswith("gcodes/"):
        raise Failure(400, "Expected the gcodes root")
    name = value[7:]
    validate_parts(name.split("/"))
    return name


class Library:
    def __init__(self, runtime, directory=None):
        self.runtime = runtime
        self.root = directory if directory is not None else runtime
        self.path = self.root / "jobs.sqlite3"
        if directory is not None:
            if (
                not hasattr(os, "geteuid")
                or not directory.is_absolute()
                or directory.resolve() != directory
                or not directory.is_dir()
                or directory.stat().st_uid != os.geteuid()
                or directory.stat().st_mode & 0o077
            ):
                raise ValueError("Use a private, owner-only library directory")
            for item in directory.iterdir():
                if (
                    item.name not in {"jobs.sqlite3", "jobs.sqlite3-journal"}
                    or item.is_symlink()
                    or not item.is_file()
                    or item.stat().st_nlink != 1
                    or item.stat().st_uid != os.geteuid()
                ):
                    raise ValueError("Expected a dedicated library directory")
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS folders (name TEXT PRIMARY KEY, modified REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (
                    name TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL, mode TEXT NOT NULL,
                    modified REAL NOT NULL, size INTEGER NOT NULL, digest BLOB NOT NULL,
                    details TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS previews (
                    job TEXT REFERENCES jobs(id) ON DELETE CASCADE,
                    path TEXT PRIMARY KEY, width INTEGER, height INTEGER, image BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS queue (
                    ticket TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id),
                    position INTEGER NOT NULL, added REAL NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    job TEXT REFERENCES jobs(id) ON DELETE CASCADE,
                    position INTEGER, data BLOB NOT NULL, PRIMARY KEY(job, position)
                );
                CREATE TABLE IF NOT EXISTS plates (
                    job TEXT REFERENCES jobs(id) ON DELETE CASCADE,
                    plate TEXT NOT NULL, size INTEGER NOT NULL, digest BLOB NOT NULL,
                    details TEXT NOT NULL, PRIMARY KEY(job, plate)
                );
                CREATE TABLE IF NOT EXISTS plate_chunks (
                    job TEXT, plate TEXT, position INTEGER, data BLOB NOT NULL,
                    PRIMARY KEY(job, plate, position),
                    FOREIGN KEY(job, plate) REFERENCES plates(job, plate) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS plate_previews (
                    job TEXT, plate TEXT, path TEXT PRIMARY KEY,
                    width INTEGER, height INTEGER, image BLOB NOT NULL,
                    FOREIGN KEY(job, plate) REFERENCES plates(job, plate) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS by_plate ON plate_previews(job, plate);
                CREATE VIEW IF NOT EXISTS all_previews AS
                    SELECT job, '' AS plate, path, width, height, image FROM previews
                    UNION ALL SELECT job, plate, path, width, height, image FROM plate_previews;
            """)
            # Preserve existing tickets, including any uncertain dispatch claims.
            db.execute("BEGIN IMMEDIATE")
            if "plate" not in {row[1] for row in db.execute("PRAGMA table_info(queue)")}:
                db.execute("ALTER TABLE queue ADD COLUMN plate TEXT")

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(str(self.path), timeout=2)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def items(self, writable):
        with self.connect() as db:
            return self._items(db, writable)

    @staticmethod
    def _items(db, writable):
        return {
            name: {
                "path": name,
                "modified": modified,
                "size": size,
                "permissions": "rw" if writable else "r",
            }
            for name, modified, size in db.execute(
                "SELECT name,modified,size FROM jobs ORDER BY name"
            )
        }

    def client_files(self, usb=None, *, stats=False):
        # Read names, metadata and preview sizes in one transaction per library.
        files = []
        counts = {}
        seconds = grams = plate_count = 0
        for library in (self, usb):
            if library is None:
                continue
            with library.connect() as db:
                db.execute("BEGIN")
                for name, raw, identity in db.execute(
                    "SELECT name,details,id FROM jobs ORDER BY name"
                ):
                    others = [
                        json.loads(row[0])
                        for row in db.execute("SELECT details FROM plates WHERE job=?", (identity,))
                    ]
                    if not stats:
                        files.append(client_file(library._metadata(db, name, False), others))
                        continue
                    elapsed, weight = totals([json.loads(raw), *others])
                    extension = Path(name).suffix
                    counts[extension] = counts.get(extension, 0) + 1
                    seconds += elapsed
                    grams += weight or 0
                    plate_count += 1 + len(others)
        if not stats:
            return files
        return {
            "root_path": "/gcodes",
            "total_files": sum(counts.values()),
            "total_plates": plate_count,
            "total_print_time_seconds": seconds,
            "total_filament_weight_grams": grams,
            "file_types": counts,
        }

    def metadata(self, name, *, thumbnails=False, plate=None):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._metadata(db, name, thumbnails, plate)

    @staticmethod
    def _metadata(db, name, thumbnails, plate=None):
        row = db.execute(
            "SELECT id,size,modified,details FROM jobs WHERE name=?", (name,)
        ).fetchone()
        if not row:
            raise Failure(404, "Unknown upload")
        identity, size, modified, details = row
        details = json.loads(details)
        extra = ""
        if plate is not None and plate != details.get(
            "plateindex", None if name.lower().endswith(".3mf") else "1"
        ):
            row = db.execute(
                "SELECT size,details FROM plates WHERE job=? AND plate=?", (identity, plate)
            ).fetchone()
            if not row:
                raise Failure(409, "Requested plate unavailable")
            extra = plate
            size, details = row[0], json.loads(row[1])
            if details.get("plateindex") != plate:
                raise Failure(409, "Inconsistent plate metadata")
        images = []
        for path, w, h, n in db.execute(
            "SELECT path,width,height,length(image) FROM all_previews WHERE job=? AND plate=? ORDER BY path",
            (identity, extra),
        ):
            img = {"width": w, "height": h, "size": n}
            if thumbnails:
                img["thumbnail_path"] = path
            else:
                img["relative_path"] = ".thumbs/" + path.rsplit("/", 1)[-1]
            images.append(img)
        if thumbnails:
            return images
        return dict(
            details,
            filename=name,
            uuid=identity,
            size=size,
            modified=modified,
            thumbnails=images,
            file_processors=[],
        )

    def plate_revisions(self, stem, plate):
        # Studio preserves folders after /gcodes/ and strips the trailing .3mf.
        # Also serve basename-only aliases when the match is unambiguous.
        with self.connect() as db:
            for name, revision, details in db.execute("SELECT name,id,details FROM jobs"):
                label = name if "/" in stem else name.rsplit("/", 1)[-1]
                if label.lower().endswith(".3mf"):
                    label = label[:-4]
                if label == stem and (
                    json.loads(details).get("plateindex", "1") == plate
                    or db.execute(
                        "SELECT 1 FROM plates WHERE job=? AND plate=?", (revision, plate)
                    ).fetchone()
                ):
                    yield revision

    def plate_png(self, revision, plate=None):
        with self.connect() as db:
            db.execute("BEGIN")
            job = db.execute("SELECT details FROM jobs WHERE id=?", (revision,)).fetchone()
            if not job:
                raise Failure(404, "No matching revision")
            extra = (
                "" if plate is None or json.loads(job[0]).get("plateindex", "1") == plate else plate
            )
            row = db.execute(
                """SELECT image FROM all_previews WHERE job=? AND plate=?
                   ORDER BY (path LIKE '%.png') DESC, path LIMIT 1""",
                (revision, extra),
            ).fetchone()
            if not row:
                raise Failure(404, "No preview for this upload revision")
        return studio_png(row[0])

    def preview(self, name):
        with self.connect() as db:
            row = db.execute("SELECT image FROM all_previews WHERE path=?", (name,)).fetchone()
            if not row:
                raise Failure(404, "Unknown preview")
            return row[0]

    @staticmethod
    def _save_previews(db, name, identity, images, plate=""):
        folder, slash, _ = name.rpartition("/")
        for i, (width, height, image) in enumerate(images):
            extension = "jpg" if image.startswith(b"\xff\xd8") else "png"
            suffix = f"-p{plate}" if plate else ""
            label = f"{folder}{slash}.thumbs/{identity}{suffix}-{i}.{extension}"
            if plate:
                db.execute(
                    "INSERT INTO plate_previews VALUES (?,?,?,?,?,?)",
                    (identity, plate, label, width, height, image),
                )
            else:
                db.execute(
                    "INSERT INTO previews VALUES (?,?,?,?,?)",
                    (identity, label, width, height, image),
                )

    def collection(self, items, views, stored, target):
        """Package logical library names only. No supplied name is opened as a path."""
        with self.connect() as db:
            db.execute("BEGIN")
            jobs = {
                name: (identity, size)
                for name, identity, size in db.execute("SELECT name,id,size FROM jobs")
            }
            folders = self._folders(db, jobs)
            other = {}
            for job, plate, size in db.execute(
                "SELECT job,plate,size FROM plates ORDER BY job, CAST(plate AS INTEGER)"
            ):
                other.setdefault(job, []).append((plate, size))
        selected = {}
        for item in items:
            if not isinstance(item, str):
                raise Failure(400, "Invalid collection entry")
            root, _, name = item.partition("/")
            name = name.rstrip("/")
            if root == "config":
                if name in views:
                    selected["config/" + name] = views[name]
                elif not name:
                    selected.update({"config/" + k: v for k, v in views.items()})
                else:
                    raise Failure(404, "Unknown configuration view")
            elif root == "gcodes":
                if name:
                    validate_parts(name.split("/"))
                if name in jobs:
                    selected["gcodes/" + name] = jobs[name]
                elif name in folders or not name:
                    for key, entry in jobs.items():
                        if key.rpartition("/")[0] == name:
                            selected["gcodes/" + key] = entry
                else:
                    raise Failure(404, "Unknown file or directory")
            else:
                raise Failure(400, "Expected gcodes or config")
        if not selected:
            raise Failure(400, "Expected at least one saved file")
        entries = []
        for label, entry in selected.items():
            if isinstance(entry, bytes):
                entries.append((label, None, entry, len(entry)))
            else:
                revision, size = entry
                entries.append((label, None, revision, size))
                entries.extend((label, index, revision, n) for index, n in other.get(revision, ()))
        sizes = [item[3] for item in entries]
        total = sum(sizes)
        if (
            total > MAX_JOB
            or shutil.disk_usage(self.runtime).free < total + max(sizes) + 2 * RESERVE
        ):
            raise Failure(507, "Insufficient space or oversized collection")
        compression = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
        seen = set()
        with zipfile.ZipFile(target, "w", compression=compression) as archive:
            for label, index, entry, _ in entries:
                member = label
                if label.lower().endswith(".3mf"):
                    member += f".plate_{index}.gcode" if index else ".gcode"
                parts = member.split("/")[1:]
                validate_parts(parts)
                if (
                    any(re.search(r'[<>:"|?*]', part) or part.endswith(".") for part in parts)
                    or member.casefold() in seen
                ):
                    raise Failure(400, "Ambiguous archive entry")
                seen.add(member.casefold())
                if isinstance(entry, bytes):
                    archive.writestr(member, entry)
                else:
                    with self.select(label[7:], None, entry, plate=index) as source:
                        archive.write(source, member)

    def rescan(self, name):
        """Verify all plates before committing a new set of metadata."""
        with self.connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT id,mode,details FROM jobs WHERE name=?", (name,)).fetchone()
            if not row:
                raise Failure(404, "Unknown upload")
            revision, mode, raw = row
            records = [
                ("", raw),
                *db.execute("SELECT plate,details FROM plates WHERE job=?", (revision,)),
            ]
        translated = mode.startswith("studio/")
        archive = name.lower().endswith(".3mf")
        results = []
        for plate, raw in records:
            with self.select(name, mode, revision, plate=plate or None) as path:
                details, images = inspect_job(path)
                if "/start-auto/" in mode:
                    details["box_tools"] = Assignment.file_tools(path)
            # Neither archive flags nor stripped comments survive translation.
            original = json.loads(raw)
            if translated:
                details = {**original, **details}
            elif archive:
                for key in ("plateindex", "print_objects"):
                    if key in original:
                        details[key] = original[key]
            results.append((plate, json.dumps(details), images))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for plate, fields, images in results:
                if plate:
                    updated = db.execute(
                        "UPDATE plates SET details=? WHERE job=? AND plate=?",
                        (fields, revision, plate),
                    )
                else:
                    updated = db.execute(
                        "UPDATE jobs SET details=? WHERE name=? AND id=?", (fields, name, revision)
                    )
                if updated.rowcount != 1:
                    raise Failure(409, "Upload changed during metadata scan")
                if translated or archive:
                    saved = db.execute(
                        "SELECT width,height,image FROM all_previews WHERE job=? AND plate=? ORDER BY path",
                        (revision, plate),
                    ).fetchall()
                    images = (saved + [img for img in images if img not in saved])[:4]
                if plate:
                    db.execute(
                        "DELETE FROM plate_previews WHERE job=? AND plate=?", (revision, plate)
                    )
                else:
                    db.execute("DELETE FROM previews WHERE job=?", (revision,))
                self._save_previews(db, name, revision, images, plate)
            return self._metadata(db, name, False)

    def stored_size(self):
        with self.connect() as db:
            return db.execute(
                "SELECT COALESCE(SUM(size),0) FROM (SELECT size FROM jobs UNION ALL SELECT size FROM plates)"
            ).fetchone()[0]

    def publish(self, name, path, mode, metadata, others=()):
        details, _ = metadata
        info = path.stat()
        total = info.st_size + sum(p.stat().st_size for p, _ in others)
        images = sum(
            len(img) for _, rows in [metadata, *(m for _, m in others)] for _, _, img in rows
        )
        if (
            not 0 < info.st_size <= total <= MAX_JOB
            or shutil.disk_usage(self.root).free < total + images + RESERVE
        ):
            raise Failure(507, "Insufficient library storage")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            names = {row[0] for row in db.execute("SELECT name FROM jobs")}
            if name in self._folders(db, names):
                raise Failure(409, "Name conflicts with directory")
            if name not in names and len(names) >= 256:
                raise Failure(507, "Inbox full")
            if any(other.startswith(name + "/") or name.startswith(other + "/") for other in names):
                raise Failure(409, "Name conflicts with directory or file")
            if name in names:
                self._unlocked(db, name)
            identity = uuid.uuid4().hex
            db.execute("DELETE FROM jobs WHERE name=?", (name,))
            db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                (name, identity, mode, info.st_mtime, info.st_size, b"", json.dumps(details)),
            )
            self._save_previews(db, name, identity, metadata[1])
            self._write_chunks(db, identity, path)
            for source, (fields, pictures) in others:
                plate = fields["plateindex"]
                if plate == details["plateindex"] or not re.fullmatch("[1-9][0-9]{0,3}", plate):
                    raise Failure(400, "Invalid alternate plate")
                db.execute(
                    "INSERT INTO plates VALUES (?,?,?,?,?)",
                    (identity, plate, source.stat().st_size, b"", json.dumps(fields)),
                )
                self._save_previews(db, name, identity, pictures, plate)
                self._write_chunks(db, identity, source, plate)
            return name in names, identity

    @staticmethod
    def _write_chunks(db, identity, path, plate=None):
        digest = hashlib.sha256()
        key = (identity, plate) if plate else (identity,)
        insert = (
            "INSERT INTO plate_chunks VALUES (?,?,?,?)"
            if plate
            else "INSERT INTO chunks VALUES (?,?,?)"
        )
        with path.open("rb") as source:
            for index, data in enumerate(iter(lambda: source.read(256 * 1024), b"")):
                digest.update(data)
                db.execute(insert, (*key, index, data))
        update = (
            "UPDATE plates SET digest=? WHERE job=? AND plate=?"
            if plate
            else "UPDATE jobs SET digest=? WHERE id=?"
        )
        db.execute(update, (digest.digest(), *key))

    @contextlib.contextmanager
    def select(self, name, mode, expected=None, *, plate=None):
        # Use a read transaction so a replacement cannot mix two revisions.
        with tempfile.TemporaryDirectory(dir=self.runtime) as tmp:
            path = Path(tmp) / "selected.gcode"
            with self.connect() as db:
                db.execute("BEGIN")
                row = db.execute(
                    "SELECT id,mode,size,digest,details FROM jobs WHERE name=?", (name,)
                ).fetchone()
                if row is None:
                    raise Failure(404, "Unknown upload")
                identity, saved_mode, size, checksum, raw = row
                if (expected is not None and identity != expected) or (
                    mode is not None and saved_mode != mode
                ):
                    raise Failure(409, "Upload or print mode changed")
                key = (identity,)
                query = "SELECT data FROM chunks WHERE job=? ORDER BY position"
                if (
                    plate is not None
                    and json.loads(raw).get(
                        "plateindex", None if name.lower().endswith(".3mf") else "1"
                    )
                    != plate
                ):
                    key = (identity, plate)
                    row = db.execute(
                        "SELECT size,digest FROM plates WHERE job=? AND plate=?", key
                    ).fetchone()
                    if not row:
                        raise Failure(409, "Requested plate unavailable")
                    size, checksum = row
                    query = (
                        "SELECT data FROM plate_chunks WHERE job=? AND plate=? ORDER BY position"
                    )
                if not 0 < size <= MAX_JOB or shutil.disk_usage(self.runtime).free < size + RESERVE:
                    raise Failure(507, "Insufficient runtime storage")
                digest = hashlib.sha256()
                with path.open("xb") as target:
                    for (chunk,) in db.execute(query, key):
                        if target.tell() + len(chunk) > size:
                            raise Failure(409, "Corrupt upload")
                        digest.update(chunk)
                        target.write(chunk)
                    if target.tell() != size or digest.digest() != checksum:
                        raise Failure(409, "Corrupt upload")
            yield path

    @staticmethod
    def _unlocked(db, name):
        if db.execute(
            "SELECT 1 FROM queue JOIN jobs ON jobs.id=queue.job WHERE jobs.name=?", (name,)
        ).fetchone():
            raise Failure(409, "Remove queued copies first")

    def delete(self, name):
        return self.delete_many([name])[0]

    def delete_many(self, names):
        if not 1 <= len(names) <= 256 or len(set(names)) != len(names):
            raise Failure(400, "Expected distinct saved jobs")
        changes = []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for name in names:
                self._unlocked(db, name)
                if not db.execute("DELETE FROM jobs WHERE name=?", (name,)).rowcount:
                    raise Failure(404, "Unknown upload")
                changes.append(
                    {
                        "action": "delete_file",
                        "item": {
                            "path": name,
                            "root": "gcodes",
                            "size": 0,
                            "modified": 0,
                            "permissions": "",
                        },
                    }
                )
        return changes

    @staticmethod
    def root_info(writable):
        return {"name": "gcodes", "path": "/gcodes", "permissions": "rw" if writable else "r"}

    @staticmethod
    def _folders(db, names):
        folders = dict(db.execute("SELECT name,modified FROM folders"))
        for name in (*names, *folders):
            parent = name.rpartition("/")[0]
            while parent:
                folders.setdefault(parent, 0)
                parent = parent.rpartition("/")[0]
        return folders

    def folder(self, path, create):
        name = relative(path)
        stamp = time.time() if create else 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            jobs = self._items(db, True)
            folders = self._folders(db, jobs)
            if create:
                if name in folders or any(name == f or name.startswith(f + "/") for f in jobs):
                    raise Failure(409, "Name already occupied")
                if db.execute("SELECT COUNT(*) FROM folders").fetchone()[0] >= 256:
                    raise Failure(507, "Too many folders")
                db.execute("INSERT INTO folders VALUES (?,?)", (name, stamp))
            else:
                if any(f.startswith(name + "/") for f in (*jobs, *folders)):
                    raise Failure(409, "Directory is not empty")
                if not db.execute("DELETE FROM folders WHERE name=?", (name,)).rowcount:
                    raise Failure(404, "Unknown directory")
        return {
            "action": "create_dir" if create else "delete_dir",
            "item": {
                "root": "gcodes",
                "path": name,
                "modified": stamp,
                "size": 0,
                "permissions": "rw" if create else "",
            },
        }

    def transfer(self, source, dest, move, active):
        source, dest = relative(source), relative(dest, True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            jobs = self._items(db, True)
            folders = self._folders(db, jobs)
            if source not in jobs and source not in folders:
                raise Failure(404, "Unknown source")
            if not dest or dest in folders:
                dest = (dest + "/" if dest else "") + source.rsplit("/", 1)[-1]
            if (
                dest in folders
                or any(dest == f or dest.startswith(f + "/") for f in jobs)
                or dest.startswith(source + "/")
            ):
                raise Failure(409, "Destination overlaps an existing item")
            directory = source in folders
            if not directory and source.lower().endswith(".3mf") != dest.lower().endswith(".3mf"):
                raise Failure(400, "Cannot change upload format")
            if not directory and not dest.lower().endswith((".3mf", ".gcode")):
                raise Failure(400, "Invalid job suffix")
            selected = [f for f in jobs if f == source or f.startswith(source + "/")]
            explicit = [
                f
                for (f,) in db.execute("SELECT name FROM folders")
                if f == source or f.startswith(source + "/")
            ]
            for name in (source, *explicit, *selected):
                validate_parts((dest + name[len(source) :]).split("/"))
            if move:
                if active in selected:
                    raise Failure(409, "Currently printing")
                for name in selected:
                    self._unlocked(db, name)
            else:
                count = db.execute("SELECT COUNT(*) FROM folders").fetchone()[0]
                if len(jobs) + len(selected) > 256 or count + len(explicit) > 256:
                    raise Failure(507, "Inbox full")
                needed = sum(jobs[f]["size"] + 2 * 1024**2 for f in selected)
                for f in selected:
                    needed += db.execute(
                        "SELECT COALESCE(SUM(plates.size + 2097152),0) FROM plates JOIN jobs ON jobs.id=plates.job WHERE jobs.name=?",
                        (f,),
                    ).fetchone()[0]
                if shutil.disk_usage(self.root).free < RESERVE + needed:
                    raise Failure(507, "Insufficient library storage")
            for name in explicit:
                db.execute(
                    "INSERT INTO folders SELECT ?,modified FROM folders WHERE name=?",
                    (dest + name[len(source) :], name),
                )
                if move:
                    db.execute("DELETE FROM folders WHERE name=?", (name,))
            for name in selected:
                self._transfer_job(db, name, dest + name[len(source) :], move)
            if directory:
                item = {"path": dest, "size": 0, "modified": folders[source], "permissions": "rw"}
            else:
                item = dict(jobs[source], path=dest)
            change = {
                "action": ("move_" if move else "create_") + ("dir" if directory else "file"),
                "item": dict(item, root="gcodes"),
            }
            if move:
                change["source_item"] = {"path": source, "root": "gcodes"}
            return change

    @staticmethod
    def _transfer_job(db, source, dest, move):
        old = db.execute("SELECT id FROM jobs WHERE name=?", (source,)).fetchone()[0]
        new = old if move else uuid.uuid4().hex
        if move:
            db.execute("UPDATE jobs SET name=? WHERE id=?", (dest, old))
        else:
            db.execute(
                "INSERT INTO jobs SELECT ?,?,mode,modified,size,digest,details FROM jobs WHERE id=?",
                (dest, new, old),
            )
            db.execute(
                "INSERT INTO chunks SELECT ?,position,data FROM chunks WHERE job=?", (new, old)
            )
            db.execute(
                "INSERT INTO plates SELECT ?,plate,size,digest,details FROM plates WHERE job=?",
                (new, old),
            )
            db.execute(
                "INSERT INTO plate_chunks SELECT ?,plate,position,data FROM plate_chunks WHERE job=?",
                (new, old),
            )
        folder, slash, _ = dest.rpartition("/")
        for (path,) in db.execute("SELECT path FROM plate_previews WHERE job=?", (old,)).fetchall():
            suffix = path.rsplit("/", 1)[-1][len(old) :]
            target = f"{folder}{slash}.thumbs/{new}{suffix}"
            if move:
                db.execute("UPDATE plate_previews SET path=? WHERE path=?", (target, path))
            else:
                db.execute(
                    "INSERT INTO plate_previews SELECT ?,plate,?,width,height,image FROM plate_previews WHERE path=?",
                    (new, target, path),
                )
        previews = db.execute(
            "SELECT path FROM previews WHERE job=? ORDER BY path", (old,)
        ).fetchall()
        for index, (path,) in enumerate(previews):
            target = f"{folder}{slash}.thumbs/{new}-{index}{Path(path).suffix}"
            if move:
                db.execute("UPDATE previews SET path=? WHERE path=?", (target, path))
            else:
                db.execute(
                    "INSERT INTO previews SELECT ?,?,width,height,image FROM previews WHERE path=?",
                    (new, target, path),
                )

    def directory(self, root, writable, extended=False):
        with self.connect() as db:
            db.execute("BEGIN")
            return self._directory(db, root, writable, extended)

    def _directory(self, db, root, writable, extended):
        if root.startswith("gcodes//"):
            root = "gcodes/" + root[len("gcodes//") :]
        root = root.rstrip("/")
        prefix = root + "/"
        dirs, files = {}, []
        permissions = "rw" if writable else "r"
        exists = root in ("gcodes", "gcodes/.cache")
        for name, modified in db.execute("SELECT name,modified FROM folders"):
            full = "gcodes/" + name
            if full == root:
                exists = True
            if full.startswith(prefix):
                child = full[len(prefix) :].partition("/")[0]
                dirs[child] = max(dirs.get(child, 0), modified)
        for name, item in self._items(db, writable).items():
            full = "gcodes/" + name
            if not full.startswith(prefix):
                continue
            label, slash, _ = full[len(prefix) :].partition("/")
            if slash:
                dirs[label] = max(dirs.get(label, 0), item["modified"])
            else:
                if extended:
                    item.update(self._metadata(db, name, False))
                item.pop("path")
                files.append(dict(item, filename=label))
        if not exists and not dirs and not files:
            raise Failure(404, "Unknown directory")
        return {
            "dirs": [
                {"dirname": k, "modified": v, "size": 0, "permissions": permissions}
                for k, v in dirs.items()
            ],
            "files": files,
            "disk_usage": shutil.disk_usage(self.root)._asdict(),
            "root_info": self.root_info(writable),
        }


class Queue:
    """An attended queue with one durable dispatch claim per start request."""

    def __init__(self, library):
        self.library = library
        self.starting = None

    def status(self):
        now = time.time()
        jobs = []
        with self.library.connect() as db:
            for ticket, name, added, claimed, plate in db.execute(
                "SELECT ticket,name,added,claimed,plate FROM queue JOIN jobs ON job=id ORDER BY position"
            ):
                item = {
                    "filename": name,
                    "job_id": ticket,
                    "time_added": added,
                    "time_in_queue": max(0, now - added),
                }
                if plate is not None:
                    item["plateindex"] = plate
                if claimed and ticket != self.starting:
                    item["start_uncertain"] = True
                jobs.append(item)
        return {"queued_jobs": jobs, "queue_state": "starting" if self.starting else "paused"}

    def enqueue(self, names, reset, plates=None):
        if plates is None:
            plates = [None] * len(names)
        if len(plates) != len(names):
            raise Failure(400, "Expected one plate per job")
        with self.library.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if reset:
                db.execute("DELETE FROM queue")
            count, last = db.execute(
                "SELECT count(*),coalesce(max(position),0) FROM queue"
            ).fetchone()
            if count + len(names) > 256:
                raise Failure(409, "Queue full")
            for offset, (name, plate) in enumerate(zip(names, plates), 1):
                metadata = self.library._metadata(db, name, False, plate)
                db.execute(
                    "INSERT INTO queue (ticket,job,position,added,plate) VALUES (?,?,?,?,?)",
                    (
                        uuid.uuid4().hex.upper(),
                        metadata["uuid"],
                        last + offset,
                        time.time(),
                        metadata.get("plateindex", plate),
                    ),
                )

    def remove(self, tickets):
        with self.library.connect() as db:
            if tickets is None:
                db.execute("DELETE FROM queue")
            else:
                db.executemany(
                    "DELETE FROM queue WHERE ticket=?", ((ticket,) for ticket in tickets)
                )

    def jump(self, ticket):
        with self.library.connect() as db:
            if not db.execute(
                "UPDATE queue SET position=(SELECT min(position)-1 FROM queue) WHERE ticket=?",
                (ticket,),
            ).rowcount:
                raise Failure(404, "Unknown queue ticket")

    def check_claims(self):
        with self.library.connect() as db:
            if db.execute("SELECT 1 FROM queue WHERE claimed=1").fetchone():
                raise Failure(409, "Check printer and resolve the pending queue start")

    def next_job(self):
        with self.library.connect() as db:
            row = db.execute(
                "SELECT ticket,name,job,plate FROM queue JOIN jobs ON job=id ORDER BY position LIMIT 1"
            ).fetchone()
            if not row:
                raise Failure(409, "Empty queue")
            return row

    @contextlib.contextmanager
    def dispatch(self, ticket):
        # Persist before crossing the Klippy socket. A crash or a lost reply
        # must never cause another dispatch of the same ticket.
        with self.library.connect() as db:
            changed = db.execute(
                """
                UPDATE queue SET claimed=1 WHERE ticket=?
                AND ticket=(SELECT ticket FROM queue ORDER BY position LIMIT 1)
                AND NOT EXISTS (SELECT 1 FROM queue WHERE claimed=1)
            """,
                (ticket,),
            ).rowcount
            if not changed:
                raise Failure(409, "Check queue order and any uncertain starts")
        self.starting = ticket
        try:
            yield
            self.remove([ticket])
        finally:
            self.starting = None
