"""Fluidd preferences only. No access to the system or vendor databases."""

import json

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


class Preferences:
    def __init__(self, library):
        self.library = library
        with library.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS fluidd (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)"
            )

    def listing(self):
        with self.library.connect() as db:
            present = db.execute("SELECT 1 FROM fluidd").fetchone()
        return {"namespaces": ["fluidd"] if present else [], "backups": []}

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
