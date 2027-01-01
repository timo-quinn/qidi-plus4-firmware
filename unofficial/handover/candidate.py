"""Diagnostic Klippy launcher and readiness extra for retained controllers."""

import json
import os
import socket
import sys
from pathlib import Path

BASE = Path("/usr/local/lib/plus4-handover")
ROOT = BASE / "payload"
WORK = Path("/run/plus4-diagnostics")


def notify(value):
    address = os.environ["NOTIFY_SOCKET"]
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as stream:
        stream.settimeout(1)
        stream.sendto(value, address)


def load_config(config):
    from unofficial.remote_agent import BOARDS

    printer = config.get_printer()
    args = printer.get_start_args()
    if not args.get("debuginput") or args.get("debugoutput") or args.get("apiserver"):
        raise config.error("Expected private input and retained MCU transports")
    reactor = printer.get_reactor()

    ready_sent = False

    def heartbeat(eventtime):
        nonlocal ready_sent
        if printer.get_state_message()[1] != "ready":
            printer.request_exit("error_exit")
            return reactor.NEVER
        if not ready_sent:
            notify(b"READY=1")
            ready_sent = True
        notify(b"WATCHDOG=1")
        return eventtime + 3

    def ready():
        for name, (version, chip, clock, _) in BOARDS.items():
            info = printer.lookup_object(name).get_status(reactor.monotonic())
            cfg = info["mcu_constants"]
            if (
                info["mcu_version"] != version
                or cfg.get("MCU") != chip
                or str(cfg.get("CLOCK_FREQ")) != str(clock)
                or str(cfg.get("PWM_MAX")) != "255"
            ):
                raise config.error("Retained controller mismatch")
        reactor.register_timer(heartbeat, reactor.NOW)

    printer.register_event_handler("klippy:ready", ready)
    printer.register_event_handler("klippy:shutdown", lambda: printer.request_exit("error_exit"))
    return ready


def main():
    if os.geteuid() == 0 or not os.environ.get("NOTIFY_SOCKET"):
        raise SystemExit("Requires unprivileged systemd activation")
    import klippy

    from unofficial.remote_agent import BOX
    from unofficial.stack import prepare, verify

    os.chdir(WORK)
    device = json.loads(Path("/run/plus4-recovery/device").read_bytes())["box"]
    if not BOX.fullmatch(device):
        raise SystemExit("Unsupported Box")
    cfg = WORK / "config"
    prepare(cfg, devices=[device], probe="beacon", retained_box=True)
    verify(cfg)
    with (cfg / "printer.cfg").open("a") as f:
        f.write("\n[plus4_handover]\n")
    # -i keeps G-code on a private pipe. Omitting -o selects real MCU links.
    reader, writer = os.pipe()
    try:
        sys.argv = ["klippy", "-i", f"/proc/self/fd/{reader}", str(cfg / "printer.cfg")]
        klippy.main()
    finally:
        os.close(reader)
        os.close(writer)


if __name__ == "__main__":
    main()
