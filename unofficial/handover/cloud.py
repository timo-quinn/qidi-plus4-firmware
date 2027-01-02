"""One foreground printer, one trusted HTTPS job origin, no automatic retries."""

import contextlib
import hashlib
import http.client
import json
import logging
import re
import shutil
import sqlite3
import ssl
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from . import printctl
    from .job_library import (
        MAX_JOB,
        RESERVE,
        Assignment,
        Failure,
        consumables,
        studio_png,
        validate_parts,
    )
else:
    import printctl
    from job_library import (
        MAX_JOB,
        RESERVE,
        Assignment,
        Failure,
        consumables,
        studio_png,
        validate_parts,
    )


def origin(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", value
    ):
        raise ValueError("Expected one HTTPS origin without a path or credentials")
    parsed = urlsplit(value)
    if (
        parsed.port == 0
        or not parsed.hostname
        or any(
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
            for part in parsed.hostname.split(".")
        )
    ):
        raise ValueError("Invalid job origin")
    return parsed


def selection(base, params, lanes, automatic=None):
    name = params.get("filename")
    uid = params.get("uid")
    url = params.get("fileurl")
    plate = params.get("plateindex", "1")
    extract = params.get("need_extract", True)
    mapping = consumables(params.get("consumable", []), 16 if automatic else 4)
    if not (
        set(params) <= {"filename", "uid", "plateindex", "need_extract", "fileurl", "consumable"}
        and isinstance(uid, str)
        and uid != "native"
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", uid)
        and isinstance(name, str)
        and name.lower().endswith((".gcode", ".3mf"))
        and isinstance(url, str)
        and 0 < len(url) <= 4096
        and url.startswith(base.geturl() + "/")
        and all(32 < ord(c) < 127 for c in url)
        and "\\" not in url
        and "#" not in url
        and type(plate) in (str, int)
        and re.fullmatch("[1-9][0-9]{0,3}", str(plate))
        and (type(extract) is bool or extract in ("true", "false"))
        and (name.lower().endswith(".3mf") or str(plate) == "1")
        and (not name.lower().endswith(".3mf") or extract in (True, "true"))
    ):
        raise Failure(400, "Invalid remote print request")
    validate_parts([name])
    target = url[len(base.geturl()) :]
    if target.startswith("//") or any(p in (".", "..") for p in urlsplit(target).path.split("/")):
        raise Failure(400, "Invalid job path")
    assignment = Assignment(automatic, mapping) if automatic else None
    if not assignment and mapping != lanes:
        raise Failure(409, "Consumables must match the commissioned tool order")
    return {"filename": name, "plateIndex": str(plate), "uid": uid}, target, assignment


def baseline(report):
    state = report["status"]
    stats = state["print_stats"]
    sd = state["virtual_sdcard"]
    tool = state["toolhead"]
    if (
        state["webhooks"]["state"] != "ready"
        or stats["state"] not in ("standby", "complete", "cancelled")
        or sd["is_active"] is not False
        or sd["file_path"] is not None
        or tool["homed_axes"] != "xyz"
    ):
        raise Failure(409, "Printer must be idle and prepared")
    return (
        state["plus4_handover"]["instance"],
        stats["state"],
        stats["filename"],
        tool["print_time"],
        tuple(tool["position"]),
    )


class Jobs:
    def __init__(self, server, host, ca):
        self.server = server
        self.base = origin(host)
        self.tls = ssl.create_default_context(cafile=str(ca) if ca else None)
        self.lock = threading.Lock()
        self.worker = None
        self.job = {}
        self.current = {}
        self.preview = None
        self.binding = None
        self.job_broker = None
        self.pending = False
        self.stopped = -1
        self.cancelled = threading.Event()
        with server.library.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS cloud_requests (uid TEXT PRIMARY KEY)")

    def configure_link(self, broker, *, paired=False):
        """Bind future starts to this service before accepting broker requests."""
        identity = [self.base.geturl(), self.server.studio_profile]
        contexts = [self.tls]
        if broker and broker.jobs:
            # Bind the routes and principals without persisting credentials.
            profile = broker.profile
            identity.extend(
                profile[field]
                for field in (
                    "host",
                    "port",
                    "client_id",
                    "username",
                    "serial",
                    "shard",
                    "user",
                    "focus_topic",
                )
            )
            contexts.append(ssl.create_default_context(cafile=profile.get("ca")))
        if paired:
            identity.append("panel-paired")
        digest = hashlib.sha256(json.dumps(identity).encode())
        for context in contexts:
            digest.update(b"trust")
            for cert in sorted(context.get_ca_certs(binary_form=True)):
                digest.update(hashlib.sha256(cert).digest())
        binding = digest.hexdigest()
        with self.server.library.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS cloud_link (
                singleton INTEGER PRIMARY KEY, binding TEXT NOT NULL, uid TEXT NOT NULL,
                revision TEXT NOT NULL, stamp INTEGER NOT NULL
            )""")
        self.binding = binding

    def reconnect(self, status):
        """Restore only at startup, never at the end of a new enrolment."""
        broker = self.server.broker
        self.configure_link(broker, paired=bool(self.server.pairing and self.server.pairing.jobs))
        stats = status["print_stats"]
        uid = status["plus4_handover"].get("job_uid")
        with self.server.library.connect() as db:
            if (
                status["webhooks"]["state"] != "ready"
                or stats["state"] not in ("paused", "printing")
                or not uid
                or uid == "native"
            ):
                return
            row = db.execute(
                """SELECT runs.metadata,link.stamp FROM cloud_link AS link
                   JOIN cloud_requests ON cloud_requests.uid=link.uid
                   JOIN runs ON runs.revision=link.revision
                   WHERE link.singleton=1 AND link.binding=? AND link.uid=?
                   AND runs.instance=? AND runs.source=? AND runs.status='in_progress'""",
                (self.binding, uid, self.server.instance, stats["filename"]),
            ).fetchone()
        if not row:
            return
        metadata = json.loads(row[0])
        if metadata.get("uid") != uid:
            return
        self.job_broker = broker if broker and broker.jobs else None
        self.job = {
            "uid": uid,
            "filename": metadata["filename"],
            "plateIndex": metadata["plateindex"],
        }
        self.current = dict(
            self.job, jobState="started", progress="downloading_100%", timestamp=row[1]
        )

    def plate_png(self, revision):
        with self.lock:
            if not self.preview or self.preview[0] != revision:
                raise Failure(404, "No matching remote preview")
            data = self.preview[1]
        return studio_png(data)

    def status(self):
        with self.lock:
            return self.current.copy()

    def owns(self, broker, uid):
        with self.lock:
            return self.job_broker is broker and self.job.get("uid") == uid

    def publish(self, state, progress, *, revision=None, **fields):
        record = dict(
            self.job,
            jobState=state,
            progress=f"downloading_{progress}%",
            timestamp=int(time.time()),
            **fields,
        )
        # A paired account never inherits control over a client-submitted job.
        paired = self.server.pairing and self.server.pairing.jobs
        if self.binding and revision and (not paired or self.job_broker):
            try:
                with self.server.library.connect() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO cloud_link VALUES(1,?,?,?,?)",
                        (
                            self.binding,
                            self.job["uid"],
                            revision,
                            record["timestamp"],
                        ),
                    )
            except sqlite3.Error:
                # A persistence error cannot undo the accepted start.
                logging.getLogger(__name__).warning(
                    "Remote job started without a durable reconnection record"
                )
        with self.lock:
            self.current = record
        self.server.events.publish("notify_slice_download_print", record)

    def busy(self):
        return self.worker is not None and self.worker.is_alive()

    def submit(self, report, params, received, job_broker=None):
        # Called under the server's file/queue lock.
        if self.busy() or self.server.closing.is_set():
            raise Failure(409, "Remote request in progress")
        state = report["status"]["plus4_handover"]
        automatic = self.server.job_mapping and (state.get("colour") or {}).get("automatic")
        job, target, self.assignment = selection(
            self.base, params, state["lanes"], state if automatic else None
        )
        self.initial = baseline(report)
        self.server.queue.check_claims()
        self.mode = self.server.mode()
        if self.assignment and self.mode != "start-auto":
            raise Failure(409, "Print mode changed")
        self.profile = self.server.profile(self.mode, idle=True)
        with self.server.library.connect() as db:
            if not db.execute(
                "INSERT OR IGNORE INTO cloud_requests(uid) VALUES(?)", (job["uid"],)
            ).rowcount:
                raise Failure(409, "Job ID already received")
        self.deadline = time.monotonic() + 600
        self.progress = 0
        with self.lock:
            if received <= self.stopped or self.server.closing.is_set():
                raise Failure(409, "Start interrupted")
            # Change ownership together with pending, before notifying clients.
            # The last published status may still describe the previous job.
            if job_broker:
                job_broker.check_job_access()
            self.job_broker = job_broker
            self.job = job
            self.preview = None
            self.cancelled.clear()
            self.pending = True
        self.publish("downloading", 0)
        self.worker = threading.Thread(target=self.run, args=(target,), name="plus4-download")
        try:
            self.worker.start()
        except RuntimeError:
            self.worker = None
            with self.lock:
                self.pending = False
            self.publish("failed", 0, failCause="Download unavailable")
            raise

    def cancel(self, uid=None):
        with self.lock:
            if uid is not None and uid != self.job.get("uid"):
                raise Failure(409, "Different cloud request")
            self.stopped = time.monotonic()
            if self.pending:
                self.cancelled.set()
                return True
            dispatching = self.busy()
        if dispatching:
            printctl.request(
                self.server.work, "plus4/remote_barrier", instance=self.server.instance, timeout=3
            )
        return False

    def close(self):
        self.cancelled.set()
        if self.worker:
            self.worker.join()

    def check(self):
        if (
            self.cancelled.is_set()
            or (self.job_broker and self.job_broker.stopping())
            or self.server.closing.is_set()
            or time.monotonic() >= self.deadline
        ):
            raise Failure(409, "Download interrupted")

    def download(self, target, path):
        self.check()
        with contextlib.closing(
            http.client.HTTPSConnection(
                self.base.hostname, self.base.port, timeout=10, context=self.tls
            )
        ) as conn:
            conn.request(
                "GET", target, headers={"Accept-Encoding": "identity", "Connection": "close"}
            )
            with conn.getresponse() as reply:
                length = reply.getheader("Content-Length", "")
                if (
                    reply.status != 200
                    or reply.getheader("Transfer-Encoding") is not None
                    or reply.getheader("Content-Encoding", "identity") != "identity"
                    or not re.fullmatch("[0-9]{1,10}", length)
                    or not 0 < int(length) <= MAX_JOB
                ):
                    raise Failure(400, "Unexpected job response")
                size = int(length)
                if shutil.disk_usage(path.parent).free < size + RESERVE:
                    raise Failure(507, "Insufficient runtime storage")
                with path.open("xb") as out:
                    while out.tell() < size:
                        self.check()
                        chunk = reply.read1(min(65536, size - out.tell()))
                        if not chunk:
                            raise Failure(400, "Incomplete job")
                        out.write(chunk)
                        progress = out.tell() * 20 // size * 5
                        if progress > self.progress:
                            self.progress = progress
                            self.publish("downloading", progress)

    def run(self, target):
        server = self.server
        cause = "Download failed"
        try:
            with tempfile.TemporaryDirectory(dir=server.inbox.name) as directory:
                path = Path(directory) / "download"
                self.download(target, path)
                self.check()
                cause = "Job preparation failed"
                cover = None
                if self.job["filename"].lower().endswith(".3mf"):
                    plate = path.with_suffix(".gcode")
                    cover, _ = server.extract_plate(
                        path, self.job["plateIndex"], plate, details=True
                    )
                    path = plate
                path, (metadata, images) = server.prepare_file(path, self.mode, self.assignment)
                if cover:
                    images.insert(0, cover)
                preview = next(
                    (data for _, _, data in images if data.startswith(b"\x89PNG")),
                    images[0][2] if images else None,
                )
                metadata.update(
                    filename=self.job["filename"],
                    uuid=uuid.uuid4().hex,
                    uid=self.job["uid"],
                    plateindex=self.job["plateIndex"],
                    size=path.stat().st_size,
                )
                cause = "Printer state changed"
                remote = {"uid": self.job["uid"], "instance": server.instance}

                def staged(name):
                    self.check()
                    server.history.stage(name, metadata)
                    if (
                        server.profile(self.mode, idle=True) != self.profile
                        or server.mode() != self.mode
                    ):
                        raise Failure(409, "Print profile changed")
                    latest = server.snapshot()
                    if self.assignment:
                        self.assignment.verify(latest["status"]["plus4_handover"])
                    if baseline(latest) != self.initial:
                        raise Failure(409, "Printer changed")
                    remote.update(sample=latest["eventtime"], print_time=self.initial[3])
                    with self.lock:
                        self.check()
                        if self.job_broker:
                            self.job_broker.check_job_access()
                        if preview:
                            self.preview = (metadata["uuid"], preview)
                        self.pending = False

                self.check()
                printctl.operate(server.work, self.mode, path, staged=staged, remote=remote)
                self.publish("started", 100, revision=metadata["uuid"])
        except (
            Failure,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            OSError,
            sqlite3.Error,
            http.client.HTTPException,
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
        ):
            if self.cancelled.is_set():
                cause = "Cancelled"
            elif not self.pending:
                cause = "Check printer before retrying"
            self.publish("failed", self.progress, failCause=cause)
        finally:
            with self.lock:
                self.pending = False
