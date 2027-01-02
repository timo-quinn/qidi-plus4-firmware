"""External spool and Box checkpoints. Only the local operator can release a continuation."""

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import uuid
from collections import deque
from pathlib import Path

ROOT = Path("/var/lib/plus4-box")
LIMIT = 256 * 1024**2
DIGEST = re.compile("[0-9a-f]{64}")
NAME = re.compile(r"tmp[a-z0-9_]{8}\.gcode")
FIELDS = {
    "offset",
    "xyz",
    "e",
    "absolute",
    "extrude",
    "feed",
    "speed",
    "flow",
    "hotend",
    "bed",
    "chamber",
    "fans",
    "total",
    "layer",
    "mesh",
    "accel",
    "progress",
}


def check(ok, message="Invalid recovery checkpoint"):
    if not ok:
        raise ValueError(message)


def encode(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def number(n, low, high):
    return type(n) in (int, float) and low <= n <= high and math.isfinite(n)


def validate(point):
    check(set(point) in (FIELDS, FIELDS | {"box"}, FIELDS | {"lane"}))
    if "lane" in point:
        check(point["lane"] in ("slot0", "slot1", "slot2", "slot3"))
    if "box" in point:
        box = point["box"]
        check(isinstance(box, dict) and set(box) == {"tool", "mapping", "present", "auto_reload"})
        lanes = box["mapping"]
        present = box["present"]
        check(
            isinstance(lanes, dict)
            and 2 <= len(lanes) <= 4
            and set(lanes) == {"T" + str(i) for i in range(len(lanes))}
        )
        check(
            all(
                isinstance(s, str) and s in ("slot0", "slot1", "slot2", "slot3")
                for s in lanes.values()
            )
            and len(set(lanes.values())) == len(lanes)
        )
        check(
            isinstance(present, list)
            and len(present) == 4
            and all(type(v) is bool for v in present)
        )
        check(
            isinstance(box["tool"], str)
            and box["tool"] in lanes
            and present[int(lanes[box["tool"]][-1])]
        )
        check(box["auto_reload"] is None or type(box["auto_reload"]) is bool)
    xyz = point["xyz"]
    check(
        isinstance(xyz, list)
        and len(xyz) == 3
        and all(number(v, 0, 305) for v in xyz[:2])
        and number(xyz[2], 0.05, 265)
    )
    check(type(point["offset"]) is int and 0 < point["offset"] < LIMIT)
    check(isinstance(point["mesh"], str) and DIGEST.fullmatch(point["mesh"]))
    check(all(type(point[k]) is bool for k in ("absolute", "extrude")))
    check(
        isinstance(point["fans"], list)
        and len(point["fans"]) == 3
        and all(number(n, 0, 255) for n in point["fans"])
    )
    for name, low, high in (
        ("feed", 0.01, 60000),
        ("accel", 1, 100000),
        ("speed", 1, 300),
        ("flow", 1, 200),
        ("e", -1e8, 1e8),
        ("hotend", 175, 369.99),
        ("bed", 0, 124.99),
        ("chamber", 0, 65),
    ):
        check(number(point[name], low, high))
    total, layer, progress = point["total"], point["layer"], point["progress"]
    check(total is None or type(total) is int and 1 <= total <= 1000000)
    check(layer is None or type(layer) is int and total is not None and 1 <= layer <= total)
    check(progress is None or type(progress) is int and 0 < progress < 100)
    check(layer is not None or progress is not None)


def sync(root):
    if os.name == "posix":
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def private(path, directory=False):
    info = path.lstat()
    check(
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    if os.name == "posix":
        check(
            info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "Expected private recovery storage",
        )
    return info


def decimal(n):
    return f"{n:.9f}".rstrip("0").rstrip(".")


def restore(point):
    # The live gate requires an attended, already trammed and homed printer
    # with clearance over the part. Never home or probe over an interrupted job.
    x, y, z = map(decimal, point["xyz"])
    yield "PRINT_START " + " ".join(
        f"{k.upper()}={decimal(point[k])}" for k in ("bed", "hotend", "chamber")
    )
    if "box" in point:
        yield point["box"]["tool"]
    yield "G90"
    yield "M220 S100"
    yield f"G1 X{x} Y{y} F3000"
    yield f"G1 Z{z} F300"
    yield "M400"
    for port, value in zip((0, 2, 3), point["fans"]):
        yield f"M106 P{port} S{decimal(value)}"
    yield "SET_VELOCITY_LIMIT ACCEL=" + decimal(point["accel"])
    yield "M220 S" + decimal(point["speed"])
    yield "M221 S" + decimal(point["flow"])
    yield "G92 E" + decimal(point["e"])
    yield "G1 F" + decimal(point["feed"])
    if not point["absolute"]:
        yield "G91"
    yield "M82" if point["extrude"] else "M83"
    if point["total"]:
        yield "SET_PRINT_STATS_INFO TOTAL_LAYER=" + str(point["total"])
    if point["layer"]:
        yield "SET_PRINT_STATS_INFO CURRENT_LAYER=" + str(point["layer"])


class Store:
    """One source and one replaceable record per commission, bound by a full file hash."""

    def __init__(self, root, profile):
        private(root, True)
        check(DIGEST.fullmatch(profile))
        self.root, self.profile = root, profile
        self.source = root / (profile + ".plr.gcode")
        self.path = root / (profile + ".plr.json")

    def replace(self, path, blocks):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            target = Path(tmp) / "new"
            with target.open("xb") as stream:
                if os.name == "posix":
                    os.fchmod(stream.fileno(), 0o600)
                for block in blocks:
                    stream.write(block)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(target, path)
        sync(self.root)

    def archive(self, fd, size):
        import shutil

        check(
            0 < size <= LIMIT and shutil.disk_usage(self.root).free > size + 32 * 1024**2,
            "Insufficient recovery storage",
        )
        digest = hashlib.sha256()

        def blocks():
            offset = 0
            while offset < size:
                block = (
                    os.pread(fd, min(size - offset, 1024 * 1024), offset)
                    if hasattr(os, "pread")
                    else os.read(fd, 1024 * 1024)
                )
                check(block and offset + len(block) <= size)
                digest.update(block)
                offset += len(block)
                yield block

        self.replace(self.source, blocks())
        self.sha, self.size = digest.hexdigest(), size

    def commit(self, instance, name, point):
        validate(point)
        check(point["offset"] < self.size)
        body = dict(
            point,
            sha256=self.sha,
            size=self.size,
            profile=self.profile,
            instance=instance,
            source=name,
        )
        body["checksum"] = hashlib.sha256(encode(body)).hexdigest()
        self.replace(self.path, [encode(body)])

    def read(self):
        check(private(self.path).st_size <= 4096)
        blob = self.path.read_bytes()
        body = json.loads(blob)
        check(isinstance(body, dict))
        key = body.pop("checksum", None)
        check(key == hashlib.sha256(encode(body)).hexdigest(), "Damaged checkpoint")
        return key, body

    def inspect(self, last):
        key, data = self.read()
        meta = {"profile", "instance", "source", "sha256", "size"}
        check(meta <= set(data))
        validate({k: v for k, v in data.items() if k not in meta})
        check(
            last
            and last.outcome == "interrupted"
            and NAME.fullmatch(last.source)
            and (data["profile"], data["instance"], data["source"], data["size"])
            == (self.profile, last.instance, last.source, last.size),
            "Expected the latest interrupted job on this commission",
        )
        check(type(data["size"]) is int and 0 < data["offset"] < data["size"] <= LIMIT)
        check(isinstance(data["sha256"], str) and DIGEST.fullmatch(data["sha256"]))
        check(private(self.source).st_size == data["size"])
        return dict(data, checkpoint=key)

    def build(self, last, key, out):
        data = self.inspect(last)
        check(data["checkpoint"] == key, "Checkpoint changed")
        digest = hashlib.sha256()
        with self.source.open("rb") as src:
            objects = verify_prefix(src, data, digest)
            with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
                target = Path(tmp) / "resume"
                with target.open("xb") as dst:
                    for line in (*restore(data), *objects):
                        dst.write((line + "\n").encode("ascii"))
                    motion = False
                    while True:
                        line = src.readline(65537)
                        if not line:
                            break
                        check(
                            len(line) <= 65536
                            and line.endswith(b"\n")
                            and src.tell() <= data["size"]
                        )
                        digest.update(line)
                        if "box" in data:
                            code = line.partition(b";")[0].strip().upper()
                            if re.fullmatch(rb"T[0-9]+", code):
                                box = data["box"]
                                lane = box["mapping"].get(code.decode("ascii"))
                                check(
                                    lane and box["present"][int(lane[-1])],
                                    "Missing future recovery spool",
                                )
                        if re.match(rb"\s*G[0123]\s", line, re.IGNORECASE):
                            motion = True
                        dst.write(line)
                    check(
                        motion and digest.hexdigest() == data["sha256"],
                        "Missing motion or changed recovery source",
                    )
                if os.name == "nt":
                    target.rename(out)
                else:
                    os.link(target, out)
        return data

    def consume(self, key):
        check(self.read()[0] == key, "Checkpoint changed")
        self.path.unlink()
        sync(self.root)


# A prefix with arbitrary macros, coordinate transforms or unknown tools cannot
# be reconstructed from the modal snapshot. Do not copy historical motion.
SIMPLE = {
    "G0",
    "G1",
    "G2",
    "G3",
    "G4",
    "G17",
    "G21",
    "G90",
    "G91",
    "M82",
    "M83",
    "M104",
    "M109",
    "M140",
    "M190",
    "M141",
    "M191",
    "M106",
    "M107",
    "M204",
    "M220",
    "M221",
    "M400",
    "M73",
    "M117",
    "SET_PRINT_STATS_INFO",
    "TIMELAPSE_TAKE_FRAME",
    "PAUSE",
}


def verify_prefix(src, data, digest):
    offset = data["offset"]
    if __package__:
        from .studio import definition
    else:
        from studio import definition
    objects = {}
    latest_progress = None
    box = data.get("box", {})
    last_tool = None
    total = 0
    current = None
    started = False
    command = ""
    while src.tell() < offset:
        line = src.readline(65537)
        check(len(line) <= 65536 and line.endswith(b"\n") and src.tell() <= offset)
        digest.update(line)
        command = line.decode("utf8").partition(";")[0].strip().upper()
        if not command:
            continue
        name = command.split()[0]
        if not started:
            check(name == "PRINT_START")
            started = True
        elif command in box.get("mapping", {}):
            last_tool = command
        elif name == "M73":
            report = re.fullmatch(r"M73\s+P([0-9]{1,3})(?:\s+R([0-9]{1,6}))?", command)
            if report and 0 < int(report[1]) < 100:
                latest_progress = "M73 P" + str(int(report[1]))
                if report[2] is not None:
                    latest_progress += " R" + str(int(report[2]))
        elif name == "EXCLUDE_OBJECT_DEFINE":
            total += len(line)
            check(total <= 2 * 1024**2 and len(objects) < 256 and command.isascii())
            simple = re.fullmatch("EXCLUDE_OBJECT_DEFINE NAME=([A-Z0-9_.+-]{1,128})", command)
            part = simple[1] if simple else definition(command)
            check(part not in objects)
            objects[part] = command
        elif name in ("EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_END"):
            match = re.fullmatch(name + r" NAME=([A-Z0-9_.+-]{1,128})", command)
            check(match and match[1] in objects)
            if name == "EXCLUDE_OBJECT_START":
                check(current is None)
                current = match[1]
            else:
                check(current == match[1])
                current = None
        else:
            check(
                name in SIMPLE or re.fullmatch(r"G92\s+E[-+0-9.]+", command),
                "Unsupported recovery prefix",
            )
    check(started and marker(command, data), "Expected an exact SD progress boundary")
    check(last_tool == box.get("tool"), "Checkpoint tool differs from SD selection")
    result = ([latest_progress] if latest_progress else []) + list(objects.values())
    if current:
        result.append("EXCLUDE_OBJECT_START NAME=" + current)
    return result


def marker(command, point):
    layer = re.fullmatch(r"SET_PRINT_STATS_INFO\s+CURRENT_LAYER=([0-9]{1,7})", command)
    if layer:
        return int(layer[1]) == point["layer"] and int(layer[1]) > 1
    percent = re.fullmatch(r"M73\s+P([0-9]{1,3})(?:\s+R[0-9]{1,6})?", command)
    return percent and int(percent[1]) == point["progress"]


INLET = "filament_switch_sensor filament"
BOX = "plus4_box box1"
FANS = ("fan", "fan_generic auxiliary_cooling_fan", "fan_generic chamber_circulation_fan")


def geometry(state):
    bed = state["bed_mesh"]
    check(bed["mesh_matrix"] and bed["mesh_matrix"][0], "Mesh required")
    data = [bed.get(k) for k in ("mesh_matrix", "mesh_min", "mesh_max", "probed_matrix")]
    data.append(state["gcode_move"]["homing_origin"][:3])
    return hashlib.sha256(encode(data)).hexdigest()


def armed_lane(guard, slot, now, mode):
    tokens, sample = guard._read(now)
    check(
        guard._mode(now) == mode
        and guard.reason is None
        and not guard.pause_requested
        and guard.slot == slot
        and tokens.get(slot) == guard.token
        and guard.token is not None
        and guard.last is not None
        and 0 <= now - guard.last <= 1
        and not (guard.motion and guard.motion.stalled),
        "Unstable recovery lane",
    )
    return guard.epoch, sample


def matches(point, device):
    if device.slot is None:
        return "lane" not in point and "box" not in point
    if getattr(device, "colours", None):
        return "box" in point
    return point.get("lane") == device.slot


def setup(state, device, *, restarting=False):
    automatic = getattr(device, "colours", None) is not None
    occupied = device.slot is not None and not (automatic and restarting)
    move = state["gcode_move"]
    check(
        (device.slot is None or not device.uart_only)
        and state["toolhead"]["homed_axes"] == "xyz"
        and state["z_tilt"]["applied"] is True
        and not state["exclude_object"]["excluded_objects"]
        and state[INLET]["enabled"] is True
        and state[INLET]["filament_detected"] is (not automatic or occupied)
        and (
            device.uart_only
            or (state[BOX]["online"] is True and state[BOX]["path_occupied"] is occupied)
        )
        and all(abs(move["position"][i] - move["gcode_position"][i]) < 1e-5 for i in range(3)),
        "Check filament, homing, tilt and coordinate system",
    )


def ready(state, point, device):
    setup(state, device, restarting=True)
    check(geometry(state) == point["mesh"], "Different mesh or origin")
    check(matches(point, device))
    if "box" in point:
        return
    for z in (state["toolhead"]["position"][2], state["gcode_move"]["gcode_position"][2]):
        check(number(z, point["xyz"][2] + 5, 270), "Insufficient Z clearance")


class Job:
    """Wait for the motion clock, retaining at most sixteen lookahead samples."""

    def __init__(self, worker, instance, name, src, size):
        self.worker, self.instance, self.name, self.size = worker, instance, name, size
        self.points = deque(maxlen=16)
        self.latest = self.durable = None
        self.archived = False
        self.markers = {}
        self.saved = threading.Event()
        self.revision = 0
        self.retired = threading.Event()
        self.retired.set()
        self.started_retirement = None
        self.stamp = self.identity(src.fileno())
        check(self.stamp[-1] == size and 0 < size <= LIMIT)
        if hasattr(os, "pread"):
            self.fd = os.dup(src.fileno())
        else:
            self.fd = os.open(src.name, os.O_RDONLY | os.O_BINARY)
            if self.identity(self.fd) != self.stamp:
                os.close(self.fd)
                raise ValueError("Changed selection")

    @staticmethod
    def identity(fd):
        info = os.fstat(fd)
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def callback(self, point):
        revision = self.revision

        def clocked(deadline):
            if revision == self.revision:
                self.due(deadline, point)

        return clocked

    def retire(self):
        # A lane transition invalidates even motion still in lookahead.
        with self.worker.cv:
            self.revision += 1
            self.points.clear()
            if self.latest or self.durable or not self.retired.is_set():
                self.retired.clear()
                self.worker.signal()
            self.latest = self.durable = None
            self.saved.clear()
            self.markers.clear()

    def due(self, deadline, point):
        if self is self.worker.job and math.isfinite(deadline):
            self.points.append((deadline, point))

    def tick(self, clock):
        if not math.isfinite(clock) or self is not self.worker.job:
            return
        point = None
        while self.points and self.points[0][0] <= clock:
            _, point = self.points.popleft()
        if point and (not self.latest or point["offset"] > self.latest["offset"]):
            with self.worker.cv:
                self.latest = point
                self.worker.signal()


class Writer:
    """Single coalescing writer. No SD reads, hashing or file syncs in motion callbacks."""

    def __init__(self, store):
        self.store = store
        self.cv = threading.Condition()
        self.job = None
        self.dirty = self.closed = self.fault = False
        self.thread = threading.Thread(target=self.run, name="plus4-recovery", daemon=True)
        self.thread.start()

    def signal(self):
        self.dirty = True
        self.cv.notify()

    def select(self, job):
        with self.cv:
            if self.job and self.job.fd is not None:
                os.close(self.job.fd)
                self.job.fd = None
            self.job = job
            self.signal()
        return job

    def start(self, *args):
        return self.select(Job(self, *args))

    def finish(self):
        self.select(None)

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify()
        self.thread.join(timeout=2)

    def run(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.closed or self.dirty)
                if not self.dirty:
                    return
                self.dirty = False
                job = self.job
                if job:
                    fd, job.fd = job.fd, None
                    point = job.latest
                    revision = job.revision
                    retire = not job.retired.is_set()
            try:
                if not job:
                    self.store.path.unlink(missing_ok=True)
                    self.store.source.unlink(missing_ok=True)
                    sync(self.store.root)
                    continue
                if fd is not None:
                    try:
                        self.store.path.unlink(missing_ok=True)
                        sync(self.store.root)
                        self.store.archive(fd, job.size)
                        check(job.identity(fd) == job.stamp)
                        job.archived = True
                        self.fault = False
                    finally:
                        os.close(fd)
                if retire:
                    self.store.path.unlink(missing_ok=True)
                    sync(self.store.root)
                    with self.cv:
                        if job.revision == revision:
                            job.retired.set()
                if point and job.archived and self.job is job and job.revision == revision:
                    self.store.commit(job.instance, job.name, point)
                    with self.cv:
                        if job.revision == revision:
                            job.durable = point["offset"]
                            job.saved.set()
                            self.fault = False
            except (OSError, ValueError):
                self.fault = True


class PanelApproval:
    """One local operator waiting for a touch. Never publish the checkpoint or path."""

    def __init__(self):
        self.offer = uuid.uuid4().hex
        self.permit = ""
        self.touched = None
        self.started = None

    def get_status(self, eventtime):
        return {"offer": self.offer, "permit": self.permit} if self.offer else {}

    def confirm(self, req, now):
        stamp = req.get_float("sample")
        if (
            not self.permit
            or self.touched is not None
            or not self.started <= stamp <= now < self.started + 30
        ):
            raise req.error("No live operator release")
        self.touched = stamp

    def wait(self, req, reactor, verify):
        self.started = now = reactor.monotonic()
        self.permit = uuid.uuid4().hex
        try:
            previous = now
            while True:
                if not previous <= now < min(previous + 2, self.started + 30):
                    raise req.error("Panel release expired")
                verify(now)
                if self.touched is not None:
                    if not 0 <= now - self.touched < 2:
                        raise req.error("Stale panel release")
                    return self.touched
                previous = now
                reactor.pause(now + 0.1)
                now = reactor.monotonic()
        finally:
            self.permit = ""
            self.touched = self.started = None


def install(printer, device, profile, log, directory=ROOT):
    if __package__:
        from .printing import idle
    else:
        from printing import idle
    colours = device.colours if device.slot is not None else None
    if colours:
        check(colours.automatic and "transit" in colours.automatic)
    reactor = printer.get_reactor()
    lookup = printer.lookup_object
    gcode = lookup("gcode")
    mutex = gcode.get_mutex()
    stats = lookup("print_stats")
    store = Store(directory, profile)
    worker = Writer(store)

    def barrier(now):
        job = worker.job
        if not job:
            return True
        if job.started_retirement is None:
            job.retire()
            job.started_retirement = now
        check(0 <= now - job.started_retirement < 5, "Recovery checkpoint retirement timed out")
        if not job.retired.is_set():
            return False
        job.started_retirement = None
        return True

    if colours:
        colours.checkpoint_barrier = barrier

    last = log.recent[-1] if log.recent else None
    pending = None
    continuation = None
    admission = None
    if log.storage == "ready" and last and last.outcome == "interrupted":
        try:
            record = store.inspect(last)
            if matches(record, device):
                pending = record
        except (ValueError, OSError, RecursionError):
            pass
    panel = PanelApproval() if pending and device.panel else None
    if panel:
        printer.add_object("plus4_recovery", panel)
    start, finish = stats.note_start, stats._note_finish

    def note_start():
        nonlocal pending
        fresh = stats.print_start_time is None
        start()
        if not fresh:
            return
        pending = None
        if panel:
            panel.offer = None
        worker.finish()
        if stats.filename == continuation or log.storage != "ready" or not log.recent:
            return
        row = log.recent[-1]
        if (row.instance, row.source, row.outcome) != (
            device.instance,
            stats.filename,
            "in_progress",
        ):
            return
        try:
            worker.start(row.instance, row.source, lookup("virtual_sdcard").current_file, row.size)
        except (ValueError, OSError, TypeError, AttributeError):
            worker.fault = True

    def note_finish(state, error_message=""):
        try:
            return finish(state, error_message)
        finally:
            worker.finish()

    def sample(now):
        fields = ["toolhead", "gcode_move", "bed_mesh", "z_tilt", INLET, "exclude_object"]
        if not device.uart_only:
            fields.append(BOX)
        return {name: lookup(name).get_status(now) for name in fields}

    def capture(gcmd):
        job = worker.job
        sd = lookup("virtual_sdcard")
        if not job or not sd.is_cmd_from_sd() or not sd.is_active() or log.storage != "ready":
            return
        command = gcmd.get_commandline().partition(";")[0].strip().upper()
        now = reactor.monotonic()
        info = stats.get_status(now)["info"]
        progress = re.fullmatch(r"M73\s+P([0-9]{1,3})(?:\s+R[0-9]{1,6})?", command)
        point = {
            "progress": int(progress[1]) if progress else None,
            "total": info["total_layer"],
            "layer": info["current_layer"] or None,
        }
        if not marker(command, point):
            return
        kind = "progress" if progress else "layer"
        if point[kind] <= job.markers.get(kind, 0) or progress and point[kind] == 100:
            return
        state = sample(now)
        setup(state, device)
        move = state["gcode_move"]
        position = move["gcode_position"]
        chamber = lookup("heater_generic chamber", None)
        point.update(
            mesh=geometry(state),
            offset=sd.get_file_position(),
            xyz=list(position[:3]),
            e=position[3],
            absolute=move["absolute_coordinates"],
            extrude=move["absolute_extrude"],
            feed=move["speed"],
            speed=move["speed_factor"] * 100,
            flow=move["extrude_factor"] * 100,
            accel=state["toolhead"]["max_accel"],
            hotend=lookup("extruder").get_status(now)["target"],
            bed=lookup("heater_bed").get_status(now)["target"],
            chamber=chamber.get_status(now)["target"] if chamber else 0,
            fans=list(fans),
        )
        if device.slot is not None:
            armed_lane(lookup("plus4_box_guard"), device.slot, now, "printing")
            if colours:
                point["box"] = colours.checkpoint(now)
            else:
                point["lane"] = device.slot
        validate(point)
        lookup("toolhead").register_lookahead_callback(job.callback(point))
        job.markers[kind] = point[kind]

    def observe(native):
        def wrapped(gcmd):
            native(gcmd)
            try:
                capture(gcmd)
            except (KeyError, AttributeError, TypeError, ValueError):
                # An unsupported selection or machine state cannot stop SD playback.
                worker.fault = True

        return wrapped

    def advance(now):
        if worker.job:
            worker.job.tick(lookup("toolhead").check_busy(now)[1])
        return now + 0.2

    # get_status reports the last PWM applied, which can lag the in-order
    # SD commands by several moves, especially during a fan kick start.
    fans = [0.0] * len(FANS)

    def observe_fan(index, native):
        def set_speed(value):
            native(value)
            fans[index] = value * 255

        return set_speed

    def connect():
        for index, name in enumerate(FANS):
            fan = lookup(name).fan
            fans[index] = fan.get_status(reactor.monotonic())["speed"] * 255
            fan.set_speed_from_command = observe_fan(index, fan.set_speed_from_command)
        for command in ("SET_PRINT_STATS_INFO", "M73"):
            native = gcode.register_command(command, None)
            check(native is not None)
            gcode.register_command(command, observe(native))
        exclude = gcode.register_command("EXCLUDE_OBJECT", None)
        check(exclude is not None)

        def invalidate_exclusion(gcmd):
            exclude(gcmd)
            if (
                worker.job
                and lookup("exclude_object").get_status(reactor.monotonic())["excluded_objects"]
            ):
                worker.finish()

        gcode.register_command("EXCLUDE_OBJECT", invalidate_exclusion)
        reactor.register_timer(advance, reactor.NOW)

    def available(req, now):
        if (
            not pending
            or log.storage != "ready"
            or not log.recent
            or log.recent[-1] != last
            or worker.job
            or req.get_str("instance") != device.instance
            or mutex.test()
            or req.get_client_connection().is_closed()
            or lookup("toolhead").get_status(now)["print_time"] != req.get_float("print_time")
            or lookup("pause_resume").pause_command_sent is not False
            or not idle(printer)
        ):
            raise req.error("Stale or unavailable recovery")

    def proof(req, now):
        try:
            ready(sample(now), pending, device)
            if colours:
                return colours.recovery_ready(pending, now)
            if device.slot is not None:
                return armed_lane(lookup("plus4_box_guard"), pending["lane"], now, "idle")
            if panel:
                supply = device.resume.external_supply(now)
                check(supply is not None)
                return supply
        except (ValueError, KeyError, TypeError, AttributeError):
            raise req.error("Recovery requires matching preparation and clearance")
        return None

    def paired(req, now):
        if not panel or device.state != "connected" or device.stop.is_set():
            raise req.error("Recovery panel unavailable")
        view = lookup("plus4_panel").get_status(now)
        if view.get("profile") != "2.1.3" or view.get("job") != 0:
            raise req.error("Recovery panel busy")
        return view["instance"]

    def release(req):
        nonlocal pending, continuation, admission
        action = req.get_str("action")
        if action == "inspect":
            job = worker.job
            req.send(
                {
                    "instance": device.instance,
                    "profile": profile,
                    "record": pending,
                    "last": last if pending else None,
                    "state": "available"
                    if pending
                    else "fault"
                    if worker.fault or log.storage != "ready"
                    else "tracking"
                    if job
                    else "empty",
                    "offset": job.durable if job else None,
                }
            )
            return
        now = reactor.monotonic()
        available(req, now)
        stamp = req.get_float("sample")
        if not 0 <= now - stamp < 2:
            raise req.error("Stale recovery request")
        if action != "resume" and admission and now - admission[1] < 2:
            raise req.error("Recovery already admitted")
        if action in ("panel-discard", "panel-resume"):
            if (
                paired(req, now) != req.get_str("panel")
                or panel.offer != req.get_str("offer")
                or panel.permit != req.get_str("permit")
                or panel.touched is not None
            ):
                raise req.error("Recovery offer changed")
            if action == "panel-discard":
                pending = panel.offer = None
                worker.finish()
            else:
                panel.confirm(req, now)
            req.send({"accepted": action})
            return
        name = req.get_str("filename")
        if (
            action not in ("check", "permit", "resume")
            or not NAME.fullmatch(name)
            or req.get_str("checkpoint") != pending["checkpoint"]
            or (panel and panel.permit)
        ):
            raise req.error("Stale or unavailable recovery")
        evidence = proof(req, now)
        identity = None
        if action == "permit":
            identity = paired(req, now)

            def verify(at):
                available(req, at)
                if paired(req, at) != identity or proof(req, at) != evidence:
                    raise req.error("Panel or filament changed during confirmation")

            stamp = panel.wait(req, reactor, verify)
        elif action == "resume" and admission and admission[-1]:
            identity = paired(req, now)
        request = (name, stamp, req.get_float("print_time"), evidence, identity)
        if action in ("check", "permit"):
            admission = request
            req.send(
                {"accepted": "check"}
                if action == "check"
                else {"accepted": "permit", "sample": stamp}
            )
            return
        if request != admission or store.path.exists():
            raise req.error("Missing or unconsumed recovery admission")
        admission = None
        mutex.lock()
        try:
            point, pending = pending, None
            if panel:
                panel.offer = None
            continuation = name
            if colours:
                colours.reset_start()
                try:
                    colours.initial_load(
                        name, req.get_client_connection(), continuation=(point, evidence)
                    )
                except Exception as exc:
                    colours.fail(exc)
                    raise req.error("Automatic recovery stopped") from exc
            else:
                gcode.run_script_from_command("SDCARD_PRINT_FILE FILENAME=" + name)
            req.send({"accepted": "resume"})
        finally:
            mutex.unlock(None, None, None)

    stats.note_start = note_start
    stats._note_finish = note_finish
    lookup("webhooks").register_endpoint("plus4/power_loss", release)
    printer.register_event_handler("klippy:ready", connect)
    printer.register_event_handler("klippy:shutdown", worker.finish)
    printer.register_event_handler("klippy:disconnect", worker.close)
