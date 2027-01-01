"""Bounded Klippy service entry point and readiness extra for file transports only."""

import os
import socket
import sys
from pathlib import Path


def load_config(config):
    printer = config.get_printer()
    args = printer.get_start_args()
    if not all(
        args.get(key)
        for key in (
            "debuginput",
            "debugoutput",
            "dictionary",
            "dictionary_U_1",
            "dictionary_mcu_box1",
        )
    ):
        raise config.error("Trial requires all three file transports")

    def ready():
        address = os.environ["NOTIFY_SOCKET"]
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(2)
            sock.sendto(b"READY=1", address)

    printer.register_event_handler("klippy:ready", ready)
    printer.register_event_handler("klippy:shutdown", lambda: printer.request_exit("error_exit"))
    return ready


def main():
    if os.stat("/dev").st_dev == int(sys.argv[1]) or any(
        Path("/dev", name).exists() for name in ("ttyS0", "ttyS1", "ttyS2", "serial/by-id")
    ):
        raise SystemExit("Device isolation unavailable")
    root = Path(__file__).resolve().parents[2]
    work = Path(os.environ["RUNTIME_DIRECTORY"])
    os.chdir(work)
    os.environ["HOME"] = str(work)
    import klippy

    from unofficial.stack import prepare, verify

    cfg = work / "diagnostics"
    prepare(
        cfg,
        devices=["/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00"],
        retained_box=True,
        probe="beacon",
    )
    verify(cfg)
    with (cfg / "printer.cfg").open("a") as f:
        f.write("\n[plus4_trial]\n")
    # Keep an anonymous pipe open with no G-code producer. Klippy only
    # encodes packets to the unit's private runtime directory.
    read_fd, write_fd = os.pipe()
    try:
        sys.argv = ["klippy", "-i", f"/proc/self/fd/{read_fd}", "-o", str(work / "packets")]
        for prefix, board in (("", "toolhead"), ("U_1=", "mainboard"), ("mcu_box1=", "box")):
            sys.argv.extend(["-d", prefix + str(root / "replay" / f"plus4-{board}-klipper.dict")])
        sys.argv.append(str(cfg / "printer.cfg"))
        klippy.main()
    finally:
        os.close(read_fd)
        os.close(write_fd)


if __name__ == "__main__":
    main()
