"""Read-only Linux peripheral inventory for the local Devices dialog."""

import errno
import os
import re
import stat
import struct
from functools import lru_cache
from pathlib import Path

SYS = Path("/sys")
DEV = Path("/dev")
GROUPS = ("serial", "usb", "video")
USB_IDS = (
    Path("/usr/share/misc/usb.ids"),
    Path("/var/lib/usbutils/usb.ids"),
    Path("/usr/share/hwdata/usb.ids"),
)


def text(path):
    with path.open("rb") as stream:
        data = stream.read(256)
    return data.split(b"\0", 1)[0].decode("utf-8", errors="replace").strip()


def optional(path):
    try:
        return text(path) or None
    except OSError:
        return None


def location(device):
    bus, number = int(text(device / "busnum")), int(text(device / "devnum"))
    if not (0 < bus <= 255 and 0 < number <= 127):
        raise ValueError("Invalid USB address")
    return bus, number


def parent_usb(path):
    for folder in (path, *path.parents):
        if folder == SYS:
            break
        if (folder / "busnum").is_file() and (folder / "devnum").is_file():
            bus, num = location(folder)
            return f"{bus}:{num}"
    return None


@lru_cache(maxsize=1)
def descriptions(paths):
    """Index the local usb.ids vendor/product and class/subclass/protocol sections."""
    for path in paths:
        try:
            with path.open(encoding="latin-1") as stream:
                labels = {}
                parents = []
                for line in stream:
                    if not line.strip() or line.startswith("#"):
                        continue
                    depth = len(line) - len(line.lstrip("\t"))
                    parts = line.strip().split(None, 1)
                    if not depth:
                        parents = []
                        if line.startswith("C "):
                            parts = line[2:].strip().split(None, 1)
                        elif len(parts[0]) != 4:
                            continue
                    if (
                        depth > len(parents)
                        or len(parts) != 2
                        or not re.fullmatch("[0-9a-fA-F]{2,4}", parts[0])
                    ):
                        continue
                    parents = parents[:depth] + [parts[0].lower()]
                    labels[tuple(parents)] = parts[1]
                return labels
        except OSError:
            continue
    return {}


def usb_device(node):
    bus, number = location(node)
    vendor, product = (text(node / field).lower() for field in ("idVendor", "idProduct"))
    if not all(re.fullmatch("[a-f0-9]{4}", value) for value in (vendor, product)):
        raise ValueError("Invalid USB identifiers")
    labels = descriptions(USB_IDS)
    manufacturer = labels.get((vendor,))
    model = labels.get((vendor, product))
    codes = tuple(
        text(node / key).lower() for key in ("bDeviceClass", "bDeviceSubClass", "bDeviceProtocol")
    )
    return {
        "bus_num": bus,
        "device_num": number,
        "usb_location": f"{bus}:{number}",
        "vendor_id": vendor,
        "product_id": product,
        "manufacturer": optional(node / "manufacturer") or manufacturer,
        "product": optional(node / "product") or model,
        "serial": optional(node / "serial"),
        "description": " ".join(filter(None, (manufacturer, model))) or None,
        "class": labels.get(codes[:1]) if codes[0] != "00" else None,
        "subclass": labels.get(codes[:2]) if codes[0] != "00" else None,
        "protocol": labels.get(codes) if codes[0] != "00" else None,
    }


def aliases(group, folder):
    links = {}
    for entry in sorted((DEV / group / folder).glob("*")):
        try:
            target = entry.resolve(strict=True)
            if entry.is_symlink() and target.parent == DEV:
                links[target.name] = "/dev/" + entry.relative_to(DEV).as_posix()
        except (OSError, RuntimeError):
            continue
    return links


def serial_info(node, device, usb):
    driver = (device / "driver").resolve(strict=True)
    driver.relative_to(SYS)
    kind = "usb" if usb else "unknown"
    if (node / "uartclk").is_file() and (node / "port").is_file():
        if driver.name == "serial8250" and int(text(node / "port"), 16) != 0:
            return None
        kind = "hardware_uart"
    return {"device_type": kind, "driver_name": driver.name}


# Linux arm64 and x86-64 videodev2.h fixed-size structures. None of these
# queries select a format, request buffers or start streaming.
CAPABILITY = struct.Struct("=16s32s32sIII12x")
FORMAT = struct.Struct("=III32s4s16x")
SIZE = struct.Struct("=I4sIII24x")
CAPS = {
    0x1: "VIDEO_CAPTURE",
    0x2: "VIDEO_OUTPUT",
    0x4: "VIDEO_OVERLAY",
    0x1000: "VIDEO_CAPTURE_MPLANE",
    0x2000: "VIDEO_OUTPUT_MPLANE",
    0x00800000: "META_CAPTURE",
    0x01000000: "READWRITE",
    0x04000000: "STREAMING",
    0x20000000: "IO_MC",
}


def fields(raw):
    return raw.partition(b"\0")[0].decode("utf-8", errors="replace")


def enumerate_info(fd, ioctl, command, layout, selector):
    for index in range(64):
        try:
            request = struct.pack("=I", index) + selector + bytes(layout.size - 8)
            yield layout.unpack(ioctl(fd, command, request))
        except OSError as exc:
            if exc.errno == errno.EINVAL:
                return
            raise


def video_metadata(fd, ioctl):
    driver, card, bus, version, all_caps, node_caps = CAPABILITY.unpack(
        ioctl(fd, 0x80685600, bytes(CAPABILITY.size))
    )
    flags = node_caps if all_caps & 0x80000000 else all_caps
    if not flags & 1:
        return None
    modes = []
    for _, _, options, description, code in enumerate_info(
        fd, ioctl, 0xC0405602, FORMAT, struct.pack("=I", 1)
    ):
        modes.append(
            {
                "format": fields(code),
                "description": fields(description),
                "flags": [s for bit, s in ((1, "COMPRESSED"), (2, "EMULATED")) if options & bit],
                "resolutions": [
                    f"{w}x{h}"
                    for _, _, kind, w, h in enumerate_info(fd, ioctl, 0xC02C564A, SIZE, code)
                    if kind == 1
                ],
            }
        )
    return {
        "camera_name": fields(card),
        "driver_name": fields(driver),
        "hardware_bus": fields(bus),
        "version": ".".join(str((version >> shift) & 255) for shift in (16, 8, 0)),
        "capabilities": [name for bit, name in CAPS.items() if flags & bit],
        "modes": modes,
    }


def video_info(node):
    import fcntl

    number = text(node / "dev")
    path = DEV / node.name
    info = path.lstat()
    if not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev) != 81:
        return None
    if number != f"81:{os.minor(info.st_rdev)}":
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            return None
        return video_metadata(fd, fcntl.ioctl)
    finally:
        os.close(fd)


def devices(group):
    base = {"serial": "class/tty", "usb": "bus/usb/devices", "video": "class/video4linux"}[group]
    if group != "usb":
        tree = "serial" if group == "serial" else "v4l"
        by_id, by_path = aliases(tree, "by-id"), aliases(tree, "by-path")
    for node in sorted((SYS / base).glob("*")):
        try:
            node.resolve(strict=True).relative_to(SYS)
            if group == "usb":
                if (node / "bDeviceClass").is_file():
                    yield usb_device(node)
                continue
            if group == "video" and not re.fullmatch("video[0-9]+", node.name):
                continue
            device = (node / "device").resolve(strict=True)
            device.relative_to(SYS)
            usb = parent_usb(device)
            if group == "serial":
                info = serial_info(node, device, usb)
            else:
                info = video_info(node)
                if info:
                    info["alt_name"] = optional(node / "name")
            if info:
                yield dict(
                    info,
                    device_name=node.name,
                    device_path="/dev/" + node.name,
                    path_by_hardware=by_path.get(node.name),
                    path_by_id=by_id.get(node.name),
                    usb_location=usb,
                )
        except (OSError, RuntimeError, ValueError, struct.error):
            # Hot removal or an unreadable attribute must not hide other devices.
            continue


def camera_devices():
    try:
        import libcamera

        manager = libcamera.CameraManager.singleton()
        cameras = manager.cameras
    except (ImportError, AttributeError, OSError, RuntimeError):
        return
    for camera in cameras:
        try:
            model = next((v for key, v in camera.properties.items() if key.name == "Model"), None)
            configs = camera.generate_configuration([libcamera.StreamRole.Raw])
            modes = []
            for config in configs:
                formats = config.formats
                for code in formats.pixel_formats:
                    modes.append(
                        {"format": str(code), "resolutions": list(map(str, formats.sizes(code)))}
                    )
            yield {
                "model": str(model) if model is not None else None,
                "libcamera_id": str(camera.id),
                "modes": modes,
            }
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            continue


def inventory(group):
    items = list(devices(group))
    if group == "video":
        return {"v4l2_devices": items, "libcamera_devices": list(camera_devices())}
    return {group + "_devices": items}
