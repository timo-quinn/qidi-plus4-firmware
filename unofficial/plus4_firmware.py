"""Build the independent Plus4 commissioning package on Linux."""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import shutil
import struct
import subprocess
import tarfile
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIGS = ROOT / "configs"
VERSION = "0.1.0-alpha.18"
DEB_VERSION = VERSION.replace("-alpha.", "~alpha")
PACKAGE = "plus4-unofficial"
DEB = f"{PACKAGE}-{VERSION}-arm64.deb"
OUTPUT = ROOT.parent / "artifacts" / "unofficial" / VERSION
PREFIX = "usr/share/plus4-unofficial"
HELPER = "host/klipper/klippy/chelper/c_helper.so"
SOURCES = {
    "klipper": ("Klipper3d/klipper", "214fdb2877ff4640e9316a663c1b8b2e232c86fd"),
    "moonraker": ("Arksine/moonraker", "1cfb0c41e468645951a371621f06d32777b6107c"),
    "katapult": ("Arksine/katapult", "ec59b9bb9ad6c2ec8d4dc6831fbc77f0b308e29e"),
    "beacon": ("beacon3d/beacon_klipper", "7c71e984abfa889721b36409989ed34067d40240"),
}
BEACON_INPUTS = {
    "beacon.py": "host/klipper/klippy/extras/beacon.py",
    "LICENSE": "host/beacon/LICENSE",
}
HOST_MODULES = {"klipper": "klippy", "moonraker": "moonraker"}
BOX_EXTRAS = (
    "plus4_box_air",
    "plus4_box",
    "plus4_box_drive",
    "plus4_box_rfid",
    "plus4_fm17550",
    "plus4_box_guard",
    "plus4_box_motion",
    "plus4_box_indicators",
    "plus4_tools",
)
# An explicit input list keeps local profiles, captures and hardware IDs out of releases.
MODULES = {
    "printer": (
        "__init__.py",
        "__main__.py",
        "profile.py",
        "capture.py",
        "service.py",
        "job.py",
        "plus4_job.py",
        "status.py",
        "README.md",
        "sensors.cfg",
        "diagnostics.cfg",
        "hardware.cfg",
        "controls.cfg",
        "operations.cfg",
        "fan-pb4.cfg",
        "fan-stock.cfg",
        "accelerometer.cfg",
        "chamber.cfg",
    ),
    "box": (
        "__init__.py",
        "__main__.py",
        "config.py",
        "inventory.py",
        "dryer.py",
        "transport.py",
        "README.md",
        *(f"{name}.py" for name in BOX_EXTRAS),
    ),
    "screen": (
        "__init__.py",
        "__main__.py",
        "bench.py",
        "actions.py",
        "plus4_panel.py",
        "protocol.py",
        "session.py",
        "status.py",
        "README.md",
    ),
}
FLASH = 0x08000000
# The pinned Katapult src/generic/usb_cdc.c device descriptor and default VID/PID.
KATAPULT_USB = bytes.fromhex("12 01 00 02 02 00 00 10 50 1d 77 61 00 01 01 02 03 01")
CHIPS = {"F401": "stm32f401xc", "F103": "stm32f103xe"}
# Application address, end of flash used by the build, top of SRAM, MCU, transport.
BOARDS = {
    "mainboard": (0x08008000, 0x08040000, 0x20010000, "F401", "USART1"),
    "toolhead": (0x08002000, 0x08010000, 0x20005000, "F103", "USART1_ALT_PB7_PB6"),
    "box": (0x08008000, 0x08040000, 0x20010000, "F401", "USB_PA11_PA12"),
}
IMAGES = {
    f"firmware/plus4-{board}-{project}.bin": (board, project)
    for board in BOARDS
    for project in ("klipper", "katapult")
}
DICTIONARIES = {f"firmware/plus4-{board}-klipper.dict": board for board in BOARDS}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch(name: str, directory: Path) -> None:
    """Start from an empty directory each time, even for local builds."""
    repo, pin = SOURCES[name]
    subprocess.run(["git", "init", "-q", directory], check=True)
    git = ["git", "-C", directory]
    target = [f"https://github.com/{repo}.git"]
    if name == "beacon":
        # Only the host extension and its license. The probe updater and firmware stay upstream.
        subprocess.run([*git, "remote", "add", "origin", target[0]], check=True)
        subprocess.run(
            [*git, "sparse-checkout", "set", "--no-cone", "/beacon.py", "/LICENSE"], check=True
        )
        target = ["--filter=blob:none", "origin"]
    subprocess.run(
        [*git, "fetch", "-q", "--no-tags", "--depth=1", *target, pin],
        check=True,
    )
    subprocess.run([*git, "checkout", "-q", "--detach", "FETCH_HEAD"], check=True)
    if subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip() != pin:
        raise ValueError(f"Unexpected {name} revision")


def check_config(board: str, project: str, config: str) -> None:
    """Catch options silently dropped or defaulted by upstream Kconfig."""
    app, _, _, mcu, route = BOARDS[board]
    values = dict(line.split("=", 1) for line in config.splitlines() if line.startswith("CONFIG_"))
    expected = {
        f"CONFIG_MACH_STM32{mcu}": "y",
        "CONFIG_STM32_CLOCK_REF_8M": "y",
    }
    if route == "USB_PA11_PA12":
        expected["CONFIG_STM32_USB_PA11_PA12"] = "y"
        expected["CONFIG_USBSERIAL"] = "y"
        if project == "klipper":
            expected["CONFIG_INITIAL_PINS"] = '"!PA1,!PA2,!PB4,!PB5,!PA14,!PA15,!PC4,!PC5"'
    else:
        expected[f"CONFIG_STM32_SERIAL_{route}"] = "y"
        expected["CONFIG_SERIAL_BAUD"] = "500000"
    for option, value in expected.items():
        if values.get(option) != value:
            raise ValueError(f"{board} {project} requires {option}={value}")
    start = FLASH if project == "katapult" else app
    address = "CONFIG_FLASH_START" if project == "katapult" else "CONFIG_FLASH_APPLICATION_ADDRESS"
    if int(values.get(address, "0"), 0) != start:
        raise ValueError(f"Incorrect {board} {project} flash start")
    if project == "katapult" and int(values.get("CONFIG_LAUNCH_APP_ADDRESS", "0"), 0) != app:
        raise ValueError(f"Incorrect {board} Katapult application address")


def check_image(board: str, project: str, data: bytes) -> None:
    app, end, top, mcu, route = BOARDS[board]
    base, limit = (FLASH, app) if project == "katapult" else (app, end)
    if not 32 <= len(data) <= limit - base:
        raise ValueError(f"Invalid {board} {project} image size")
    stack, reset = struct.unpack_from("<II", data)
    if not 0x20000000 < stack <= top or stack % 4:
        raise ValueError(f"Invalid {board} {project} stack pointer")
    if not reset & 1 or not base <= (reset & ~1) < base + len(data):
        raise ValueError(f"Invalid {board} {project} reset vector")
    if project == "katapult":
        if b"CanBoot!" not in data or CHIPS[mcu].encode("ascii") + b"\0" not in data:
            raise ValueError(f"Unexpected {board} Katapult target")
        if (KATAPULT_USB in data) != (route == "USB_PA11_PA12"):
            raise ValueError(f"Unexpected {board} Katapult transport")


def check_helper(data: bytes) -> None:
    # ELF64, little-endian, shared object, EM_AARCH64.
    if (
        len(data) < 64
        or data[:6] != b"\x7fELF\x02\x01"
        or struct.unpack_from("<HH", data, 16) != (3, 183)
    ):
        raise ValueError("Expected an ARM64 Klipper shared library")


def check_dictionary(board: str, data: bytes, image: bytes) -> None:
    """Match Klippy's simulation dictionary with the protocol actually built into the MCU."""
    if len(data) > 65536:
        raise ValueError(f"Oversized {board} dictionary")
    cfg = json.loads(data)["config"]
    pins = "PB7,PB6" if board == "toolhead" else "PA10,PA9"
    if cfg["MCU"] != CHIPS[BOARDS[board][3]]:
        raise ValueError(f"Unexpected MCU in {board} dictionary")
    if board == "box":
        if cfg.get("RESERVE_PINS_USB") != "PA11,PA12" or "SERIAL_BAUD" in cfg:
            raise ValueError("Box dictionary does not describe USB")
    elif cfg.get("RESERVE_PINS_serial") != pins or int(cfg.get("SERIAL_BAUD", 0)) != 500000:
        raise ValueError(f"Unexpected UART in {board} dictionary")

    # Klipper's scripts/buildcommands.py embeds command_identify_data with zlib level 9.
    # Compare decompressed bytes since zlib encoders can differ across build machines.
    if image.count(b"\x78\xda") > 64:
        raise ValueError(f"Too many candidate streams in {board} dictionary check")
    matches = 0
    offset = image.find(b"\x78\xda")
    while offset >= 0:
        stream = zlib.decompressobj()
        try:
            decoded = stream.decompress(memoryview(image)[offset:], len(data) + 1)
        except zlib.error:
            pass  # An instruction can have the same bytes as the zlib header.
        else:
            if stream.eof and decoded == data:
                matches += 1
        offset = image.find(b"\x78\xda", offset + 2)
    if matches != 1:
        raise ValueError(f"Expected one matching Klipper dictionary in {board} firmware")


def stage_sources(work: Path, payload: Path) -> None:
    sources = payload / "sources"
    sources.mkdir(parents=True)
    for name, (_, pin) in SOURCES.items():
        repo = work / name
        fetch(name, repo)
        # Keep the full corresponding upstream source, build scripts and licenses.
        subprocess.run(
            [
                "git",
                "-C",
                repo,
                "archive",
                "--format=tar.gz",
                f"--prefix={name}/",
                "-o",
                sources / f"{name}.tar.gz",
                pin,
                *(["--", *BEACON_INPUTS] if name == "beacon" else []),
            ],
            check=True,
        )
        if name == "beacon":
            for file, path in BEACON_INPUTS.items():
                target = payload / path
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() or target.is_symlink():
                    raise ValueError("Unexpected Beacon target collision")
                shutil.copyfile(repo / file, target)
        if name not in HOST_MODULES:
            continue
        module = HOST_MODULES[name]
        host = payload / "host" / name
        shutil.copytree(repo / module, host / module, symlinks=True)
        shutil.copyfile(
            repo / "COPYING" if name == "klipper" else repo / "LICENSE", host / "LICENSE"
        )
        reqs = f"{module}-requirements.txt"
        shutil.copyfile(repo / "scripts" / reqs, host / reqs)


def source_files(name: str, data: bytes) -> dict[str, str]:
    """Match every staged host file to its original in the bundled git archive."""
    expected = {}
    module = HOST_MODULES.get(name)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        if archive.pax_headers.get("comment") != SOURCES[name][1]:
            raise ValueError(f"Unexpected {name} source archive revision")
        for member in archive:
            if member.isdir():
                continue
            path = member.name.removeprefix(f"{name}/")
            if path == member.name or set(path.split("/")) & {"", ".", ".."}:
                raise ValueError(f"Unexpected source archive member {member.name}")
            if path.lower().endswith((".bin", ".so", ".deb", ".pyc", ".elf", ".img")):
                raise ValueError(f"Unexpected binary in source archive: {member.name}")
            if name == "beacon":
                if path not in BEACON_INPUTS or not member.isfile():
                    raise ValueError(f"Unexpected Beacon file: {member.name}")
                expected[BEACON_INPUTS[path]] = digest(archive.extractfile(member).read())
                continue
            if not module:
                continue
            if path == ("COPYING" if name == "klipper" else "LICENSE"):
                path = "LICENSE"
            elif path == f"scripts/{module}-requirements.txt":
                path = path.removeprefix("scripts/")
            elif not path.startswith(f"{module}/"):
                continue
            if not member.isfile():
                raise ValueError(f"Expected a regular host file: {member.name}")
            expected[f"host/{name}/{path}"] = digest(archive.extractfile(member).read())
    if name == "beacon" and set(expected) != set(BEACON_INPUTS.values()):
        raise ValueError("Incomplete Beacon source archive")
    return expected


def build_helper(payload: Path) -> None:
    """Use the C source list from the pinned Klipper host, without importing Klippy."""
    target = payload / HELPER
    directory = target.parent
    module = ast.parse((directory / "__init__.py").read_bytes())
    (files,) = [
        ast.literal_eval(stmt.value)
        for stmt in module.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "SOURCE_FILES" for t in stmt.targets)
    ]
    if (
        target.exists()
        or not files
        or not all(
            Path(f).name == f and f.endswith(".c") and (directory / f).is_file() for f in files
        )
    ):
        raise ValueError("Unexpected Klipper C helper inputs")
    subprocess.run(
        [
            "aarch64-linux-gnu-gcc",
            "-O2",
            "-shared",
            "-fPIC",
            "-o",
            target.name,
            *files,
            "-lm",
            "-lpthread",
        ],
        cwd=directory,
        check=True,
    )
    check_helper(target.read_bytes())


def build_controllers(work: Path, payload: Path) -> None:
    (payload / "firmware").mkdir()
    for path, (board, project) in IMAGES.items():
        repo = work / project
        fragment = CONFIGS / project / f"plus4-{board}.config"
        shutil.copyfile(fragment, repo / ".config")
        for target in ("olddefconfig", "clean", "-j2"):
            subprocess.run(["make", target], cwd=repo, check=True)
            if target == "olddefconfig":
                check_config(board, project, (repo / ".config").read_text())
        image = (repo / "out" / f"{project}.bin").read_bytes()
        check_image(board, project, image)
        (payload / path).write_bytes(image)
        if project == "klipper":
            dictionary = (repo / "out/klipper.dict").read_bytes()
            check_dictionary(board, dictionary, image)
            (payload / path).with_suffix(".dict").write_bytes(dictionary)


def control() -> bytes:
    return (
        f"Package: {PACKAGE}\nVersion: {DEB_VERSION}\nArchitecture: arm64\n"
        "Section: utils\nPriority: optional\n"
        "Maintainer: Plus4 Unofficial <noreply@example.invalid>\n"
        "Description: Experimental Plus4 X-7 V1.0 commissioning files\n"
        " For offline inspection. No installation scripts or automatic flashing.\n"
    ).encode()


def inspect_package(package: Path) -> dict:
    """Inspect data without installing the package, following links or running scripts."""
    control_tar = subprocess.check_output(["dpkg-deb", "--ctrl-tarfile", package])
    with tarfile.open(fileobj=io.BytesIO(control_tar)) as archive:
        files = [m for m in archive if not m.isdir()]
        if (
            len(files) != 1
            or files[0].name != "./control"
            or not files[0].isfile()
            or archive.extractfile(files[0]).read() != control()
        ):
            raise ValueError("Unexpected Debian control metadata or maintainer scripts")
    data_tar = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", package])
    files = {}
    firmware = {}
    archives = {f"sources/{name}.tar.gz": name for name in SOURCES}
    expected = {k: digest(v.read_bytes()) for k, v in package_inputs().items()}
    with tarfile.open(fileobj=io.BytesIO(data_tar)) as archive:
        for member in archive:
            if member.isdir():
                continue
            path = member.name.removeprefix(f"./{PREFIX}/")
            if (
                path == member.name
                or not member.isfile()
                or path in files
                or set(path.split("/")) & {"", ".", ".."}
                or member.uid
                or member.gid
            ):
                raise ValueError(f"Unexpected package member {member.name}")
            body = archive.extractfile(member).read()
            if path in IMAGES:
                check_image(*IMAGES[path], body)
                firmware[path] = body
            elif path in DICTIONARIES:
                firmware[path] = body
            elif path == HELPER:
                check_helper(body)
            elif path in archives:
                expected.update(source_files(archives[path], body))
            files[path] = digest(body)
    required = {
        *IMAGES,
        *DICTIONARIES,
        HELPER,
        "host/klipper/klippy/klippy.py",
        "host/moonraker/moonraker/server.py",
        "host/klipper/LICENSE",
        "host/moonraker/LICENSE",
        *archives,
        *expected,
    }
    if not required <= files.keys():
        raise ValueError(f"Missing package files: {sorted(required - files.keys())}")
    if files.keys() - required:
        raise ValueError(f"Unexpected package files: {sorted(files.keys() - required)}")
    for path, board in DICTIONARIES.items():
        image = firmware[f"firmware/plus4-{board}-klipper.bin"]
        check_dictionary(board, firmware[path], image)
    for name, sha in expected.items():
        if files[name] != sha:
            raise ValueError(f"Build input mismatch: {name}")
    return files


def local_inputs() -> dict[str, Path]:
    # Read the explicit allowlist from this recipe, including when run by path.
    module = ast.parse((ROOT / "handover/install.py").read_bytes())
    (runtime,) = (
        ast.literal_eval(stmt.value)
        for stmt in module.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "RUNTIME" for t in stmt.targets)
    )

    # Preserve the source layout so the same CLI works from the extracted recipe.
    inputs = [
        ROOT.parent / "LICENSE",
        ROOT.parent / "NOTICE",
        ROOT / "plus4_firmware.py",
        ROOT / "simulate.py",
        ROOT / "sim_snapshot.py",
        ROOT / "stack.py",
        ROOT / "remote.py",
        ROOT / "trial.py",
        ROOT / "remote_agent.py",
        ROOT / "remote_bundle.py",
        ROOT / "REMOTE.md",
        ROOT / "INSTALL.md",
        *(
            ROOT / "handover" / name
            for name in (*runtime, "provision.py", "README.md", "SLICER.md", "REPORTING.md")
        ),
        ROOT / "moonraker.py",
        ROOT / "__main__.py",
        *(ROOT / component / name for component, files in MODULES.items() for name in files),
        ROOT / "README.md",
        CONFIGS / "README.md",
        CONFIGS / "smoke-test-printer.cfg",
        *(CONFIGS / project / f"plus4-{board}.config" for board, project in IMAGES.values()),
    ]
    for path in inputs:
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"Missing or linked build input: {path.name}")
    return {f"recipe/{path.relative_to(ROOT.parent).as_posix()}": path for path in inputs}


def package_inputs() -> dict[str, Path]:
    inputs = local_inputs()
    extras = "host/klipper/klippy/extras"
    for name in BOX_EXTRAS:
        inputs[f"{extras}/{name}.py"] = ROOT / "box" / f"{name}.py"
    inputs[f"{extras}/plus4_job.py"] = ROOT / "printer/plus4_job.py"
    inputs[f"{extras}/plus4_panel.py"] = ROOT / "screen/plus4_panel.py"
    # Klippy loads extras as top-level modules. Use the CLI's exact parser.
    inputs[f"{extras}/plus4_job_check.py"] = ROOT / "printer/job.py"
    return inputs


def manifest(package: Path) -> bytes:
    result = {
        "name": PACKAGE,
        "version": VERSION,
        "architecture": "arm64",
        "board": "X-7 V1.0",
        "scope": "Experimental printer, panel and Box integration. Do not install or flash.",
        "sources": {
            name: {"repository": repo, "commit": pin} for name, (repo, pin) in SOURCES.items()
        },
        "package": DEB,
        "package_sha256": digest(package.read_bytes()),
        "files": inspect_package(package),
    }
    return (json.dumps(result, indent=2, sort_keys=True) + "\n").encode()


def sums(out: Path) -> bytes:
    return "".join(
        f"{digest((out / name).read_bytes())}  {name}\n" for name in (DEB, "manifest.json")
    ).encode()


def verify(out: Path) -> None:
    if (out / "SHA256SUMS").read_bytes() != sums(out):
        raise ValueError("Release checksum mismatch")
    if (out / "manifest.json").read_bytes() != manifest(out / DEB):
        raise ValueError("Release manifest mismatch")
    print(f"Verified {out / DEB}")


def build(out: Path) -> None:
    if out.exists() or out.is_symlink():
        raise FileExistsError(f"Refusing to overwrite {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        work = Path(tmp).resolve()
        tree, release = work / "package", work / "release"
        payload = tree / PREFIX
        release.mkdir()
        stage_sources(work, payload)
        build_helper(payload)
        build_controllers(work, payload)
        for name, source in package_inputs().items():
            target = payload / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                raise ValueError(f"Build input collides with upstream: {name}")
            shutil.copyfile(source, target)
        (tree / "DEBIAN").mkdir()
        (tree / "DEBIAN/control").write_bytes(control())
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "-z3", "--build", tree, release / DEB],
            check=True,
        )
        (release / "manifest.json").write_bytes(manifest(release / DEB))
        (release / "SHA256SUMS").write_bytes(sums(release))
        verify(release)
        release.rename(out)
    print(f"Built {out / DEB}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "verify"))
    parser.add_argument("--out", type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        (build if args.action == "build" else verify)(args.out)
    except (OSError, ValueError, subprocess.CalledProcessError, tarfile.TarError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
