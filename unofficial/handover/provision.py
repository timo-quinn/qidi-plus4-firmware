"""Assemble a separate administrator-controlled handover tree offline."""

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from .. import remote_agent as agent
from . import control, printing

HERE = Path(__file__).resolve().parent
EXTRA = "host/klipper/klippy/extras/plus4_handover.py"


def prepare(bundle, sha, out, *, profile=None, machine=None, box=None, panel=None, slot=None):
    if out.exists() or out.is_symlink():
        raise FileExistsError("Use a new output directory")
    if not bundle.is_file() or bundle.stat().st_size > agent.MAX_BYTES:
        raise ValueError("Invalid ZIP")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        root = Path(temp) / "plus4-handover"
        root.mkdir()
        archive = root / "host.zip"
        shutil.copyfile(bundle, archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != sha:
            raise ValueError("Unexpected host digest")
        tree = root / "payload"
        with zipfile.ZipFile(archive) as z:
            names = agent.members(z, control.VERSION)
            if EXTRA in names or "recipe/unofficial/remote_agent.py" not in names:
                raise ValueError("Expected unmodified alpha.17 host ZIP")
            if z.read("recipe/unofficial/remote_agent.py") != Path(
                agent.__file__
            ).read_bytes().replace(b"\r\n", b"\n"):
                raise ValueError("Receiver and ZIP versions differ")
            for name in sorted(names):
                target = tree / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                if name.startswith("host/klipper/klippy/"):
                    stamp = 946684802 if name == agent.HELPER else 946684800
                    os.utime(target, (stamp, stamp))
        for name in (
            "candidate.py",
            "accessories.py",
            "control.py",
            "resident.py",
            "printing.py",
            "printctl.py",
            "premount.sh",
            "initramfs-hook.sh",
            control.UNIT,
            control.resident.BOOT,
            control.resident.UNIT,
        ):
            shutil.copyfile(HERE / name, root / name)
        shutil.copyfile(tree / "recipe/unofficial/remote_agent.py", root / "remote_agent.py")
        shutil.copyfile(root / "candidate.py", tree / EXTRA)
        if any(item is not None for item in (profile, machine, box, panel, slot)):
            if not all((profile, machine, box)):
                raise ValueError(
                    "Print provisioning requires a commissioned profile, machine ID and Box"
                )
            printing.provision(root, profile, sha, machine, box, panel=panel, slot=slot)
        for path in root.rglob("*"):
            executable = (
                path.is_relative_to(tree) and path.relative_to(tree).as_posix() in agent.EXECUTABLES
            )
            path.chmod(0o755 if path.is_dir() or executable else 0o644)
        archive.chmod(0o600)
        root.chmod(0o755)
        root.rename(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--commissioned-profile", type=Path)
    parser.add_argument("--machine-id")
    parser.add_argument("--box")
    parser.add_argument("--panel", choices=["2.1.3"])
    parser.add_argument("--box-slot", choices=["slot0", "slot1", "slot2", "slot3"])
    args = parser.parse_args()
    prepare(
        args.bundle,
        args.sha256,
        args.out,
        profile=args.commissioned_profile,
        machine=args.machine_id,
        box=args.box,
        panel=args.panel,
        slot=args.box_slot,
    )
    result = {"version": control.VERSION, "sha256": args.sha256, "installed": False}
    if args.commissioned_profile:
        result["profile_sha256"] = printing.digest((args.out / printing.MANIFEST).read_bytes())
    print(json.dumps(result))
