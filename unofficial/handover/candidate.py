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


def load_config_prefix(config):
    from feed import drive

    return drive(config)


def load_config(config):
    from unofficial.remote_agent import BOARDS

    printer = config.get_printer()
    args = printer.get_start_args()
    profile = config.get("profile", None) if hasattr(config, "get") else None
    uart_only = hasattr(config, "get") and config.get("uart_only", "False") == "True"
    if profile:
        import printing
        import run_log
        from accessories import Accessories

        if (
            args.get("debuginput")
            or args.get("debugoutput")
            or args.get("apiserver") != printing.SOCKET
        ):
            raise config.error("Expected private print socket and live controllers")
        printing.register(printer, profile)
        devices = Accessories(config)
        log = run_log.install(printer, devices.instance, profile)
        if config.get("power_loss", "False") == "True":
            import power_loss

            power_loss.install(printer, devices, profile, log)
        if devices.tags and config.getboolean("automatic_tags", False):
            devices.tags.activate(profile)
        if devices.colours:
            devices.colours.restore_reload(profile)
    elif not args.get("debuginput") or args.get("debugoutput") or args.get("apiserver"):
        raise config.error("Expected private input and retained MCU transports")
    reactor = printer.get_reactor()

    ready_sent = False

    def heartbeat(eventtime):
        nonlocal ready_sent
        if printer.get_state_message()[1] != "ready":
            printer.request_exit("error_exit")
            return reactor.NEVER
        if not ready_sent:
            if profile and devices.state == "fault":
                printer.request_exit("error_exit")
                return reactor.NEVER
            if profile and (devices.state == "starting" or not printing.idle(printer)):
                return eventtime + 1
            notify(b"READY=1")
            ready_sent = True
        notify(b"WATCHDOG=1")
        return eventtime + 3

    def ready():
        if uart_only and {name for name, _ in printer.lookup_objects("mcu")} != {"mcu", "mcu U_1"}:
            raise config.error("Expected only the two UART controllers")
        for name, (version, chip, clock, uart) in BOARDS.items():
            if uart_only and not uart:
                continue
            info = printer.lookup_object(name).get_status(reactor.monotonic())
            cfg = info["mcu_constants"]
            if (
                info["mcu_version"] != version
                or cfg.get("MCU") != chip
                or str(cfg.get("CLOCK_FREQ")) != str(clock)
                or str(cfg.get("PWM_MAX")) != "255"
            ):
                raise config.error("Retained controller mismatch")
        if profile:
            devices.start()
        reactor.register_timer(heartbeat, reactor.NOW)

    printer.register_event_handler("klippy:ready", ready)
    printer.register_event_handler("klippy:shutdown", lambda: printer.request_exit("error_exit"))
    return devices if profile else ready


def print_config(
    work,
    settings,
    device,
    profile,
    *,
    panel=None,
    slot=None,
    feed=None,
    source=None,
    colours=None,
    box_environment=False,
    box_air_test=False,
    reader_map=None,
    automatic_tags=False,
    power_loss=False,
):
    from unofficial import printer
    from unofficial.stack import prepare, verify

    if box_air_test and (not box_environment or slot or device == "none"):
        raise ValueError("Expected an isolated monitored Box")
    # Verify the passive profile before adding calibrated drives.
    measured = work / "measured"
    monitor = work / "monitor"
    config = work / "config"
    printer.render(measured, **settings)
    prepare(config, commission_from=measured, operations=True, panel_controls=bool(panel))
    verify(config)
    if device == "none":
        if any((slot, feed, source, colours, box_environment, reader_map, automatic_tags)):
            raise ValueError("Unexpected accessory without a Box")
    else:
        prepare(
            monitor,
            devices=[device],
            probe="beacon",
            retained_box=True,
            environment=box_environment,
        )
        verify(monitor)
        if reader_map is not None:
            from unofficial.box.config import render_config

            (config / "box.cfg").write_text(
                render_config([device], environment=box_environment, retained_rfid=True)
            )
        else:
            (config / "box.cfg").write_bytes((monitor / "box.cfg").read_bytes())
    with (config / "printer.cfg").open("a") as f:
        if device != "none":
            f.write("\n[include box.cfg]\n")
        if slot:
            distance = (colours or {}).get("automatic", {}).get("motion_distance")
            f.write("[plus4_box_guard]\n")
            f.write(
                "observe_motion: True\n" if distance is None else f"motion_distance: {distance}\n"
            )
        if feed or colours:
            if __package__:
                from .feed import section
            else:
                from feed import section
            if feed:
                f.write(section(slot, feed))
            if colours:
                from unofficial.printer.service import ServicePath

                ServicePath(colours["service"])
                for lane, limits in colours["lanes"].items():
                    f.write(section(lane, limits))
                f.write("[plus4_tools]\n")
                for tool, lane in colours["tools"].items():
                    f.write(f"{tool.lower()}: {lane}\n")
        if device == "none":
            f.write("\n")
        f.write("[plus4_handover]\nprofile: " + profile + "\n")
        if device == "none":
            f.write("uart_only: True\n")
        if box_environment:
            f.write("box_environment: True\n")
        if box_air_test:
            f.write("box_air_test: True\n")
        if power_loss:
            if __package__:
                from .printing import recovery_capable
            else:
                from printing import recovery_capable
            if not recovery_capable(slot, feed, colours):
                raise ValueError(
                    "Recovery requires external filament, a guarded lane or automatic colours with measured travel"
                )
            f.write("power_loss: True\n")
        if slot:
            f.write("slot: " + slot + "\n")
            if reader_map is not None:
                if __package__:
                    from .printing import valid_readers
                else:
                    from printing import valid_readers
                if not valid_readers(reader_map):
                    raise ValueError("Invalid reader map")
                f.write("reader_map: " + reader_map + "\n")
                if automatic_tags:
                    f.write("automatic_tags: True\n")
            if source:
                f.write("trace_source: " + source + "\n")
        if feed:
            limits = {k: feed[k] for k in ("step_mm", "gap_mm", "path_max_mm", "total_max_mm")}
            f.write("feed: " + json.dumps(limits, allow_nan=False) + "\n")
        if colours:
            lanes = {
                k: {name: v[name] for name in ("step_mm", "gap_mm", "total_max_mm", "path_max_mm")}
                for k, v in colours["lanes"].items()
            }
            f.write("colours: " + json.dumps(dict(colours, lanes=lanes), allow_nan=False) + "\n")
        if panel:
            f.write("panel: " + panel + "\n")
    (work / "printer_data/gcodes").mkdir(parents=True)
    return config / "printer.cfg"


def main():
    if os.geteuid() == 0 or not os.environ.get("NOTIFY_SOCKET"):
        raise SystemExit("Requires unprivileged systemd activation")
    import klippy

    from unofficial.remote_agent import BOX
    from unofficial.stack import prepare, verify

    os.chdir(WORK)
    request = json.loads(Path("/run/plus4-recovery/device").read_bytes())
    device = request["box"]
    if device != "none" and not BOX.fullmatch(device):
        raise SystemExit("Unsupported Box")
    if "profile" in request:
        sys.path.insert(0, str(BASE))
        import printing

        profile = request["profile"]
        data = (BASE / printing.MANIFEST).read_bytes()
        settings = printing.validate(
            data,
            profile,
            request["sha256"],
            Path("/etc/machine-id").read_text().strip(),
            device,
        )
        config = print_config(
            WORK, settings, device, profile, **printing.accessories(json.loads(data))
        )
        sys.argv = [
            "klippy",
            "-a",
            printing.SOCKET,
            "-I",
            str(WORK / "klippy.tty"),
            "-l",
            str(WORK / "klippy.log"),
            str(config),
        ]
        klippy.main()
        return
    cfg = WORK / "config"
    if device == "none":
        prepare(cfg, probe="beacon")
    else:
        prepare(cfg, devices=[device], probe="beacon", retained_box=True)
    verify(cfg)
    with (cfg / "printer.cfg").open("a") as f:
        f.write("\n[plus4_handover]\n")
        if device == "none":
            f.write("uart_only: True\n")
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
