"""Check or stage an inactive Plus4 host bundle for one hlab inventory entry."""

import argparse
import hashlib
import json
import re
import shlex
import subprocess
from pathlib import Path

from . import remote_agent
from .plus4_firmware import VERSION


def target(items, name):
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise ValueError("Require a single hlab inventory entry")
    item = items[0]
    if item.get("name") != name or item.get("model") != "plus4" or item.get("firmware") != "stock":
        raise ValueError("Require an exact stock Plus4 printer name")
    if any(
        type(item.get(k)) is not int or not 1 <= item[k] <= 65535 for k in ("port", "moonrakerPort")
    ):
        raise ValueError("Invalid inventory port")
    user = item.get("user", "")
    if (
        user == "root"
        or not re.fullmatch(r"[a-z_][a-z0-9_-]*", user)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", item.get("address", ""))
        or item.get("moonrakerURL")
    ):
        raise ValueError("Require a non-root SSH user, a host name or IPv4 and local Moonraker")
    return item


def payload(bundle, sha):
    if not bundle or not sha or not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("Stage requires --bundle and a trusted lowercase --sha256")
    with bundle.open("rb") as src:
        data = src.read(remote_agent.MAX_BYTES + 1)
    if len(data) > remote_agent.MAX_BYTES or hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("Local bundle size or SHA-256 mismatch")
    return data


def execute(action, name, *, config=None, bundle=None, sha256=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) or name.lower() == "all":
        raise ValueError("Specify one exact inventory name")
    if action == "check" and bundle is None and sha256 is None:
        data = b""
    elif action == "stage":
        data = payload(bundle, sha256)
    else:
        raise ValueError("Use check without a bundle or stage with one")
    command = ["hlab"]
    if config:
        command.extend(["--config", str(config)])

    def hlab(operation):
        result = subprocess.run(
            [*command, "printer", operation, name, "-o", "json"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode:
            raise ValueError(f"hlab printer {operation} failed")
        return json.loads(result.stdout)

    printer = target(hlab("printers"), name)
    rows = hlab("status")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError("Expected one hlab status")
    status = rows[0]
    # hlab omits zero-valued targets. The receiver requires explicit zeros
    # for every configured heater, including the chamber, on loopback.
    if (
        any(status.get(k) != printer[k] for k in ("name", "address", "model", "firmware"))
        or status.get("reachable") is not True
        or status.get("error")
        or status.get("klippyState") != "ready"
        or status.get("paused") is not False
        or status.get("printState") not in ("standby", "complete", "cancelled")
        or status.get("idleState") not in ("Idle", "Ready")
        or status.get("extruderTarget", 0) != 0
        or status.get("bedTarget", 0) != 0
    ):
        raise ValueError("hlab could not confirm the selected printer is idle and ready")
    ssh = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ForwardAgent=no",
        "-p",
        str(printer["port"]),
    ]
    if printer.get("identityFile"):
        ssh.extend(
            ["-o", "IdentitiesOnly=yes", "-i", str(Path(printer["identityFile"]).expanduser())]
        )
    # Read exactly the receiver source, leaving binary stdin for the bundle.
    source = Path(remote_agent.__file__).read_bytes()
    loader = f"import sys; exec(compile(sys.stdin.buffer.read({len(source)}),'<receiver>','exec'))"
    command = shlex.join(
        [
            "python3",
            "-I",
            "-B",
            "-c",
            loader,
            action,
            str(printer["moonrakerPort"]),
            VERSION,
            sha256 or "",
        ]
    )
    result = subprocess.run(
        [*ssh, printer["user"] + "@" + printer["address"], command],
        input=source + data,
        capture_output=True,
        timeout=300,
        check=False,
    )
    if not result.stdout:
        raise ValueError("SSH or bootstrap failed. Check host key, login and Python 3")
    report = json.loads(result.stdout)
    if result.returncode:
        raise ValueError(report.get("refused", "Remote operation failed"))
    if (
        report.get("state") not in ({"eligible"} if action == "check" else {"staged", "unchanged"})
        or report.get("active") is not False
        or report.get("version") != VERSION
        or report.get("sha256") != (sha256 or "")
    ):
        raise ValueError("Unexpected staging receipt")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "stage"])
    parser.add_argument("name")
    parser.add_argument("--config", type=Path, help="Optional hlab inventory file")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--sha256")
    try:
        print(json.dumps(execute(**vars(parser.parse_args())), indent=2))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
