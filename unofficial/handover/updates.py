"""Moonraker update interface backed by operator-provisioned offline installers."""

import json
import os
import re
import secrets
import stat
import threading

if __package__:
    from .job_library import Failure
else:
    from job_library import Failure


CORE = {"system", "klipper", "moonraker"}
VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,95}")


def unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError
    return result


def read(path):
    if not path:
        return {}
    try:
        if path.is_symlink():
            raise ValueError
        with open(
            path,
            "rb",
            opener=lambda p, f: os.open(
                p, f | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            ),
        ) as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > 32768
                or (
                    os.name == "posix"
                    and (info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022)
                )
            ):
                raise ValueError
            data = source.read(32769)
        if len(data) > 32768:
            raise ValueError
        records = json.loads(data, object_pairs_hook=unique)
        if not isinstance(records, dict) or not 1 <= len(records) <= 12:
            raise ValueError
        for name, row in records.items():
            if (
                not re.fullmatch("[a-z][a-z0-9_-]{0,47}", name)
                or name in ("full", "client", "status", "recover")
                or not isinstance(row, dict)
                or set(row) != {"version", "remote_version", "rollback_version"}
                or any(
                    not isinstance(v, str) or not VERSION.fullmatch(v)
                    for k, v in row.items()
                    if k != "rollback_version" or v is not None
                )
            ):
                raise ValueError
        return records
    except (OSError, ValueError, RecursionError):
        raise Failure(503, "Check the local update inventory") from None


class Manager:
    def __init__(self, path, events):
        self.path = path
        self.events = events
        self.lock = threading.Lock()
        self.names = set(read(path))
        self.offer = None

    def panel_view(self, route, blocked):
        # Bind a single confirmation to the entire inventory, including rollback.
        unavailable = [route, "", "", ""]
        if blocked or not self.lock.acquire(False):
            return unavailable
        try:
            try:
                items = self.inventory()
            except Failure:
                self.offer = None
                return unavailable
            row = items["system"]
            current, target = row["version"], row["remote_version"]
            if max(len(current), len(target)) > 16:
                self.offer = None
                return unavailable
            if not self.offer or self.offer[1] != items:
                self.offer = (secrets.token_hex(16), items)
            return [route, self.offer[0], current, target]
        finally:
            self.lock.release()

    def panel_apply(self, token, install):
        offer = self.offer
        if not offer or not isinstance(token, str) or token != offer[0]:
            raise Failure(409, "No matching panel offer")

        def before_start():
            if self.inventory() != offer[1]:
                raise Failure(409, "Update inventory changed during reservation")

        return self.apply("system", {}, lambda unit: install(unit, before_start), offer=offer)

    def inventory(self):
        items = read(self.path)
        if set(items) != self.names:
            raise Failure(409, "Component list changed. Restart the bridge")
        return items

    def status(self, args):
        if args.keys() - {"refresh"} or str(args.get("refresh", False)).lower() not in (
            "true",
            "false",
        ):
            raise Failure(400, "Expected optional refresh flag")
        result = {}
        for name, row in self.inventory().items():
            item = dict(row, name=name, configured_type="zip", channel="stable", is_valid=True)
            if name == "system":
                packages = [name] if row["version"] != row["remote_version"] else []
                item.update(
                    configured_type="system", package_count=len(packages), package_list=packages
                )
            elif name not in CORE:
                item.update(configured_type="web")
            result[name] = item
        return {"version_info": result, "busy": self.lock.locked()}

    def select(self, action, args):
        if action in ("client", "recover"):
            name = args.get("name")
            options = {"name"} if action == "client" else {"name", "hard", "update_deps"}
            if (
                args.keys() - options
                or not isinstance(name, str)
                or (action == "client" and name in CORE)
                or any(str(args.get(k, False)).lower() != "false" for k in ("hard", "update_deps"))
            ):
                raise Failure(400, "Expected a configured component without extra actions")
        elif action in CORE | {"full"} and not args:
            name = action
        else:
            raise Failure(400, "Invalid update request")
        if action != "full" and name not in self.names:
            raise Failure(404, "Unknown update component")
        return name

    def apply(self, action, args, install, *, offer=None):
        name = self.select(action, args)
        if not self.lock.acquire(False):
            raise Failure(409, "Update already running")
        proc = secrets.randbits(48)

        def notify(message, done):
            self.events.publish(
                "notify_update_response",
                {"message": message, "application": name, "proc_id": proc, "complete": done},
            )

        try:
            previous, self.offer = self.offer, None
            before = self.inventory()
            if offer and (
                previous is not offer
                or offer[1] != before
                or before["system"]["version"] == before["system"]["remote_version"]
            ):
                raise Failure(409, "Panel selection changed")
            recover = action == "recover"
            key = "rollback_version" if recover else "remote_version"
            targets = {
                n: row[key] if name in (n, "full") else row["version"] for n, row in before.items()
            }
            if None in targets.values():
                raise Failure(409, "No recovery version")
            if all(before[n]["version"] == v for n, v in targets.items()):
                notify("Already at the selected version", True)
                return "ok"
            unit = "plus4-" + ("recover" if recover else "update") + "-" + name + ".service"
            notify("Running local installer", False)
            with install(unit):
                after = self.inventory()
                if any(after[n]["version"] != v for n, v in targets.items()):
                    raise Failure(502, "Installed versions do not match the requested change")
            notify("Verified installed versions", True)
        except (Failure, OSError, RuntimeError, ValueError, KeyError):
            notify("Update unconfirmed. Check the local installer", True)
            raise
        finally:
            self.lock.release()
        self.events.publish("notify_update_refreshed", self.status({}))
        return "ok"
