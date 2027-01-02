"""Build and rehearse a private Klippy-only archive inside remote.Dockerfile."""

import hashlib
import json
import zipfile
from pathlib import Path

from . import remote_agent as agent
from .plus4_firmware import VERSION, verify


def files(stack, arm):
    for board in ("mainboard", "toolhead", "box"):
        name = f"plus4-{board}-klipper.dict"
        yield "replay/" + name, stack / "firmware" / name
    yield "host/klipper/klippy/extras/plus4_trial.py", stack / "recipe/unofficial/trial.py"
    yield "recipe/BEACON-LICENSE", stack / "host/beacon/LICENSE"
    for folder in ("recipe", "host/klipper"):
        for path in sorted((stack / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                yield path.relative_to(stack).as_posix(), path
    # Preserve relative library aliases as regular files. Never follow a
    # package link into the builder host, or ship a link in the archive.
    for path in sorted((arm / "usr").rglob("*")):
        name = path.relative_to(arm).as_posix()
        if not (
            name.startswith("usr/lib/")
            or name == "usr/bin/python3.12"
            or name.startswith("usr/share/doc/")
            and path.name == "copyright"
        ):
            continue
        source = path.resolve()
        if source.is_relative_to(arm) and source.is_file():
            yield "runtime/" + name, source


def build(stack, arm, out, home):
    out.mkdir()
    zip_path = out / f"plus4-host-{VERSION}-arm64.zip"
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED) as archive:

        def put(name, body):
            entry = zipfile.ZipInfo(name)
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, body)

        put("release.json", json.dumps(agent.metadata(VERSION)))
        for name, path in files(stack, arm):
            put(name, path.read_bytes())
    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    with zip_path.open("rb") as stream:
        for expected in ("staged", "unchanged"):
            stream.seek(0)
            if agent.stage(home, VERSION, sha, stream, lambda: None) != expected:
                raise RuntimeError("Local staging rehearsal failed")
    (out / "SHA256SUMS").write_text(f"{sha}  {zip_path.name}\n")
    return home / ".plus4-unofficial" / VERSION


if __name__ == "__main__":
    verify(Path("/package"))
    build(Path.cwd(), Path("/arm"), Path("/out"), Path("/tmp"))
