"""Local client preferences. No access to the system or vendor databases."""

import hashlib
import json
import re
import shutil
import time

if __package__:
    from .job_library import Failure
else:
    from job_library import Failure


LIMIT = 65536


def field(name):
    if (
        not isinstance(name, str)
        or not 0 < len(name) <= 256
        or not name.isprintable()
        or name in ("__proto__", "prototype", "constructor")
    ):
        raise Failure(400, "Invalid preference key")
    return name


def validate(value, depth=0):
    if depth > 32:
        raise Failure(400, "Preference nesting limit exceeded")
    if isinstance(value, dict):
        for name, child in value.items():
            field(name)
            validate(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            validate(child, depth + 1)


# These are client preferences, separate from live controller flags.
# Account credentials, network settings and broker profiles stay outside the library.
# The optional panel broker switch has a separate table excluded from preference backups.
DEFAULTS = {
    "general": {
        "video": "1",
        "sound": "1",
        "sleep_time": "5",
        "chamber_light": "1",
        "indicator_light": "1",
        "language": "en_US",
        "startup_guide": "1",
    },
    "printing": {"cache": "1", "polar_cooler": "1"},
    "box": {"auto_read_rfid": "1", "auto_refill": "1", "self_test": "1"},
    "ai": {
        "noodle_detection": "0",
        "sensitivity": "HIGH",
        "spool_detection": "0",
        "foreign_object_detection": "0",
        "bed_detection": "0",
    },
}


def preference(args, *, reset=False):
    section = field(args.get("section"))
    if reset and "key" not in args and section in DEFAULTS:
        return section
    key = field(args.get("key"))
    if key not in DEFAULTS.get(section, {}):
        raise Failure(403, "Unsupported client preference")
    return section + "." + key


def setting(item):
    if not isinstance(item, dict) or set(item) != {"section", "key", "value"}:
        raise Failure(400, "Expected a single preference")
    name = preference(item)
    value = item["value"]
    if type(value) is int:
        value = str(value)
    pattern = {
        "general.sleep_time": r"[0-9]{1,4}",
        "general.language": r"[a-z]{2,3}(?:[_-][A-Za-z]{2,4})?",
        "ai.sensitivity": r"LOW|MEDIUM|HIGH",
    }.get(name, "[01]")
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise Failure(400, "Invalid client preference")
    return name, value


class Preferences:
    def __init__(self, library):
        self.library = library
        with library.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS fluidd (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS client_config (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS preference_backups (name TEXT PRIMARY KEY, "
                "payload TEXT NOT NULL, digest TEXT NOT NULL)"
            )

    def maintain(self, method, action, args):
        # The library also holds jobs, history and the queue. Only restore
        # the two client-owned tables. Names never resolve to filesystem paths.
        if action == "compact" and method == "POST" and not args:
            with self.library.connect() as db:
                path = self.library.path
                before = path.stat().st_size
                if (
                    before > 64 * 1024**2
                    or shutil.disk_usage(path.parent).free < 2 * before + 16 * 1024**2
                ):
                    raise Failure(
                        409, "Insufficient space or library too large for online compaction"
                    )
                db.execute("VACUUM")
                return {"previous_size": before, "new_size": path.stat().st_size}
        create = action == "backup" and method == "POST"
        delete = action == "backup" and method == "DELETE"
        if create and not args:
            name = time.strftime("sqldb-backup-%Y%m%d-%H%M%S.db")
        elif (create or delete or (action == "restore" and method == "POST")) and set(args) == {
            "filename"
        }:
            name = args["filename"]
        else:
            raise Failure(400, "Unexpected database parameters")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", name):
            raise Failure(400, "Expected a backup name")
        with self.library.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload,digest FROM preference_backups WHERE name=?", (name,)
            ).fetchone()
            if create:
                if (
                    not row
                    and db.execute("SELECT count(*) FROM preference_backups").fetchone()[0] >= 16
                ):
                    raise Failure(409, "Delete a backup first")
                dashboard = db.execute("SELECT data FROM fluidd WHERE id=1").fetchone()
                data = {
                    "fluidd": json.loads(dashboard[0]) if dashboard else {},
                    "config": dict(db.execute("SELECT name,value FROM client_config")),
                }
                payload = json.dumps(data, separators=(",", ":"), allow_nan=False)
                if len(payload) > LIMIT + 4096:
                    raise Failure(413, "Settings backup too large")
                db.execute(
                    "INSERT OR REPLACE INTO preference_backups VALUES(?,?,?)",
                    (name, payload, hashlib.sha256(payload.encode()).hexdigest()),
                )
            elif not row:
                raise Failure(404, "Unknown settings backup")
            elif delete:
                db.execute("DELETE FROM preference_backups WHERE name=?", (name,))
            else:
                return self._restore(db, *row)
        return {"backup_path": "backup/database/" + name}

    @staticmethod
    def _restore(db, payload, digest):
        if (
            not isinstance(payload, str)
            or len(payload) > LIMIT + 4096
            or hashlib.sha256(payload.encode()).hexdigest() != digest
        ):
            raise Failure(409, "Damaged settings backup")
        data = json.loads(payload)
        if (
            not isinstance(data, dict)
            or set(data) != {"fluidd", "config"}
            or not all(isinstance(v, dict) for v in data.values())
        ):
            raise Failure(409, "Unsupported settings backup")
        validate(data["fluidd"])
        dashboard = json.dumps(data["fluidd"], allow_nan=False, separators=(",", ":"))
        if len(dashboard) > LIMIT:
            raise Failure(413, "Dashboard settings exceed 64 KiB")
        records = []
        for name, value in data["config"].items():
            section, _, key = name.partition(".")
            records.append(setting({"section": section, "key": key, "value": value}))
        db.execute("DELETE FROM fluidd")
        db.execute("DELETE FROM client_config")
        if data["fluidd"]:
            db.execute("INSERT INTO fluidd VALUES(1,?)", (dashboard,))
        db.executemany("INSERT INTO client_config VALUES(?,?)", records)
        return {
            "restored_tables": ["fluidd", "client_config"],
            "restored_namespaces": ["fluidd"] if data["fluidd"] else [],
        }

    def config(self, method, action, args):
        with self.library.connect() as db:
            if method == "POST" and action == "select_all" and not args:
                values = {s + "." + k: v for s, keys in DEFAULTS.items() for k, v in keys.items()}
                for name, value in db.execute("SELECT name,value FROM client_config"):
                    if name in values:
                        values[name] = value
                return values
            if (
                method == "POST"
                and action == "select"
                and not args.keys() - {"section", "key", "default"}
            ):
                name = preference(args)
                row = db.execute("SELECT value FROM client_config WHERE name=?", (name,)).fetchone()
                value = row[0] if row else args.get("default")
                if value is None:
                    return {"status": "error", "message": f"Config item '{name}' not found"}
                return {"status": "success", "result": {name: value}}
            if method == "POST" and action == "update":
                name, value = setting(args)
                db.execute("INSERT OR REPLACE INTO client_config VALUES(?,?)", (name, value))
                return {"status": "success", "result": {name: value}}
            if method == "POST" and action == "update_batch" and set(args) == {"items"}:
                items = args["items"]
                if not isinstance(items, list) or len(items) > 64:
                    raise Failure(400, "Expected up to 64 preferences")
                records = [setting(item) for item in items]
                db.executemany("INSERT OR REPLACE INTO client_config VALUES(?,?)", records)
                return {
                    "status": "success",
                    "count": len(records),
                    "result": [{name: value} for name, value in records],
                }
            if method == "DELETE" and action == "delete" and not args.keys() - {"section", "key"}:
                name = preference(args, reset=True)
                if "key" in args:
                    db.execute("DELETE FROM client_config WHERE name=?", (name,))
                else:
                    db.executemany(
                        "DELETE FROM client_config WHERE name=?",
                        ((name + "." + k,) for k in DEFAULTS[name]),
                    )
                return {
                    "status": "success",
                    "message": f"Config item '{name}' deleted successfully",
                }
        raise Failure(400, "Invalid configuration request")

    def listing(self):
        with self.library.connect() as db:
            present = db.execute("SELECT 1 FROM fluidd").fetchone()
            backups = [
                r[0] for r in db.execute("SELECT name FROM preference_backups ORDER BY name")
            ]
        return {"namespaces": ["fluidd"] if present else [], "backups": backups}

    def item(self, method, args):
        if args.get("namespace") != "fluidd":
            raise Failure(403, "Unsupported client namespace")
        key = args.get("key")
        expected = {"namespace", "key", "value"} if method == "POST" else {"namespace", "key"}
        if set(args) != expected and not (method == "GET" and set(args) == {"namespace"}):
            raise Failure(400, "Invalid preference parameters")
        if key is None and method == "GET":
            parts = []
        else:
            parts = key.split(".") if isinstance(key, str) else key
            if not isinstance(parts, list) or not 1 <= len(parts) <= 32:
                raise Failure(400, "Expected a preference key")
            for name in parts:
                field(name)

        with self.library.connect() as db:
            if method != "GET":
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM fluidd WHERE id=1").fetchone()
            root = json.loads(row[0]) if row else {}
            node = root
            parents = []
            for name in parts[:-1]:
                if method == "POST":
                    node.setdefault(name, {})
                if name not in node:
                    raise Failure(404, "Unknown preference")
                if not isinstance(node[name], dict):
                    raise Failure(409, "Expected a preference group")
                parents.append((node, name))
                node = node[name]
            if method == "POST":
                value = node[parts[-1]] = args["value"]
            elif not parts:
                value = root
            elif parts[-1] not in node:
                raise Failure(404, "Unknown preference")
            elif method == "DELETE":
                value = node.pop(parts[-1])
                for parent, name in reversed(parents):
                    if parent[name]:
                        break
                    del parent[name]
            else:
                value = node[parts[-1]]
            if method != "GET":
                validate(root)
                data = json.dumps(root, allow_nan=False, separators=(",", ":"))
                if len(data) > LIMIT:
                    raise Failure(413, "Dashboard settings exceed 64 KiB")
                if root:
                    db.execute("INSERT OR REPLACE INTO fluidd VALUES(1, ?)", (data,))
                else:
                    db.execute("DELETE FROM fluidd")
        return {"namespace": "fluidd", "key": key, "value": value}
