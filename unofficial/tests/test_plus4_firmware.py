"""Exercise the independent build without a vendor archive or a printer."""

import io
import json
import re
import runpy
import struct
import tarfile
import zlib
from unittest.mock import Mock

import pytest

from unofficial import plus4_firmware as fw
from unofficial.sim_snapshot import load_config
from unofficial.simulate import check_snapshot


def vector(board: str, project: str) -> bytes:
    app, _, top, _, _ = fw.BOARDS[board]
    base = fw.FLASH if project == "katapult" else app
    data = struct.pack("<II", top, base + 17) + bytes(32)
    if project == "katapult":
        data += b"CanBoot!" + (b"stm32f103xe\0" if board == "toolhead" else b"stm32f401xc\0")
        if board == "box":
            data += bytes.fromhex("1201000202000010501d7761000101020301")
    return data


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
def test_resolved_configuration_must_match_its_bootloader_and_transport(board, project):
    fragment = fw.CONFIGS / project / f"plus4-{board}.config"
    app = {"toolhead": 0x08002000, "mainboard": 0x08008000, "box": 0x08008000}[board]
    config = fragment.read_text()
    if board == "box":
        assert "CONFIG_SERIAL_BAUD" not in config
        assert "CONFIG_STM32_USB_PA11_PA12=y" in config
        config += "\nCONFIG_USBSERIAL=y\n"
    if project == "katapult":
        assert f"CONFIG_STM32_APP_START_{app - fw.FLASH:X}=y" in config
        config += f"\nCONFIG_FLASH_START=0x8000000\nCONFIG_LAUNCH_APP_ADDRESS={app:#x}\n"
    else:
        assert f"CONFIG_STM32_FLASH_START_{app - fw.FLASH:X}=y" in config
        config += f"\nCONFIG_FLASH_APPLICATION_ADDRESS={app:#x}\n"
    fw.check_config(board, project, config)
    transport = (
        config.replace("CONFIG_STM32_USB_PA11_PA12=y", "CONFIG_STM32_SERIAL_USART1=y")
        if board == "box"
        else config.replace("500000", "115200")
    )
    for invalid in (transport, config.replace(hex(app), "0")):
        with pytest.raises(ValueError):
            fw.check_config(board, project, invalid)


def test_box_is_a_distinct_usb_target():
    assert set(fw.BOARDS) == {"box", "mainboard", "toolhead"}
    for project in ("katapult", "klipper"):
        assert fw.IMAGES[f"firmware/plus4-box-{project}.bin"] == ("box", project)
    cfg = (fw.CONFIGS / "klipper/plus4-box.config").read_text()
    assert 'CONFIG_INITIAL_PINS="!PA1,!PA2,!PB4,!PB5,!PA14,!PA15,!PC4,!PC5"' in cfg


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
        "beacon3d/beacon_klipper",
    }
    for _, sha in fw.SOURCES.values():
        assert len(sha) == 40 and int(sha, 16)
    for dest, path in fw.local_inputs().items():
        assert path.is_file() and not path.is_symlink()
        if path.suffix in {".sh", ".service"}:
            assert path.parent == fw.ROOT / "handover"
            assert path.name in {
                "premount.sh",
                "root-uuid.sh",
                "initramfs-hook.sh",
                "plus4-resident.service",
                "plus4-handover.service",
                "plus4-boot.service",
            }
        else:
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


def test_simulator_helpers_are_kept_out_of_klippy_extras():
    inputs = fw.package_inputs()
    for module in (
        "stack.py",
        "sim_snapshot.py",
        "box/inventory.py",
        "printer/job.py",
        "printer/capture.py",
        "printer/plus4_job.py",
        "screen/session.py",
        "screen/actions.py",
    ):
        assert f"recipe/unofficial/{module}" in inputs
    assert {name.split("/")[-1] for name in inputs if name.startswith("host/")} == {
        "plus4_box.py",
        "plus4_box_air.py",
        "plus4_box_drive.py",
        "plus4_box_guard.py",
        "plus4_box_motion.py",
        "plus4_box_indicators.py",
        "plus4_box_rfid.py",
        "plus4_fm17550.py",
        "plus4_tools.py",
        "plus4_job.py",
        "plus4_job_check.py",
        "plus4_panel.py",
    }
    assert (
        inputs["host/klipper/klippy/extras/plus4_job_check.py"]
        == inputs["recipe/unofficial/printer/job.py"]
    )
    config = Mock(error=ValueError)
    host = config.get_printer.return_value
    for args in ({}, {"debuginput": "file"}, {"debugoutput": "file"}):
        host.get_start_args.return_value = args
        with pytest.raises(ValueError, match="file input and file output"):
            load_config(config)
        host.lookup_object.assert_not_called()


def test_file_output_refuses_unreachable_commands_and_unknown_command_responses(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "objects.json").write_text("[]")
    config = Mock()
    host = config.get_printer.return_value
    host.get_start_args.return_value = {"debuginput": "file", "debugoutput": "file"}
    host.get_reactor.return_value.monotonic.return_value = 1.0
    gcode = host.lookup_object.return_value
    gcode.args_r = re.compile("([A-Z_]+|[A-Z*])")
    gcode.get_status.return_value = {"commands": {"PLUS4_STOP": {}}}
    capture = load_config(config)
    with pytest.raises(ValueError, match="Unreachable registered command PLUS4_STOP"):
        capture(Mock(error=ValueError))

    # An informational reply is enough to invalidate the run even if
    # Klippy exits successfully. Use the real collector and result check.
    output = gcode.register_output_handler.call_args.args[0]
    output('// Unknown command:"PLUS4"')
    finish = host.register_event_handler.call_args.args[1]
    host.lookup_object.return_value = None
    assert finish()
    with pytest.raises(RuntimeError, match="Unknown command"):
        check_snapshot(tmp_path, None, "operations")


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
    files.update({base + k: path.read_bytes() for k, path in fw.package_inputs().items()})
    for path, board in fw.DICTIONARIES.items():
        config = {"MCU": "stm32f103xe" if board == "toolhead" else "stm32f401xc"}
        if board == "box":
            config["RESERVE_PINS_USB"] = "PA11,PA12"
        else:
            config["SERIAL_BAUD"] = 500000
            config["RESERVE_PINS_serial"] = "PB7,PB6" if board == "toolhead" else "PA10,PA9"
        files[base + path] = json.dumps({"config": config}).encode()
        # One spurious zlib prefix and a suffix exercise the search within a binary.
        files[base + path.replace(".dict", ".bin")] += (
            b"\x78\xda\xff" + zlib.compress(files[base + path], 9) + b"\0\0"
        )
    for name, (_, pin) in fw.SOURCES.items():
        upstream = {f"{name}/Makefile": b"build"}
        if name == "beacon":
            upstream = {f"beacon/{filename}": b"source" for filename in fw.BEACON_INPUTS}
            files.update({base + path: b"source" for path in fw.BEACON_INPUTS.values()})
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


@pytest.mark.parametrize("project", ["klipper", "katapult"])
def test_reject_cross_wired_f401_images_before_generating_manifest(package, project):
    deb, _, files = package
    main = f"./{fw.PREFIX}/firmware/plus4-mainboard-{project}.bin"
    box = f"./{fw.PREFIX}/firmware/plus4-box-{project}.bin"
    files[main], files[box] = files[box], files[main]
    with pytest.raises(ValueError, match="dictionary|Katapult"):
        fw.manifest(deb)


@pytest.mark.parametrize("mode", ["absent", "truncated", "duplicate", "excess", "different"])
def test_klipper_requires_one_matching_protocol_stream(package, mode):
    deb, _, files = package
    base = f"./{fw.PREFIX}/firmware/plus4-box-klipper"
    protocol = files[base + ".dict"]
    stream = zlib.compress(protocol, 9)
    payload = {
        "absent": b"",
        "truncated": stream[:-2],
        "duplicate": stream * 2,
        "excess": zlib.compress(protocol + bytes(65536), 9),
        "different": zlib.compress(protocol + b" ", 9),
    }[mode]
    files[base + ".bin"] = vector("box", "klipper") + payload
    with pytest.raises(ValueError, match="dictionary"):
        fw.inspect_package(deb)


def test_reject_wrong_katapult_chip_even_when_vectors_fit():
    data = vector("mainboard", "katapult").replace(b"stm32f401xc", b"stm32f103xe")
    with pytest.raises(ValueError, match="Katapult"):
        fw.check_image("mainboard", "katapult", data)


def test_reject_beacon_updater_or_mixed_controller_transport(package):
    deb, _, files = package
    base = f"./{fw.PREFIX}/"
    files[base + "firmware/plus4-box-klipper.dict"] = files[
        base + "firmware/plus4-mainboard-klipper.dict"
    ]
    with pytest.raises(ValueError, match="USB"):
        fw.inspect_package(deb)
    with pytest.raises(ValueError, match="Unexpected Beacon"):
        fw.source_files(
            "beacon", synthetic_tar({"beacon/update_firmware.py": b""}, fw.SOURCES["beacon"][1])
        )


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
    assert len([n for n in json.loads(report.read_bytes())["files"] if n.endswith(".bin")]) == 6
    with pytest.raises(FileExistsError):
        fw.build(out)
    report.write_bytes(b"{}")
    with pytest.raises(ValueError, match="checksum"):
        fw.verify(out)
    checksums.write_bytes(fw.sums(out))
    with pytest.raises(ValueError, match="manifest"):
        fw.verify(out)
