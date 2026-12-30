"""Exercise the independent build without a vendor archive or a printer."""

import io
import json
import runpy
import struct
import tarfile

import pytest

from unofficial import plus4_firmware as fw


def vector(board: str, project: str) -> bytes:
    app, _, top, _, _ = fw.BOARDS[board]
    base = fw.FLASH if project == "katapult" else app
    return struct.pack("<II", top, base + 17) + bytes(32)


@pytest.mark.parametrize("board,project", fw.IMAGES.values())
def test_image_vectors_and_flash_boundaries(board, project):
    data = vector(board, project)
    fw.check_image(board, project, data)
    app, limit, _, _, _ = fw.BOARDS[board]
    size = app - fw.FLASH if project == "katapult" else limit - app
    for bad in (
        data[:24],
        data.ljust(size + 1, b"\0"),
        bytes(4) + data[4:],
        data[:4] + bytes([data[4] - 1]) + data[5:],
        vector(board, "katapult" if project == "klipper" else "klipper"),
    ):
        with pytest.raises(ValueError):
            fw.check_image(board, project, bad)


@pytest.mark.parametrize("board,project", fw.IMAGES.values())
def test_resolved_configuration_must_match_the_two_bootloaders(board, project):
    fragment = fw.CONFIGS / project / f"plus4-{board}.config"
    app = {"toolhead": 0x08002000, "mainboard": 0x08008000}[board]
    config = fragment.read_text()
    if project == "katapult":
        assert f"CONFIG_STM32_APP_START_{app - fw.FLASH:X}=y" in config
        config += f"\nCONFIG_FLASH_START=0x8000000\nCONFIG_LAUNCH_APP_ADDRESS={app:#x}\n"
    else:
        assert f"CONFIG_STM32_FLASH_START_{app - fw.FLASH:X}=y" in config
        config += f"\nCONFIG_FLASH_APPLICATION_ADDRESS={app:#x}\n"
    fw.check_config(board, project, config)
    for invalid in (config.replace("500000", "115200"), config.replace(hex(app), "0")):
        with pytest.raises(ValueError):
            fw.check_config(board, project, invalid)


def test_checkout_requires_exact_source_revision(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(fw.subprocess, "run", lambda args, check: commands.append(args))
    monkeypatch.setattr(fw.subprocess, "check_output", lambda *a, **kw: "0" * 40)
    with pytest.raises(ValueError, match="revision"):
        fw.fetch("klipper", tmp_path)
    fetch = next(args for args in commands if "fetch" in args)
    assert fetch[-2:] == ["https://github.com/Klipper3d/klipper.git", fw.SOURCES["klipper"][1]]


def test_no_stock_inputs():
    assert {repo for repo, _ in fw.SOURCES.values()} == {
        "Klipper3d/klipper",
        "Arksine/katapult",
        "Arksine/moonraker",
    }
    for _, sha in fw.SOURCES.values():
        assert len(sha) == 40 and int(sha, 16)
    for dest, path in fw.local_inputs().items():
        assert path.is_file() and not path.is_symlink()
        assert path.suffix in {"", ".md", ".cfg", ".py", ".config"}
        relative = path.resolve().relative_to(fw.ROOT.parent).as_posix()
        assert relative.startswith("unofficial/") or relative in {"LICENSE", "NOTICE"}
        assert dest == "recipe/" + relative
    smoke = fw.local_inputs()["recipe/unofficial/configs/smoke-test-printer.cfg"].read_text()
    assert "kinematics: none" in smoke
    assert [line for line in smoke.splitlines() if line.startswith("[")] == [
        "[mcu]",
        "[mcu toolhead]",
        "[printer]",
    ]


def test_extracted_recipe_resolves_all_its_inputs(tmp_path):
    inputs = fw.local_inputs()
    for relative, source in inputs.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    recipe = runpy.run_path(str(tmp_path / "recipe/unofficial/plus4_firmware.py"))
    assert recipe["local_inputs"]() == {name: tmp_path / name for name in inputs}


def synthetic_tar(files, pin=None):
    data = io.BytesIO()
    with tarfile.open(
        fileobj=data, mode="w:gz" if pin else "w", pax_headers={"comment": pin} if pin else None
    ) as stream:
        for name, contents in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(contents)
            stream.addfile(entry, io.BytesIO(contents))
    return data.getvalue()


@pytest.fixture
def package(monkeypatch, tmp_path):
    base = f"./{fw.PREFIX}/"
    files = {base + k: vector(*args) for k, args in fw.IMAGES.items()}
    files.update({base + k: path.read_bytes() for k, path in fw.local_inputs().items()})
    for name, (_, pin) in fw.SOURCES.items():
        upstream = {f"{name}/Makefile": b"build"}
        if name in fw.HOST_MODULES:
            module = fw.HOST_MODULES[name]
            entry = "klippy.py" if name == "klipper" else "server.py"
            license_file = "COPYING" if name == "klipper" else "LICENSE"
            upstream[f"{name}/{module}/{entry}"] = b"source"
            upstream[f"{name}/{license_file}"] = b"license"
            upstream[f"{name}/scripts/{module}-requirements.txt"] = b"deps"
            files[base + f"host/{name}/{module}/{entry}"] = b"source"
            files[base + f"host/{name}/LICENSE"] = b"license"
            files[base + f"host/{name}/{module}-requirements.txt"] = b"deps"
        files[base + f"sources/{name}.tar.gz"] = synthetic_tar(upstream, pin)
    elf = bytearray(64)
    elf[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<HH", elf, 16, 3, 183)
    files[base + fw.HELPER] = bytes(elf)
    control = {"./control": fw.control()}

    def read(args):
        assert args[0] == "dpkg-deb"
        return synthetic_tar({"--ctrl-tarfile": control, "--fsys-tarfile": files}[args[1]])

    monkeypatch.setattr(fw.subprocess, "check_output", read)
    deb = tmp_path / fw.DEB
    deb.write_bytes(b"fixture")
    return deb, control, files


def test_reject_scripts_mismatched_cpu_and_extraneous_binaries(package):
    deb, control, files = package
    fw.inspect_package(deb)
    control["./postinst"] = b"unexpected"
    with pytest.raises(ValueError, match="control"):
        fw.inspect_package(deb)
    del control["./postinst"]
    for filename in ("extra.so", "stock.zip", "host/klipper/klippy/extra.py"):
        files[f"./{fw.PREFIX}/{filename}"] = b"unexpected"
        with pytest.raises(ValueError, match="Unexpected package files"):
            fw.inspect_package(deb)
        del files[f"./{fw.PREFIX}/{filename}"]
    files[f"./{fw.PREFIX}/{fw.HELPER}"] = bytes(64)
    with pytest.raises(ValueError, match="ARM64"):
        fw.inspect_package(deb)


def test_host_files_and_source_archives_must_match(package):
    deb, _, files = package
    files[f"./{fw.PREFIX}/host/moonraker/moonraker/server.py"] = b"modified"
    with pytest.raises(ValueError, match="input mismatch"):
        fw.inspect_package(deb)
    archive = f"./{fw.PREFIX}/sources/katapult.tar.gz"
    files[archive] = synthetic_tar({"katapult/Makefile": b"make"}, "0" * 40)
    with pytest.raises(ValueError, match="archive revision"):
        fw.inspect_package(deb)
    files[archive] = synthetic_tar({"katapult/stock.bin": b"stock"}, fw.SOURCES["katapult"][1])
    with pytest.raises(ValueError, match="binary in source archive"):
        fw.inspect_package(deb)


def test_release_verification_and_no_overwrite(package):
    deb, _, _ = package
    out = deb.parent
    report = out / "manifest.json"
    report.write_bytes(fw.manifest(deb))
    checksums = out / "SHA256SUMS"
    checksums.write_bytes(fw.sums(out))
    fw.verify(out)
    assert len([n for n in json.loads(report.read_bytes())["files"] if n.endswith(".bin")]) == 4
    with pytest.raises(FileExistsError):
        fw.build(out)
    report.write_bytes(b"{}")
    with pytest.raises(ValueError, match="checksum"):
        fw.verify(out)
    checksums.write_bytes(fw.sums(out))
    with pytest.raises(ValueError, match="manifest"):
        fw.verify(out)
