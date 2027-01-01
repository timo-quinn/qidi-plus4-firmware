"""Loopback HTTP bridge for trusted slicers on a commissioned print host."""

import argparse
import contextlib
import hmac
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import zipfile
import zlib
from email.parser import BytesHeaderParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

if __package__:
    from . import printctl, studio
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import printctl
    import studio

MAX_JOB = 256 * 1024**2
CHUNK = 65536
MAX_FIELDS = 8192
VERSION = "plus4-independent"
ACTIONS = {"PAUSE": "pause", "RESUME": "resume", "CANCEL_PRINT": "cancel"}
RESERVE = 32 * 1024**2


class Failure(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def require(condition):
    if not condition:
        raise Failure(400, "Invalid or unsupported request")


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def fields(stream, length, boundary, target):
    """Read bounded form parts, streaming file bytes without line assumptions."""
    require(boundary and re.fullmatch(r"[A-Za-z0-9_.-]{1,70}", boundary))
    marker = b"--" + boundary.encode()
    remaining = length

    def line():
        nonlocal remaining
        data = stream.readline(min(remaining, MAX_FIELDS + 1))
        remaining -= len(data)
        require(len(data) <= MAX_FIELDS and data.endswith(b"\r\n"))
        return data[:-2]

    require(line() == marker)
    result = {}
    while True:
        header = bytearray()
        while True:
            part = line()
            if not part:
                break
            header.extend(part + b"\r\n")
            require(len(header) <= MAX_FIELDS)
        headers = BytesHeaderParser().parsebytes(bytes(header))
        require(headers.get_content_disposition() == "form-data")
        name = headers.get_param("name", header="content-disposition")
        require(name in ("root", "path", "print", "plateindex", "file") and name not in result)
        if name == "file":
            filename = headers.get_filename()
            require(filename and isinstance(filename, str))
            result[name] = filename
            # Both slicers put the file last. Consume exactly the declared
            # payload so embedded newlines or boundary-like bytes survive.
            end = b"\r\n" + marker + b"--\r\n"
            require(0 < remaining - len(end) <= MAX_JOB)
            while remaining > len(end):
                data = stream.read(min(remaining - len(end), CHUNK))
                require(data)
                target.write(data)
                remaining -= len(data)
            require(stream.read(len(end)) == end)
            return result
        result[name] = line().decode("utf-8")
        require(line() == marker)


def select_plate(source, plate, out):
    require(re.fullmatch(r"[1-9][0-9]{0,3}", plate))
    expected = "Metadata/plate_" + plate + ".gcode"
    with zipfile.ZipFile(source) as archive:
        entries = [item for item in archive.infolist() if item.filename == expected]
        require(len(entries) == 1)
        entry = entries[0]
        require(
            0 < entry.file_size <= MAX_JOB
            and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            and not entry.flag_bits & 1
        )
        if shutil.disk_usage(out.parent).free < entry.file_size + RESERVE:
            raise Failure(507, "Insufficient runtime storage")
        with archive.open(entry) as src, out.open("xb") as dst:
            shutil.copyfileobj(src, dst, CHUNK)
            require(dst.tell() == entry.file_size)


def receive(stream, size, boundary, directory):
    if shutil.disk_usage(directory).free < size + RESERVE:
        raise Failure(507, "Insufficient runtime storage")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        path = Path(f.name)
        try:
            info = fields(stream, size, boundary, f)
            require(info.get("root", "gcodes") == "gcodes")
            require(info.get("print", "false") in ("true", "false"))
            name = info["file"]
            folder = info.get("path", "")
            parts = (folder.split("/") if folder else []) + [name]
            require(
                all(
                    0 < len(p) <= 255
                    and p.strip() == p
                    and p not in (".", "..")
                    and p.isprintable()
                    and "/" not in p
                    and "\\" not in p
                    for p in parts
                )
            )
            require(len(parts) <= 16)
            f.close()
            if name.lower().endswith(".3mf"):
                selected = path.with_suffix(".gcode")
                try:
                    select_plate(path, info.get("plateindex", "1"), selected)
                except Exception:
                    if selected.exists():
                        selected.unlink()
                    raise
                path.unlink()
                path = selected
            else:
                require(name.lower().endswith(".gcode") and "plateindex" not in info)
            return "/".join(parts), path, info.get("print") == "true"
        except Exception:
            f.close()
            path.unlink()
            raise


class Server(ThreadingHTTPServer):
    """A single-session inbox. Only opaque private paths reach printctl."""

    daemon_threads = False

    def __init__(self, work, key, *, port=17125, control=False, studio_profile=False):
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise ValueError("Use a private 32-byte hexadecimal API key")
        self.key, self.work, self.control = key, work, control
        self.studio_profile = studio_profile
        self.instance = None
        self.snapshot()
        self.jobs = {}
        self.lock = threading.Lock()
        self.connections = threading.BoundedSemaphore(12)
        self.inbox = tempfile.TemporaryDirectory(dir=work)
        super().__init__(("127.0.0.1", port), Handler)

    def server_close(self):
        super().server_close()
        self.inbox.cleanup()

    def process_request(self, request, address):
        if not self.connections.acquire(False):
            self.shutdown_request(request)
            return
        request.settimeout(15)
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.connections.release()

    def snapshot(self):
        report = printctl.request(
            self.work,
            "objects/query",
            timeout=3,
            objects=dict.fromkeys(printctl.OBJECTS + ("display_status",)),
        )
        status = report["status"]
        instance = status.get("plus4_handover", {}).get("instance")
        if not instance or self.instance not in (None, instance):
            raise Failure(409, "Restart the bridge for this print service")
        self.instance = instance
        return report

    def mode(self):
        colour = self.snapshot()["status"]["plus4_handover"]["colour"]
        if colour:
            return "start-auto" if colour["automatic"] else "start-colour"
        return "start"

    def start(self, name):
        if name not in self.jobs:
            raise Failure(404, "Unknown upload")
        printctl.operate(self.work, self.mode(), self.jobs[name])

    def item(self, name):
        stat = self.jobs[name].stat()
        return {"path": name, "modified": stat.st_mtime, "size": stat.st_size, "permissions": "rw"}

    @contextlib.contextmanager
    def exclusive(self):
        if not self.lock.acquire(False):
            raise Failure(409, "Upload or start already in progress")
        try:
            yield
        finally:
            self.lock.release()

    def store(self, stream, length, boundary):
        with self.exclusive():
            if len(self.jobs) >= 256:
                raise Failure(507, "Inbox full")
            name, path, start = receive(stream, length, boundary, Path(self.inbox.name))
            if self.studio_profile:
                translated = path.with_suffix(".translated")
                try:
                    if shutil.disk_usage(path.parent).free < path.stat().st_size + RESERVE:
                        raise Failure(507, "Insufficient runtime storage")
                    studio.translate(path, translated, self.mode())
                finally:
                    path.unlink()
                path = translated
            old = self.jobs.get(name)
            self.jobs[name] = path
            if old:
                old.unlink()
            if start:
                self.start(name)
            return {
                "item": dict(self.item(name), root="gcodes"),
                "print_started": start,
                "print_queued": False,
                "action": "modify_file" if old else "create_file",
            }


def query(report, params):
    status = report["status"]
    allowed = {k: status[k] for k in printctl.OBJECTS if k in status and k != "plus4_handover"}
    sd = allowed.get("virtual_sdcard", {})
    allowed["virtual_sdcard"] = {k: v for k, v in sd.items() if k != "file_path"}
    allowed["display_status"] = status.get("display_status") or {"progress": sd.get("progress", 0)}
    if params is None:
        return {"objects": sorted(allowed)}
    require(params)
    result = {}
    for key, value in params.items():
        if key in allowed:
            data = allowed[key]
            result[key] = {k: data[k] for k in value.split(",") if k in data} if value else data
    return {"eventtime": report["eventtime"], "status": result}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = VERSION

    def log_message(self, *args):
        pass

    def reply(self, code, result):
        body = json.dumps(result, allow_nan=False).encode()
        self.close_connection = True
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        self.close_connection = True
        server = self.server
        keys = self.headers.get_all("X-Api-Key", [])
        if len(keys) != 1 or not hmac.compare_digest(keys[0].encode(), server.key.encode()):
            raise Failure(401, "API key required")
        if self.headers.get("Origin") or self.headers.get("Transfer-Encoding"):
            raise Failure(403, "Direct slicer requests only")
        url = urlsplit(self.path)
        require(not url.scheme and not url.netloc and not url.fragment)
        params = unique(parse_qsl(url.query, keep_blank_values=True, max_num_fields=64))
        report = server.snapshot()
        path = url.path
        if self.command == "GET":
            if path == "/api/version":
                return 200, {
                    "api": "0.1",
                    "server": VERSION,
                    "text": "OctoPrint compatibility / " + VERSION,
                }
            if path == "/server/info":
                state = report["status"]["webhooks"]["state"]
                return 200, {
                    "result": {
                        "moonraker_version": VERSION,
                        "klippy_connected": True,
                        "klippy_state": state,
                    }
                }
            if path in ("/printer/objects/list", "/printer/objects/query"):
                return 200, {"result": query(report, params if path.endswith("/query") else None)}
            if path == "/server/files/list":
                require(params in ({}, {"root": "gcodes"}))
                with server.exclusive():
                    return 200, {"result": [server.item(name) for name in sorted(server.jobs)]}
            raise Failure(404, "Unknown endpoint")
        if not server.control:
            raise Failure(403, "Read-only bridge")
        lengths = self.headers.get_all("Content-Length", [])
        require(len(lengths) <= 1)
        length = int(lengths[0]) if lengths else 0
        require(0 <= length <= MAX_JOB + MAX_FIELDS * 12)
        if path == "/server/files/upload":
            require(
                not params and length and self.headers.get_content_type() == "multipart/form-data"
            )
            return 201, server.store(self.rfile, length, self.headers.get_boundary())
        if length:
            require(length <= MAX_FIELDS and self.headers.get_content_type() == "application/json")
            data = self.rfile.read(length)
            require(len(data) == length)
            body = json.loads(data, object_pairs_hook=unique)
            require(isinstance(body, dict) and not params.keys() & body.keys())
            params.update(body)
        if path == "/printer/print/start":
            require(set(params) == {"filename"} and isinstance(params["filename"], str))
            with server.exclusive():
                server.start(params["filename"])
        else:
            if path == "/printer/gcode/script":
                require(set(params) == {"script"} and isinstance(params["script"], str))
                action = ACTIONS.get(params["script"].strip().upper())
                require(action)
            elif path in ("/printer/print/pause", "/printer/print/resume", "/printer/print/cancel"):
                require(not params)
                action = path.rsplit("/", 1)[1]
            else:
                raise Failure(404, "Unknown endpoint")
            server.snapshot()
            printctl.operate(server.work, action)
        return 200, {"result": "ok"}

    def do_GET(self):
        try:
            code, body = self.dispatch()
        except Failure as exc:
            code, body = exc.status, {"error": {"code": exc.status, "message": exc.message}}
        except (ValueError, zipfile.BadZipFile, zlib.error, EOFError, RecursionError):
            code, body = 400, {"error": {"code": 400, "message": "Invalid job or printer state"}}
        except (OSError, KeyError, RuntimeError):
            code, body = 503, {"error": {"code": 503, "message": "Check printer before retrying"}}
        self.reply(code, body)

    do_POST = do_GET


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--control", action="store_true", help="Enable trusted job upload and controls"
    )
    parser.add_argument(
        "--studio-profile",
        action="store_true",
        help="Require and translate the supported Plus4 0.4 mm machine sequence",
    )
    args = parser.parse_args()
    work = printctl.WORK
    if os.geteuid() == 0 or work.stat().st_uid != os.geteuid() or work.stat().st_mode & 0o077:
        parser.error("Run as print service owner with private runtime directory")
    import secrets

    key = secrets.token_hex(32)
    with Server(work, key, control=args.control, studio_profile=args.studio_profile) as server:
        keyfile = Path(server.inbox.name) / "api-key"
        keyfile.write_text(key, encoding="ascii")
        print("Loopback API on 17125, temporary key file", keyfile, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
