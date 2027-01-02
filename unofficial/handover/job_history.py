"""Observe independent Klippy print statistics in the bridge's private library."""

import contextlib
import json
import math
import re
import threading
import time

if __package__:
    from . import run_log
    from .job_library import Failure, validate_parts
else:
    import run_log
    from job_library import Failure, validate_parts

STATES = {
    "printing": "in_progress",
    "paused": "in_progress",
    "complete": "completed",
    "cancelled": "cancelled",
    "error": "error",
}


def uid(number):
    return f"{number:06X}"


def serial(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9A-Fa-f]{1,15}", value):
        raise ValueError("Invalid job ID")
    return int(value, 16)


def timestamp(value):
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("Invalid time")
    return n


class History:
    def __init__(self, library, instance, events=None):
        self.events = events
        self.library = library
        self.instance = instance
        self.latest = -1
        self.lock = threading.RLock()
        self.version = None
        self.active = None
        self.storage = None
        self.initialized = False
        with self.library.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    serial INTEGER PRIMARY KEY AUTOINCREMENT, instance TEXT NOT NULL,
                    source TEXT NOT NULL, name TEXT NOT NULL, revision TEXT,
                    metadata TEXT NOT NULL, status TEXT NOT NULL, started REAL, ended REAL,
                    elapsed REAL DEFAULT 0, duration REAL DEFAULT 0, filament REAL DEFAULT 0,
                    UNIQUE(instance,source)
                );
                CREATE INDEX IF NOT EXISTS run_status ON runs(status);
                CREATE TABLE IF NOT EXISTS run_edits (
                    run INTEGER PRIMARY KEY, user TEXT, filename TEXT, outcome TEXT,
                    start_time REAL, end_time REAL, total_duration REAL,
                    print_duration REAL, filament_used REAL
                );
                CREATE TABLE IF NOT EXISTS run_totals (
                    singleton INTEGER PRIMARY KEY, jobs INTEGER, elapsed REAL, duration REAL,
                    filament REAL, longest REAL, longest_print REAL
                );
                INSERT OR IGNORE INTO run_totals VALUES(1,0,0,0,0,0,0);
            """)

    @staticmethod
    def _finish(db, number, status, end, elapsed, duration, filament):
        db.execute(
            "UPDATE runs SET status=?,ended=?,elapsed=?,duration=?,filament=? WHERE serial=?",
            (status, end, elapsed, duration, filament, number),
        )
        if status != "in_progress":
            db.execute(
                """UPDATE run_totals SET jobs=jobs+1,elapsed=elapsed+?,duration=duration+?,
                        filament=filament+?,longest=max(longest,?),longest_print=max(longest_print,?)""",
                (elapsed, duration, filament, elapsed, duration),
            )

    def _interrupt(self, db, instance, current, changes=None):
        # A replaced service or SD selection proves that the old print is
        # gone. It does not prove completion or an exact finish time.
        for number, owner, source, elapsed, duration, used in db.execute(
            "SELECT serial,instance,source,elapsed,duration,filament FROM runs WHERE status='in_progress'"
        ).fetchall():
            if owner != instance or (current is not None and current != source):
                self._finish(db, number, "interrupted", None, elapsed, duration, used)
                if changes is not None:
                    changes.append(("finished", number))

    def stage(self, source, metadata):
        # Snapshot the exact upload before the SD worker can start. A staged
        # file stays invisible until Klippy reports a print state for it.
        with self.library.connect() as db:
            db.execute("DELETE FROM runs WHERE instance=? AND status='staged'", (self.instance,))
            db.execute(
                """INSERT INTO runs(instance,source,name,revision,metadata,status)
                          VALUES(?,?,?,?,?,'staged')""",
                (
                    self.instance,
                    source,
                    metadata["filename"],
                    metadata["uuid"],
                    json.dumps(metadata),
                ),
            )

    def selection(self, source):
        """Return the immutable upload metadata for this SD selection, if known."""
        with self.library.connect() as db:
            row = db.execute(
                "SELECT metadata FROM runs WHERE instance=? AND source=? AND revision IS NOT NULL AND status!='removed'",
                (self.instance, source),
            ).fetchone()
            return json.loads(row[0]) if row else {}

    def label(self, source):
        with self.library.connect() as db:
            item = db.execute(
                "SELECT name FROM runs WHERE instance=? AND source=? AND status!='removed'",
                (self.instance, source),
            ).fetchone()
            return item[0] if item else source

    # Apply corrections only to client-facing history. The SD selection,
    # terminal record, upload snapshot and cumulative totals retain their identities.
    SELECT = """SELECT * FROM (
        SELECT serial,coalesce(filename,runs.name),metadata,coalesce(outcome,status),
               coalesce(start_time,started) AS started,coalesce(end_time,ended),
               coalesce(total_duration,elapsed),coalesce(print_duration,duration),
               coalesce(filament_used,filament),
               jobs.name=runs.name AND (filename IS NULL OR filename=runs.name),user
        FROM runs LEFT JOIN jobs ON jobs.id=runs.revision
                  LEFT JOIN run_edits ON run=serial
        WHERE status NOT IN ('staged','removed')
    ) WHERE 1"""

    @contextlib.contextmanager
    def _observation(self):
        # Take the exact display label and revision from the same transaction.
        # Publish in observation order, only after SQLite commits successfully.
        with self.lock:
            changes = []
            with self.library.connect() as db:
                yield db, changes
                if self.events and changes:
                    notices = [
                        {
                            "action": action,
                            "job": self._job(
                                db.execute(self.SELECT + " AND serial=?", (number,)).fetchone()
                            ),
                        }
                        for action, number in changes
                    ]
            if self.events and changes:
                for detail in notices:
                    self.events.publish("notify_history_changed", detail)

    def _recover(self, log):
        version = log.get("version")
        self.storage = log.get("storage")
        if self.initialized and (version is None or version == self.version):
            return
        rows = list(run_log.decode(log.get("recent", [])))
        active = None
        with self._observation() as (db, changes):
            db.execute("BEGIN IMMEDIATE")
            for run in rows:
                if run.outcome == "in_progress":
                    if run.instance == self.instance:
                        active = run
                    continue
                row = db.execute(
                    "SELECT serial,status,elapsed,duration,filament FROM runs WHERE instance=? AND source=?",
                    run[:2],
                ).fetchone()
                if row and row[1] not in ("in_progress", "staged"):
                    continue
                if row:
                    number = row[0]
                else:
                    number = db.execute(
                        """INSERT INTO runs(instance,source,name,metadata,status)
                            VALUES(?,?,?,'{}','staged')""",
                        (run.instance, run.source, run.source),
                    ).lastrowid
                db.execute("UPDATE runs SET started=? WHERE serial=?", (run.started, number))
                end = run.started + run.elapsed
                if run.size is not None:
                    db.execute(
                        "UPDATE runs SET metadata=? WHERE serial=? AND metadata='{}'",
                        (json.dumps({"size": run.size}), number),
                    )
                metrics = run[4:7]
                if run.outcome == "interrupted":
                    end = None
                    if row and row[2] > run.elapsed:
                        metrics = row[2:]
                self._finish(db, number, run.outcome, end, *metrics)
                changes.append(("finished", number))
            if not self.initialized:
                # Import a terminal record before deciding a prior instance
                # disappeared. Retain deletion markers across service restarts.
                self._interrupt(db, self.instance, None, changes)
                db.execute(
                    "DELETE FROM runs WHERE instance!=? AND status='staged'", (self.instance,)
                )
        self.active = active
        self.version = version
        self.initialized = True

    def observe(self, report, *, force=False):
        with self.lock:
            status = report["status"]
            if status["plus4_handover"]["instance"] != self.instance:
                raise Failure(409, "Print service changed")
            if timestamp(report["eventtime"]) < self.latest:
                return
            self._recover(status.get("plus4_run_log", {}))
            self._sample(report, force)

    def _sample(self, report, force):
        status = report["status"]
        stats = status["print_stats"]
        source = stats.get("filename")
        state = STATES.get(stats.get("state"))
        when = timestamp(report["eventtime"])
        if stats.get("state") == "standby" and source == "":
            with self._observation() as (db, changes):
                if when >= self.latest:
                    self.latest = when
                    self._interrupt(db, self.instance, "", changes)
            return
        if not source or not state or "total_duration" not in stats:
            return
        elapsed = max(0, timestamp(stats["total_duration"]))
        duration = min(elapsed, max(0, timestamp(stats["print_duration"])))
        filament = max(0, timestamp(stats["filament_used"]))
        if status["webhooks"]["state"] == "shutdown" and state == "in_progress":
            state = "klippy_shutdown"
        with self._observation() as (db, changes):
            if when < self.latest:
                return
            self.latest = when
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT serial,status,started,elapsed FROM runs WHERE instance=? AND source=?",
                (self.instance, source),
            ).fetchone()
            if row and row[1] not in ("staged", "in_progress"):
                return
            if row and row[1] == "in_progress" and state == "in_progress":
                if elapsed < row[3] or (not force and elapsed - row[3] < 30):
                    return
                if elapsed == row[3]:
                    return
            self._interrupt(db, self.instance, source, changes)
            if not row:
                # Only associate a live byte count with the same staged SD file.
                sd = status.get("virtual_sdcard", {})
                size = sd.get("file_size")
                path = sd.get("file_path")
                if self.active and self.active.source == source and self.active.size is not None:
                    size = self.active.size
                elif not (
                    isinstance(path, str)
                    and path.rsplit("/", 1)[-1] == source
                    and run_log.valid_size(size)
                ):
                    size = None
                number = db.execute(
                    """INSERT INTO runs(instance,source,name,metadata,status)
                       VALUES(?,?,?,?,'staged')""",
                    (self.instance, source, source, json.dumps({"size": size}) if size else "{}"),
                ).lastrowid
            else:
                number = row[0]
            if not row or row[2] is None:
                start = (
                    self.active.started
                    if self.active and self.active.source == source
                    else time.time() - elapsed
                )
                db.execute("UPDATE runs SET started=? WHERE serial=?", (start, number))
            else:
                start = row[2]
            end = None if state == "in_progress" else start + elapsed
            self._finish(db, number, state, end, elapsed, duration, filament)
            if state != "in_progress":
                changes.append(("finished", number))
            elif not row or row[1] == "staged":
                changes.append(("added", number))

    @staticmethod
    def _job(row):
        number, name, metadata, status, start, end, elapsed, duration, filament, exists, user = row
        return {
            "job_id": uid(number),
            "filename": name,
            "exists": bool(exists),
            "metadata": json.loads(metadata) or {"size": None},
            "status": status,
            "start_time": start,
            "end_time": end,
            "total_duration": elapsed,
            "print_duration": duration,
            "filament_used": filament,
            "user": user,
            "auxiliary_data": [],
        }

    @staticmethod
    def fluidd_job(job):
        """Fluidd deduplicates and restarts history entries by filename alone."""
        metadata = job["metadata"]
        if not job["exists"] or "uid" in metadata:
            return job
        parts = []
        if "plateindex" in metadata:
            parts.append("Plate " + metadata["plateindex"])
        if "consumable" in metadata:
            parts.extend(
                f"T{i}=1{'ABCD'[slot]}"
                for i, slot in enumerate(metadata["consumable"])
                if slot >= 0
            )
        if not parts:
            return job
        # Keep the parent folder for relative thumbnails. The closing bracket
        # cannot be a saved file suffix. Never rewrite shared event objects.
        parts.append("run " + job["job_id"])
        return dict(job, filename=job["filename"] + " [" + ", ".join(parts) + "]")

    def reprint(self, label):
        match = re.search(r", run ([0-9A-F]{6,15})\]$", label)
        if not match:
            raise Failure(400, "Invalid reprint selection")
        job = self.jobs({"uid": match[1]}, single=True)["job"]
        if (
            not job["exists"]
            or job["status"] == "in_progress"
            or job["filename"] == label
            or self.fluidd_job(job)["filename"] != label
        ):
            raise Failure(409, "History selection changed")
        return job["metadata"]

    def jobs(self, params, *, single=False):
        sql = self.SELECT
        with self.library.connect() as db:
            if single:
                if set(params) != {"uid"}:
                    raise ValueError("Expected job ID")
                row = db.execute(sql + " AND serial=?", (serial(params["uid"]),)).fetchone()
                if not row:
                    raise Failure(404, "Unknown job")
                return {"job": self._job(row)}
            if params.keys() - {"start", "limit", "since", "before", "order"}:
                raise ValueError("Unknown filter")
            start, limit = int(params.get("start", 0)), int(params.get("limit", 50))
            order = params.get("order", "desc")
            if not 0 <= start < 2**63 or not 0 <= limit <= 1000 or order not in ("asc", "desc"):
                raise ValueError("Invalid history page")
            args = []
            for key, op in (("since", ">"), ("before", "<")):
                if key in params:
                    sql += " AND started" + op + "?"
                    args.append(timestamp(params[key]))
            sql += (
                " ORDER BY started ASC,serial ASC"
                if order == "asc"
                else " ORDER BY started DESC,serial DESC"
            )
            rows = [
                self._job(row)
                for row in db.execute(sql + " LIMIT ? OFFSET ?", (*args, limit, start))
            ]
            return {"count": len(rows), "jobs": rows}

    def update(self, params):
        if set(params) != {"job_id", "update_fields", "update_value"}:
            raise ValueError("Expected a single history field")
        number = serial(params["job_id"])
        field, value = params["update_fields"], params["update_value"]
        if field == "user":
            if not isinstance(value, str) or not value.isprintable() or len(value) > 128:
                raise ValueError("Invalid user label")
        elif field == "filename":
            if not isinstance(value, str) or not value.lower().endswith(".gcode"):
                raise ValueError("Expected a G-code filename")
            validate_parts(value.split("/"))
        elif field == "status":
            if value not in (
                "completed",
                "cancelled",
                "error",
                "interrupted",
                "klippy_shutdown",
                "klippy_disconnect",
            ):
                raise ValueError("Expected a terminal outcome")
        elif field in (
            "start_time",
            "end_time",
            "total_duration",
            "print_duration",
            "filament_used",
        ):
            if type(value) not in (str, int, float):
                raise ValueError("Expected a measurement")
            value = timestamp(value)
            if not 0 <= value < 2**53:
                raise ValueError("Invalid measurement")
        else:
            raise ValueError("Invalid history field")
        with self.lock, self.library.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(self.SELECT + " AND serial=?", (number,)).fetchone()
            if not row:
                raise Failure(404, "Unknown job")
            job = self._job(row)
            if job["status"] == "in_progress":
                raise Failure(409, "Job still active")
            job[field] = value
            if job["print_duration"] > job["total_duration"] or (
                job["end_time"] is not None and job["end_time"] < job["start_time"]
            ):
                raise ValueError("Inconsistent history times")
            db.execute(
                """INSERT OR REPLACE INTO run_edits
                (run,user,filename,outcome,start_time,end_time,total_duration,print_duration,filament_used)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    number,
                    job["user"],
                    job["filename"],
                    job["status"],
                    job["start_time"],
                    job["end_time"],
                    job["total_duration"],
                    job["print_duration"],
                    job["filament_used"],
                ),
            )
        return {"result": "success"}

    def totals(self, *, reset=False):
        with self.library.connect() as db:
            if reset:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT jobs,elapsed,duration,filament,longest,longest_print FROM run_totals"
            ).fetchone()
            totals = dict(
                zip(
                    (
                        "total_jobs",
                        "total_time",
                        "total_print_time",
                        "total_filament_used",
                        "longest_job",
                        "longest_print",
                    ),
                    row,
                )
            )
            if reset:
                db.execute(
                    "UPDATE run_totals SET jobs=0,elapsed=0,duration=0,filament=0,longest=0,longest_print=0"
                )
                return {"last_totals": totals, "last_auxiliary_totals": []}
            return {"job_totals": totals, "auxiliary_totals": []}

    def delete(self, params):
        with self.library.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if params == {"all": "true"}:
                numbers = [
                    n
                    for (n,) in db.execute(
                        "SELECT serial FROM runs WHERE status NOT IN ('in_progress','staged','removed')"
                    )
                ]
            elif set(params) == {"uid"}:
                number = serial(params["uid"])
                row = db.execute("SELECT status FROM runs WHERE serial=?", (number,)).fetchone()
                if not row or row[0] in ("staged", "removed"):
                    raise Failure(404, "Unknown job")
                if row[0] == "in_progress":
                    raise Failure(409, "Job still active")
                numbers = [number]
            else:
                raise ValueError("Expected job ID or all=true")
            # Keep only the deduplication key while Klippy can repeat the
            # terminal sample. Totals have a separate lifetime.
            db.executemany(
                """UPDATE runs SET status='removed',name='',metadata='{}',revision=NULL,
                              started=NULL,ended=NULL,elapsed=0,duration=0,filament=0 WHERE serial=?""",
                ((n,) for n in numbers),
            )
            db.executemany("DELETE FROM run_edits WHERE run=?", ((n,) for n in numbers))
            return {"deleted_jobs": [uid(n) for n in numbers]}
