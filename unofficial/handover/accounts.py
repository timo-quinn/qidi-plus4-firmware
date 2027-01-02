"""Opt-in Moonraker local users. Management requires the operator key or an explicitly trusted panel."""

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque

if __package__:
    from .job_library import Failure
else:
    from job_library import Failure


def password_hash(password, salt, *, setting=False):
    minimum = 15 if setting else 1
    if not isinstance(password, str) or not minimum <= len(password) <= 256:
        raise Failure(400, "Use 15 to 256 characters for a new password")
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf8"), salt, 600000)


def username(args):
    name = args.get("username")
    if (
        not isinstance(name, str)
        or not re.fullmatch("[A-Za-z0-9_.-]{1,64}", name)
        or name.casefold() in ("_api_key_", "_trusted_user_")
    ):
        raise Failure(400, "Invalid local username")
    return name


def fields(args, *names):
    if set(args) != set(names):
        raise Failure(400, "Invalid account parameters")


def public(name, created):
    return {"username": name, "source": "moonraker", "created_on": created}


class Accounts:
    def __init__(self, library):
        import jwt

        self.jwt = jwt
        self.key = secrets.token_bytes(32)
        self.library = library
        self.lock = threading.RLock()
        self.sessions = {}
        self.revision = secrets.token_hex(16)
        self.attempts = deque()
        self.fake = secrets.token_bytes(16)
        with library.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS local_users (name TEXT PRIMARY KEY,created REAL,salt BLOB,verifier BLOB)"
            )

    def issue(self, name, action, refresh=None):
        now = int(time.time())

        def token(kind, seconds):
            return self.jwt.encode(
                {
                    "iss": "Moonraker",
                    "sub": name,
                    "token_type": kind,
                    "iat": now,
                    "exp": now + seconds,
                    "jti": secrets.token_hex(16),
                },
                self.key,
                algorithm="HS256",
            )

        access = token("access", 3600)
        if refresh is None:
            refresh = token("refresh", 7 * 86400)
        self.sessions[refresh] = (name, access)
        while len(self.sessions) > 64:
            self.sessions.pop(next(iter(self.sessions)))
        return {
            "username": name,
            "source": "moonraker",
            "token": access,
            "refresh_token": refresh,
            "action": action,
        }

    def identify(self, token, *, refresh=False):
        if not isinstance(token, str) or not token.isascii() or len(token) > 2048:
            raise Failure(401, "Invalid session")
        with self.lock:
            # Check membership first. Valid signatures alone cannot restore a revoked session.
            if refresh:
                session = self.sessions.get(token)
            else:
                session = next(
                    (s for s in self.sessions.values() if hmac.compare_digest(s[1], token)), None
                )
            if session:
                try:
                    self.jwt.decode(
                        token,
                        self.key,
                        algorithms=["HS256"],
                        issuer="Moonraker",
                        options={"require": ["sub", "exp", "iat"]},
                    )
                except self.jwt.InvalidTokenError:
                    pass
                else:
                    return session[0]
        raise Failure(401, "Invalid session")

    def revoke(self, name):
        self.sessions = {key: value for key, value in self.sessions.items() if value[0] != name}

    def verify(self, db, name, password):
        now = time.monotonic()
        while self.attempts and self.attempts[0] < now - 60:
            self.attempts.popleft()
        if len(self.attempts) >= 10:
            raise Failure(429, "Login temporarily unavailable")
        row = db.execute("SELECT salt,verifier FROM local_users WHERE name=?", (name,)).fetchone()
        candidate = password_hash(password, row[0] if row else self.fake)
        if not row or not hmac.compare_digest(row[1], candidate):
            self.attempts.append(now)
            raise Failure(401, "Invalid credentials")

    def panel_view(self, route):
        with self.lock:
            rows = self.request("GET", "/access/users/list", {}, admin=True)["users"]
            return {
                "route": route,
                "revision": self.revision,
                "names": [row["username"] for row in rows],
            }

    def panel_change(self, action, revision, args):
        # Compare and mutate under the same lock as HTTP and WebSocket edits.
        with self.lock:
            if not isinstance(args, dict) or self.revision != revision:
                raise Failure(409, "Account selection changed")
            if action == "account-create":
                fields(args, "username", "password")
                with self.library.connect() as db:
                    self.create(db, args)
            elif action == "account-reset":
                self.request("POST", "/access/user/password_by_name", args, admin=True)
            elif action == "account-delete":
                self.request("DELETE", "/access/user", args, admin=True)
            else:
                raise Failure(400, "Invalid account operation")

    def request(self, method, path, args, *, admin=False, token=None):
        with self.lock:
            if method == "GET" and path == "/access/info":
                fields(args)
                return {
                    "default_source": "moonraker",
                    "available_sources": ["moonraker"],
                    "login_required": True,
                    "trusted": False,
                }
            if method == "POST" and path == "/access/refresh_jwt":
                fields(args, "refresh_token")
                name = self.identify(args["refresh_token"], refresh=True)
                return self.issue(name, "user_jwt_refresh", args["refresh_token"])
            actor = self.identify(token) if token else None
            if method == "POST" and path == "/access/logout":
                fields(args)
                if not actor:
                    raise Failure(403, "Local user session required")
                self.revoke(actor)
                return {"username": actor, "action": "user_logged_out"}
            with self.library.connect() as db:
                if method == "POST" and path == "/access/login":
                    name = self.credentials(args)
                    self.verify(db, name, args["password"])
                    return self.issue(name, "user_logged_in")
                if method == "GET" and path == "/access/user":
                    fields(args)
                    if not actor:
                        return {"username": None, "source": None, "created_on": None}
                    created = db.execute(
                        "SELECT created FROM local_users WHERE name=?", (actor,)
                    ).fetchone()[0]
                    return public(actor, created)
                if method == "POST" and path == "/access/user/password":
                    fields(args, "password", "new_password")
                    if not actor:
                        raise Failure(403, "Local user session required")
                    self.verify(db, actor, args["password"])
                    return self.replace(db, actor, args["new_password"], "user_password_reset")
                if not admin:
                    raise Failure(403, "Bridge API key required")
                if method == "GET" and path == "/access/users/list":
                    fields(args)
                    return {
                        "users": [
                            public(*row)
                            for row in db.execute(
                                "SELECT name,created FROM local_users ORDER BY name"
                            )
                        ]
                    }
                if method == "POST" and path == "/access/user":
                    name = self.create(db, args)
                elif method == "POST" and path == "/access/user/password_by_name":
                    fields(args, "username", "new_password")
                    return self.replace(
                        db, username(args), args["new_password"], "user_password_reset_by_name"
                    )
                elif method == "DELETE" and path == "/access/user":
                    fields(args, "username")
                    name = username(args)
                    if not db.execute("DELETE FROM local_users WHERE name=?", (name,)).rowcount:
                        raise Failure(404, "Unknown user")
                    self.revision = secrets.token_hex(16)
                    self.revoke(name)
                    return {"username": name, "action": "user_deleted"}
                else:
                    raise Failure(404, "Unknown account route")
            return self.issue(name, "user_created")

    def create(self, db, args):
        name = self.credentials(args)
        if db.execute("SELECT count(*) FROM local_users").fetchone()[0] >= 32:
            raise Failure(409, "Account limit reached")
        salt = secrets.token_bytes(16)
        if not db.execute(
            "INSERT OR IGNORE INTO local_users VALUES(?,?,?,?)",
            (
                name,
                time.time(),
                salt,
                password_hash(args["password"], salt, setting=True),
            ),
        ).rowcount:
            raise Failure(409, "Account exists")
        self.revision = secrets.token_hex(16)
        return name

    def credentials(self, args):
        if (
            args.get("source", "moonraker") != "moonraker"
            or "password" not in args
            or args.keys() - {"username", "password", "source"}
        ):
            raise Failure(400, "Expected local user credentials")
        return username(args)

    def replace(self, db, name, password, action):
        salt = secrets.token_bytes(16)
        if not db.execute(
            "UPDATE local_users SET salt=?,verifier=? WHERE name=?",
            (salt, password_hash(password, salt, setting=True), name),
        ).rowcount:
            raise Failure(404, "Unknown user")
        self.revision = secrets.token_hex(16)
        self.revoke(name)
        return {"username": name, "action": action}
