"""Run packaged upstream Klippy in file-output mode with synthetic devices only."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from . import printer, screen
from .__main__ import OBJECTS, check_job, summary
from .box.config import render_config
from .box.transport import Transport
from .screen.session import replay
from .stack import prepare, verify

BOX = "/dev/serial/by-id/usb-Klipper_stm32f401xc_SYNTHETIC-if00"
TOOLS = {
    "T0": {"slot": "slot0", "material": "PLA"},
    "T1": {"slot": "slot15", "material": "PLA"},
    "T2": {"slot": "slot1", "material": "PLA"},
}
# The pause tests must stop at the end of the corresponding prefix.
PAUSE_JOBS = {
    "calibrated": b"M600\n",
    "runout": b"SIM_RUNOUT\n",
    "filament": b"G4 P1000\nSIM_FILAMENT_LOSS\n",
    "panel": b"SIM_PROGRESS\nSIM_SPEED\nSIM_PANEL\n",
    "stall": (
        b"M83\nSIM_SAMPLE\nG1 E2 F240\nSIM_EDGE\n"
        b"G1 E2 F240\nSIM_SAMPLE\nG1 E-1 F240\nSIM_SAMPLE\n"
        b"G1 E1 F240\nSIM_SAMPLE\nG1 E2 F240\nSIM_SAMPLE\n"
    ),
    "tools": b"T0\nSIM_PROGRESS\nT1\n",
}
AFTER_RESUME = b"T1\nM220 S75\nM221 S95\nM73 P60 R75\nSIM_PROGRESS\nT2\n"
REFUSALS = {
    "missing": "lane_unavailable",
    "wrong_first": "initial_tool_mismatch",
    "passive_heat": "job_invalid",
    "single_fan": "job_invalid",
}
SD_JOBS = {
    **PAUSE_JOBS,
    "observe": PAUSE_JOBS["stall"] + b"SIM_PROGRESS\n",
    "selected": b"T0\nSIM_PROGRESS\n",
    # A marker before the first tool proves there was no partial playback.
    "missing": b"SIM_PROGRESS\nT0\nT1\n",
    "wrong_first": b"SIM_PROGRESS\nT1\n",
    "passive_heat": b"SIM_PROGRESS\nT0\nM141 S25\n",
    "single_fan": b"SIM_PROGRESS\nM106 P1 S255\n",
}
MAPPED = {"tools", "selected", "missing", "wrong_first", "passive_heat"}


def check_prompt(status, message):
    frames = screen.render(status, 17, panel="2.1.3")
    expected = f't5.txt="{message}"'.encode("ascii") + b"\xff\xff\xff"
    titles = [frame for frame in frames if frame.startswith(b"t5.")]
    if titles != [expected]:
        stage = status.get("plus4_tools", {}).get("change_stage")
        raise RuntimeError(f"Missing page 17 title: {message}, got {titles!r} at stage {stage!r}")
    sample = {
        "now": 1,
        "reply_hex": "66 11 ff ff ff",
        "result": {"eventtime": 1, "status": status},
    }
    refresh = next(replay([sample], "2.1.3", host_ui="2.1.3"))
    if refresh["properties"] != len(frames):
        raise RuntimeError("Incomplete panel update for print")


def check_indicators(status, state, white=None, red=None):
    lights = status["plus4_box_indicators"]
    if (lights["state"], lights["white_slot"], lights["red_slot"]) != (state, white, red):
        raise RuntimeError(f"Expected {state} Box indicators, got {lights}")


def _box_messages(protocol, parser, data):
    """Decode full framed packets, including packets with multiple MCU commands."""
    offset = 0
    while offset < len(data):
        packet = data[offset : offset + protocol["MESSAGE_MAX"]]
        size = parser.check_packet(packet)
        if size <= 0:
            raise RuntimeError(f"Malformed Box output packet at byte {offset}")
        offset += size
        pos = protocol["MESSAGE_HEADER_SIZE"]
        end = size - protocol["MESSAGE_TRAILER_SIZE"]
        while pos < end:
            msg_id, _ = parser.msgid_parser.parse(packet, pos)
            message = parser.messages_by_id[msg_id]
            params, pos = message.parse(packet, pos)
            yield message.name, params
        if pos != end:
            raise RuntimeError("Incomplete Box output command")


def box_parser(base, dictionaries):
    protocol = runpy.run_path(str(base.parent / "klippy/msgproto.py"))
    parser = protocol["MessageParser"]()
    parser.process_identify(
        (dictionaries / "plus4-box-klipper.dict").read_bytes(), decompress=False
    )
    return protocol, parser


def check_cycle_packets(base, dictionaries):
    protocol, parser = box_parser(base, dictionaries)
    outputs, drives = {}, {}
    ticks = {pin: [] for pin in ("PA3", "PA4", "PA5", "PA6")}
    positions = {}
    directions = {}
    for name, p in _box_messages(protocol, parser, (base / "output-mcu_box1").read_bytes()):
        if name == "config_digital_out" and p["pin"] in ticks:
            if p["value"] or p["default_value"] or p["max_duration"] != 2 * 84000000:
                raise RuntimeError("Unexpected simulated dryer output configuration")
            outputs[p["oid"]] = p["pin"]
        elif name == "queue_digital_out" and p["oid"] in outputs:
            ticks[outputs[p["oid"]]].append(p["on_ticks"])
        elif name == "config_stepper":
            drives[p["oid"]] = p["step_pin"]
        elif name == "set_next_step_dir":
            directions[p["oid"]] = p["dir"]
        elif name == "queue_step":
            pin = drives[p["oid"]]
            counts = positions.setdefault(pin, [0, 0])
            counts[directions.get(p["oid"], 0)] += p["count"]
    if positions != {"PC14": [118, 118], "PB9": [118, 118]}:
        raise RuntimeError(f"Expected a reversible half millimetre on each of A and B: {positions}")
    for board, output in (("mainboard", "output-U_1"), ("toolhead", "output")):
        parser = protocol["MessageParser"]()
        parser.process_identify(
            (dictionaries / f"plus4-{board}-klipper.dict").read_bytes(), decompress=False
        )
        pins, steps, directions = {}, {}, {}
        for name, p in _box_messages(protocol, parser, (base / output).read_bytes()):
            if name == "config_stepper":
                pins[p["oid"]] = p["step_pin"]
            elif name == "set_next_step_dir":
                directions[p["oid"]] = p["dir"]
            elif name == "queue_step":
                counts = steps.setdefault(pins[p["oid"]], [0, 0])
                counts[directions.get(p["oid"], 0)] += p["count"]
        if board == "mainboard":
            if set(steps) != {"PB4", "PC14"} or any(
                abs(a - b) > 1 or min(a, b) < 100 for a, b in steps.values()
            ):
                raise RuntimeError(f"Expected reversible CoreXY service travel: {steps}")
        elif set(steps) != {"PB9"} or abs(sum(steps["PB9"]) - 532) > 1:
            raise RuntimeError(f"Expected a synthetic 1 mm purge: {steps}")
    print("Passed CoreXY cutter and brush return, purge and stationary Z", flush=True)
    for pin, values in ticks.items():
        expected = [int(i in (2, 3, 5) if pin == "PA3" else i < 13) for i in range(14)]
        if values != expected:
            raise RuntimeError(f"Unexpected simulated dryer sequence on {pin}: {values}")
    print(
        "Passed reversible lane A/B transport, dryer hold, cooldown and shutdown packets",
        flush=True,
    )


def check_air_packets(base, dictionaries):
    protocol, parser = box_parser(base, dictionaries)
    outputs = {}
    transitions = []
    for name, p in _box_messages(protocol, parser, (base / "output-mcu_box1").read_bytes()):
        if name == "config_digital_out":
            if p["value"] or p["default_value"] or p["max_duration"] != 2 * 84_000_000:
                raise RuntimeError("Unexpected Box fan startup or duration limit")
            outputs[p["oid"]] = p["pin"]
        elif name == "queue_digital_out":
            transitions.append((outputs[p["oid"]], p["on_ticks"], p["clock"]))
    if (
        set(outputs.values()) != {"PA4", "PA5", "PA6"}
        or [(pin, value) for pin, value, _ in transitions] != [("PA5", 1), ("PA5", 0)]
        or transitions[1][2] - transitions[0][2] != 84_000_000
    ):
        raise RuntimeError(f"Unexpected Box cold fan sequence: {outputs}, {transitions}")
    print("Passed cold Box B fan, one second pulse with MCU timeout and no heater pin", flush=True)


def check_indicator_packets(base, dictionaries, count, scenario):
    # Check the actual emitted pin commands independently of the host status.
    protocol, parser = box_parser(base, dictionaries)
    expected = {
        "runout": {(1, "PA1"), (1, "PA2")},
        "stall": {(1, "PA1"), (1, "PA2")},
        "observe": {(1, "PA1")},
        "selected": {(1, "PA1")},
        "tools": {(1, "PA1"), (1, "PB5"), (4, "PC4"), (4, "PC5")},
    }[scenario]
    lit = set()
    for number in range(1, count + 1):
        pins = {}
        initial = []
        data = (base / f"output-mcu_box{number}").read_bytes()
        for name, params in _box_messages(protocol, parser, data):
            if name == "buttons_query":
                initial.append(params["invert"])
            elif name == "config_digital_out":
                if params["value"] or params["default_value"]:
                    raise RuntimeError("Expected low Box startup and shutdown outputs")
                pins[params["oid"]] = params["pin"]
            elif name == "queue_digital_out" and params["on_ticks"]:
                lit.add((number, pins[params["oid"]]))
        if initial != [0x80]:
            raise RuntimeError(f"Unexpected Box {number} polling baseline: {initial}")
        if set(pins.values()) != {"PA1", "PA2", "PB4", "PB5", "PA14", "PA15", "PC4", "PC5"}:
            raise RuntimeError(f"Unexpected Box {number} digital outputs: {pins}")
    if lit != expected:
        raise RuntimeError(f"Unexpected {scenario} indicator pins: {lit}")
    print(f"Passed {scenario} Box pin check using the packaged MCU protocol", flush=True)


def check_active(base, scenario):
    active = json.loads((base / "active.json").read_bytes())
    preflight = active["plus4_job"]
    required = ["T0", "T1", "T2"] if scenario == "tools" else ["T0"]
    if (
        preflight["checked"] is not True
        or preflight["ok"] is not True
        or preflight["required_tools"] != required
        or preflight["initial_slot"] != "slot0"
    ):
        raise RuntimeError(f"Missing mapped SD preflight: {preflight}")
    check_indicators(active, "armed", "slot0")
    if scenario == "tools":
        check_prompt(active, "T0 Box 1A - Next T1 Box 4D - tools.gcode")
    else:
        check_prompt(active, "T0 Box 1A - selected.gcode")
    if scenario == "selected":
        frames = screen.render(active, 17, panel="2.1.3")
        if b't10.txt=""\xff\xff\xff' not in frames:
            raise RuntimeError("Expected cleared chamber target on passive chamber profile")
        final = json.loads((base / "final.json").read_bytes())
        if final["print_stats"]["state"] != "complete":
            raise RuntimeError("M23/M24 job failed to complete")
        print("Passed M23/M24, T0 indicator and passive chamber print page", flush=True)
    else:
        continued = json.loads((base / "continued.json").read_bytes())
        forecast = continued["plus4_job"]
        if (
            forecast["remaining_tools"] != ["T2", "T0"]
            or forecast["refill_tools"] != ["T2", "T0"]
            or forecast.get("next_change") != {"command": "T2", "slot": "slot1", "line": 9}
            or forecast["slicer_remaining_minutes"] != 75
            or continued["display_status"]["progress"] != 0.60
        ):
            raise RuntimeError(f"Unexpected remaining job details: {forecast}")
        if b't1.txt="1h15m"' + b"\xff\xff\xff" not in screen.render(continued, 17, panel="2.1.3"):
            raise RuntimeError("Expected the slicer time on the paired panel")
        check_prompt(continued, "T1 Box 4D - Box 1B empty (T2 needed later)")
        check_indicators(continued, "refill", "slot15", "slot1")
        print("Passed M73 and next-use priority for two empty lanes on screen and Box", flush=True)


def check_refusal(base, scenario, run):
    refusal = base / "refused.json"
    if run.returncode != 255 or not refusal.is_file() or (base / "active.json").exists():
        raise RuntimeError(f"Expected preflight refusal for {scenario}:\n{run.stdout[-1800:]}")
    status = json.loads(refusal.read_bytes())
    result = status["plus4_job"]
    if (
        result["checked"] is not True
        or result["ok"] is not False
        or result["reasons"] != [REFUSALS[scenario]]
        or (scenario == "passive_heat" and result["issue_line"] != 3)
        or (scenario == "single_fan" and result["issue_line"] != 2)
        or result["missing_tools"] != (["T1"] if scenario == "missing" else [])
        or status["print_stats"]["state"] != "standby"
        or status["virtual_sdcard"]["is_active"] is not False
        or status["virtual_sdcard"]["file_position"] != 0
    ):
        raise RuntimeError(f"Invalid preflight refusal for {scenario}: {status}")
    print(f"Passed {scenario} refusal before the first SD command", flush=True)


def check_stall(base, final):
    # All six samples use past MCU step positions. Only the first positive
    # move has an encoder edge, and the retract/prime pair cancels out.
    for index, mm in enumerate((0, 0, 2, 1, 2, 4)):
        sample = json.loads((base / f"motion-{index}.json").read_bytes())
        guard = sample["plus4_box_guard"]
        if (
            abs(guard["motion_advance"] - mm) > 0.01
            or guard["motion_distance"] != 3.0
            or sample["plus4_box box1"]["motion_edges"] != int(index > 0)
            or guard["latched"] is not (index == 5)
        ):
            raise RuntimeError(f"Unexpected motion sample {index}: {guard}")
    guard = final["plus4_box_guard"]
    if guard["reason"] != "motion_stall" or guard["lost_slot"] != "slot0":
        raise RuntimeError(f"Expected a latched Box 1A stall: {guard}")
    check_prompt(final, "Check Box 1A motion")
    check_indicators(final, "runout", red="slot0")
    recovered = json.loads((base / "recovered.json").read_bytes())
    guard = recovered["plus4_box_guard"]
    if (
        guard["state"] != "armed"
        or guard["slot"] != "slot0"
        or recovered["plus4_box box1"]["motion_edges"] != 2
        or not recovered["pause_resume"]["is_paused"]
        or recovered["virtual_sdcard"] != final["virtual_sdcard"]
    ):
        raise RuntimeError("Expected supervised recovery without advancing SD")
    check_indicators(recovered, "armed", "slot0")
    print(
        "Passed extrusion history, retraction, encoder stall, panel and manual re-arm", flush=True
    )


def check_pause(base, scenario):
    final = json.loads((base / "final.json").read_bytes())
    result = final["plus4_job"]
    if not result["checked"] or not result["ok"]:
        raise RuntimeError(f"{scenario} did not pass native preflight: {result}")
    sd = final["virtual_sdcard"]
    runout = scenario in ("runout", "stall")
    if (
        final["gcode_macro M600"]["pending"] is not (scenario in ("calibrated", "tools"))
        or not final["pause_resume"]["is_paused"]
        or final["print_stats"]["state"] != "paused"
        or sd["is_active"]
        or sd["file_position"] != len(SD_JOBS[scenario])
    ):
        raise RuntimeError(f"{scenario} did not pause the simulated print: {sd}")
    if scenario == "panel":
        active = json.loads((base / "active.json").read_bytes())

        def frame(stamp, events):
            return {
                "events_hex": events,
                "reply_hex": "66 11 ff ff ff",
                "now": stamp,
                "result": {"eventtime": stamp, "status": active},
            }

        gestures = list(
            replay(
                [frame(1, ""), frame(2, "65 11 01 01 ff ff ff")],
                "2.1.3",
                host_ui="2.1.3",
                controls=True,
            )
        )
        if gestures[-1]["action"] != "pause" or json.loads((base / "panel.json").read_bytes()) != {
            "accepted": True
        }:
            raise RuntimeError("Expected a native pause from page 17")
        if (
            json.loads((base / "speed.json").read_bytes()) != {"accepted": True}
            or abs(final["gcode_move"]["speed_factor"] - 0.75) > 0.00001
        ):
            raise RuntimeError("Panel adjustment did not reach the Klipper speed override")
        print("Passed panel speed override, immediate pause and paused SD position", flush=True)
        return
    if scenario == "filament":
        if final["filament_switch_sensor filament"]["filament_detected"] is not False:
            raise RuntimeError("Printer switch did not report a loss")
        check_prompt(final, "Check printer filament")
        print("Passed printer-only filament loss pause and page 17 prompt", flush=True)
        return
    guard = final["plus4_box_guard"]
    if guard["latched"] is not runout or guard["pause_requested"] is not runout:
        raise RuntimeError(f"Unexpected Box guard status after {scenario}: {guard}")
    if scenario == "stall":
        check_stall(base, final)
    elif scenario == "tools":
        tool = final["plus4_tools"]
        if (guard["slot"], tool["pending_tool"], tool["pending_slot"]) != ("slot0", "T1", "slot15"):
            raise RuntimeError("Expected T0 to continue and T1 to request slot15")
        check_prompt(final, "Check Box 1A path - Next T1 Box 4D")
        check_indicators(final, "change", "slot0", "slot15")
        for phase, title in (
            ("released", "Load T1 - Box 4D"),
            ("settling", "Wait for sensors - T1 Box 4D"),
            ("changed", "Verify T1 Box 4D - Arm slot15"),
        ):
            snapshot = json.loads((base / f"{phase}.json").read_bytes())
            if (
                snapshot["plus4_box_guard"]["state"] != "runout"
                or snapshot["virtual_sdcard"] != sd
                or not snapshot["pause_resume"]["is_paused"]
            ):
                raise RuntimeError(f"Lost pause or guard latch during {phase}")
            check_prompt(snapshot, title)
            check_indicators(snapshot, "verify", red="slot15")
        print(
            "Passed direct resume refusal, path release, sensor settling and manual arm prompt",
            flush=True,
        )
        armed = json.loads((base / "armed.json").read_bytes())
        if armed["plus4_box_guard"]["slot"] != "slot15" or armed["virtual_sdcard"] != sd:
            raise RuntimeError("Manual re-arm must not advance the paused SD print")
        check_prompt(armed, "T1 - Check resume")
        check_indicators(armed, "ready", "slot15")
        second = json.loads((base / "second.json").read_bytes())
        if (
            second["gcode_move"]["speed_factor"] != 0.75
            or second["gcode_move"]["extrude_factor"] != 0.95
            or second["virtual_sdcard"]["file_position"] != len(SD_JOBS["tools"] + AFTER_RESUME)
            or second["plus4_tools"]["active_tool"] != "T1"
            or second["plus4_tools"]["pending_tool"] != "T2"
            or second["plus4_tools"]["pending_slot"] != "slot1"
            or "next_change" in second["plus4_job"]
        ):
            raise RuntimeError("Expected T1 to continue and T2 to pause after confirmed resume")
        check_prompt(second, "Refill T2 - Box 1B")
        if json.loads((base / "cancel.json").read_bytes()) != {"accepted": True}:
            raise RuntimeError("Missing panel acknowledgement of the second change cancellation")
        check_indicators(second, "change", "slot15", "slot1")
        cancelled = json.loads((base / "cancelled.json").read_bytes())
        check_indicators(cancelled, "armed", "slot15")
        initial = json.loads((base / "snapshot.json").read_bytes())
        active = json.loads((base / "active.json").read_bytes())
        records = [
            {
                "reply_hex": f"66 {page:02x} ff ff ff",
                "navigation_hex": f"66 {dest:02x} ff ff ff" if dest else "",
                "now": t,
                "result": {"eventtime": t, "status": sample},
            }
            for t, (sample, page, dest) in enumerate(
                ((initial, 3, None), (active, 3, 17), (second, 17, None), (cancelled, 17, 3)), 1
            )
        ]
        pages = list(replay(records, "2.1.3", host_ui="2.1.3", controls=True))
        if [r["page"] for r in pages] != [3, 17, 17, 3] or any(r["action"] for r in pages):
            raise RuntimeError("Paired display did not follow the virtual SD job")
        print("Passed paired home, printing and cancelled job transitions", flush=True)
        if (
            cancelled["print_stats"]["state"] != "cancelled"
            or "slicer_remaining_minutes" in cancelled["plus4_job"]
            or "next_change" in cancelled["plus4_job"]
            or "refill_tools" in cancelled["plus4_job"]
            or cancelled["extruder"]["target"] != 0
            or cancelled["gcode_move"]["speed_factor"] != 1
            or cancelled["gcode_move"]["extrude_factor"] != 1
            or cancelled["virtual_sdcard"]["file_size"] != 0
            or cancelled["pause_resume"]["is_paused"] is not False
            or cancelled["gcode_macro M600"]["pending"] is not False
            or cancelled["plus4_tools"]["pending_tool"] is not None
            or cancelled["plus4_tools"]["pending_slot"] is not None
            or cancelled["plus4_tools"]["change_stage"] is not None
            or cancelled["plus4_tools"]["source_slot"] is not None
        ):
            raise RuntimeError("Cancelled tool change left a pending pause")
        print(
            "Passed T0, T1, Box 4D re-arm, resume, empty T2, refill prompt and panel cancel",
            flush=True,
        )
    else:
        if runout:
            check_indicators(final, "runout", red="slot0")
        check_prompt(final, "Check Box runout" if runout else "M600 - Change filament")
        cause = "Box runout" if runout else "M600"
        print(f"Passed native {cause} pause and panel prompt before next SD command", flush=True)


def check_snapshot(base, layout, scenario):
    errors = json.loads((base / "errors.json").read_bytes())
    if scenario == "filament":
        if errors != ["!! Filament sensor triggered"]:
            raise RuntimeError(f"Expected exactly the printer switch warning: {errors}")
    elif errors:
        raise RuntimeError(f"{scenario} Klipper command failed: {errors[0]}")
    status = json.loads((base / "snapshot.json").read_bytes())
    report = summary(status, layout=layout)
    if layout:
        if report["stack"]["motion_distance_matches"] is False:
            raise RuntimeError("Host encoder distance differs from the staged profile")
        if layout["indicators"]:
            check_indicators(status, "off")
            loaded = json.loads((base / "loaded.json").read_bytes())
            check_indicators(loaded, "armed", "slot0")
        if report["stack"]["tool_mapping_matches"] is False:
            raise RuntimeError("The packaged host disagrees with the staged tool map")
        for key in ("missing", "unexpected", "controller_mismatch"):
            if report["stack"][key]:
                raise RuntimeError(f"{scenario} {key}: {report['stack'][key]}")

    # Exercise the packaged screen session using the actual host status
    # and simulated ready, sleep and wake notifications.
    def cycle(t, event, page):
        return {
            "events_hex": event + " ff ff ff" if event else "",
            "reply_hex": f"66 {page:02x} ff ff ff",
            "now": t,
            "result": {"eventtime": t, "status": status},
        }

    calibrated = scenario == "calibrated"
    records = [
        cycle(1, "88", 3),
        {"events_hex": "86 ff ff ff"},
        cycle(3, "87", 35 if calibrated or scenario == "panel" else 3),
    ]
    updates = list(replay(records, "2.1.3", host_ui="2.1.3", initialize=scenario == "panel"))
    if scenario == "panel" and [item["initialized"] for item in updates] != [True, False, False]:
        raise RuntimeError("Expected one panel startup on ready")
    counts = [item["properties"] for item in updates]
    if counts != [3, 0, 9 if calibrated or scenario == "panel" else 3]:
        raise RuntimeError(f"Unexpected panel updates for {scenario}: {counts}")
    if calibrated:
        climate = [
            cycle(4, "", 99),
            cycle(5, "", 100),
            cycle(6, "", 135),
            cycle(7, "65 87 03 01", 135),
        ]
        pages = list(replay(climate, "2.1.3", host_ui="2.1.3"))
        if [p["properties"] for p in pages] != [2, 2, 0, 2] or pages[-1]["box"] != 4:
            raise RuntimeError("Expected a confirmed Box 4 climate preview")
        if report["box"]["guard"]["state"] != "disarmed":
            raise RuntimeError("Runout monitor armed without a manual request")
        plan = Transport(
            max_age=2,
            stall_timeout=3,
            operation_timeout=6,
            tools={"T1": {"slot": "slot15", "material": "PLA"}},
        )
        result = plan.step(status, sampled_at=1, now=1, action="select", tool="T1")
        if result["selected_slot"] != "slot15" or result["loaded_slot"] is not None:
            raise RuntimeError(f"Failed selection in fourth Box: {result['reason']}")
        edited = json.loads((base / "edited.json").read_bytes())
        paused = json.loads((base / "final.json").read_bytes())
        if (
            edited["plus4_job"]["reasons"] != ["file_changed"]
            or edited["print_stats"]["state"] != "paused"
            or edited["pause_resume"]["is_paused"] is not True
            or edited["virtual_sdcard"] != paused["virtual_sdcard"]
            or edited["gcode_macro M600"]["pending"] is not True
        ):
            raise RuntimeError("Changed file did not preserve the paused job")
        print("Passed paused file edit refusal, panel reconnect and Box 4 selection", flush=True)
    if scenario in MAPPED:
        check_active(base, scenario)
    if scenario == "observe":
        active = json.loads((base / "active.json").read_bytes())
        guard = active["plus4_box_guard"]
        sample = guard["motion_observation"]
        if (
            not active["plus4_job"]["ok"]
            or not guard["motion_active"]
            or guard["state"] != "armed"
            or guard["motion_distance"] is not None
            or sample["edges"] != 1
            or sample["multiple_edge_samples"] != 0
            or sample["samples"] < 6
            or abs(sample["max_advance"] - 4) > 0.01
        ):
            raise RuntimeError(f"Unexpected Box observation: {guard}")
        print("Passed encoder observation without enforcing a stall limit", flush=True)
    if scenario in PAUSE_JOBS:
        check_pause(base, scenario)
    if scenario == "operations":
        before = json.loads((base / "fans.json").read_bytes())
        for fan in (
            "fan",
            "fan_generic auxiliary_cooling_fan",
            "fan_generic chamber_circulation_fan",
        ):
            if before[fan]["speed"] != 1 or status[fan]["speed"] != 0:
                raise RuntimeError(
                    f"Expected {fan} speed 1 then 0, got {before[fan]} then {status[fan]}"
                )
        print("Passed PRINT_END fan shutdown through PLUS_FOUR_STOP", flush=True)


def exercise(payload: Path, work: Path, scenario: str) -> None:
    base = work / scenario
    box_count = {
        "box": 1,
        "air": 1,
        "retained": 1,
        "operations": 1,
        "four_boxes": 4,
        "calibrated": 4,
        "runout": 1,
        "stall": 1,
        "observe": 1,
        "tools": 4,
    }.get(scenario, 1 if scenario in MAPPED else 0)
    devices = [BOX.replace("SYNTHETIC", f"SYNTHETIC{i}") for i in range(box_count)]
    profile = None
    if scenario in SD_JOBS:
        profile = work / f"{scenario}-measurements"
        # Parser fixtures only. No heating commands are sent.
        chamber = scenario not in ("selected", "passive_heat", "single_fan", "panel")
        printer.render(
            profile,
            stage="commission",
            part_fan="pb4",
            chamber=chamber,
            adxl345=True,
            x_offset=0,
            y_offset=0,
            z_offset=1,
            hall_raw=[1000, 2000],
            calibration={
                "extruder": {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20},
                "heater_bed": {"pid_kp": 30, "pid_ki": 2, "pid_kd": 40},
                **(
                    {"heater_generic chamber": {"pid_kp": 50, "pid_ki": 3, "pid_kd": 60}}
                    if chamber
                    else {}
                ),
                "input_shaper": {
                    "shaper_type_x": "mzv",
                    "shaper_freq_x": 42.5,
                    "shaper_type_y": "ei",
                    "shaper_freq_y": 48.5,
                },
            },
        )
    layout = None
    if scenario == "diagnostics":
        prepare(base)
        layout = verify(base)
    elif scenario == "retained":
        devices = [devices[0].replace("stm32f401xc", "QIDI_BOX_V1_1.1.1")]
        prepare(base, devices=devices, probe="beacon", environment=True, retained_box=True)
        layout = verify(base)
    elif scenario == "air":
        prepare(base, devices=devices, environment=True, air_test=True)
        layout = verify(base)
    elif scenario in ("box", "four_boxes") or scenario in SD_JOBS:
        tools = None
        if scenario in MAPPED:
            tools = (
                TOOLS
                if scenario == "tools"
                else {"T0": TOOLS["T0"], "T1": {"slot": "slot3", "material": "PLA"}}
            )
        prepare(
            base,
            devices=devices,
            environment=bool(devices),
            reader_probe=bool(devices),
            stationary_tags=scenario == "four_boxes",
            commission_from=profile,
            operations=profile is not None,
            panel_controls=scenario in ("panel", "tools"),
            runout_guard=profile is not None and bool(devices),
            tools=tools,
            indicators=scenario in MAPPED or scenario in ("runout", "stall", "observe"),
            observe_motion=scenario == "observe",
            motion_distance=3.0 if scenario == "stall" else None,
        )
        layout = verify(base)
        if scenario in SD_JOBS:
            job = work / f"printer_data/gcodes/{scenario}.gcode"
            followup = AFTER_RESUME + b"T0\n" if scenario == "tools" else b""
            job.write_bytes(SD_JOBS[scenario] + followup + b"PRINT_END\n")
            if scenario == "tools":
                report = check_job(base, job)
                if not report["ok"] or report["initial_slot"] != "slot0":
                    raise RuntimeError("Staged mapping did not match simulated tool requests")
            if scenario == "passive_heat":
                report = check_job(base, job)
                if report["ok"] or report["issues"][0]["line"] != 3:
                    raise RuntimeError("Offline check missed chamber heating on passive profile")
        # Exercise the same host-state prerequisites as the reader without issuing SPI requests.
        with (base / "printer.cfg").open("a") as f:
            f.write("""
[gcode_macro CHECK_READER_STATE]
gcode:
    {% if printer.print_stats.state != 'standby' or printer.idle_timeout.state not in ['Ready', 'Idle'] %}
        { action_raise_error('Reader idle prerequisites missing') }
    {% endif %}
""")
    else:
        target = work / "stock-profile" if scenario == "stock" else base
        printer.render(
            target,
            stage="commission",
            probe="stock",
            x_offset=0,
            y_offset=0,
            z_offset=1.0,
            part_fan="stock" if scenario == "stock" else "pb4",
            chamber=True,
            adxl345=True,
        )
        if scenario == "stock":
            prepare(base, commission_from=target)
            layout = verify(base)
        else:
            with (base / "printer.cfg").open("a") as f:
                f.write("\n[include operations.cfg]\n")
                f.write(
                    render_config(
                        devices, lights=True, environment=True, reader_probe=True, bench_drives=True
                    )
                )
    commands = ["M115", "STATUS"]
    if scenario in ("box", "four_boxes") or scenario in SD_JOBS:
        commands.append("CHECK_READER_STATE")
    commands.extend(f"PLUS_FOUR_BOX_STATUS BOX=box{i + 1}" for i in range(box_count))
    if scenario == "operations":
        commands.extend(
            (
                "M106 P0 S255",
                "M106 P2 S255",
                "M106 P3 S255",
                "G4 P2000",
                "M400",
                "CHECK_FANS",
                "M141 S0",
                "PRINT_END",
                "G4 P2000",
                "M400",
            )
        )
    if scenario == "calibrated":
        commands.extend(("PLUS_FOUR_BOX_GUARD_STATUS", "PLUS_FOUR_BOX_GUARD_CHECK"))
    with (base / "printer.cfg").open("a") as f:
        f.write("\n[plus4_snapshot]\n")
        if scenario == "operations":
            f.write("cycle: True\n")
    (base / "objects.json").write_text(json.dumps(OBJECTS))
    commands.append("CHECK_STACK")
    if scenario == "operations":
        commands.extend(("SIM_BOX_CYCLE", "M400"))
    if scenario == "air":
        commands.extend(
            (
                "SIM_COLD_BOX",
                "PLUS_FOUR_BOX_AIR_TEST BOX=box1 FAN=B CONFIRM=COLD_EMPTY",
                "G4 P2000",
                "M400",
            )
        )
    if scenario in ("filament", "calibrated"):
        commands.append("SIM_FILAMENT")
    if scenario in MAPPED or scenario in ("runout", "stall", "observe"):
        load = {"wrong_first": "SIM_TWO_SPOOLS", "tools": "SIM_THREE_SPOOLS"}.get(
            scenario, "SIM_LOADED"
        )
        # Let the indicator timer observe an armed lane before injecting loss.
        commands.extend((load, "PLUS_FOUR_BOX_ARM SLOT=slot0 CONFIRM=LOADED", "SIM_ARMED"))
    if scenario in ("selected", "missing", "single_fan"):
        commands.extend((f"M23 {scenario}.gcode", "M24"))
    elif scenario in SD_JOBS:
        commands.append(f"SDCARD_PRINT_FILE FILENAME={scenario}.gcode")
    (base / "input.gcode").write_text("\n".join(commands) + "\n")
    dictionaries = payload / "firmware"
    args = [
        sys.executable,
        "-B",
        str(work / "klippy/klippy.py"),
        "-i",
        "input.gcode",
        "-o",
        "output",
        "-d",
        str(dictionaries / "plus4-toolhead-klipper.dict"),
        "-d",
        f"U_1={dictionaries}/plus4-mainboard-klipper.dict",
    ]
    outputs = ["output", "output-U_1"]
    for i in range(1, box_count + 1):
        args += ["-d", f"mcu_box{i}={dictionaries}/plus4-box-klipper.dict"]
        outputs.append(f"output-mcu_box{i}")
    # Use debug input and debug output together. The MCU transport is always a file.
    run = subprocess.run(
        [*args, "printer.cfg"],
        check=False,
        cwd=base,
        env=dict(os.environ, HOME=str(work), PYTHONPATH=str(Path(__file__).resolve().parents[1])),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=45,
    )
    if scenario in REFUSALS:
        check_refusal(base, scenario, run)
        return
    if run.returncode or not all(
        (base / name).is_file() and (base / name).stat().st_size for name in outputs
    ):
        raise RuntimeError(f"Klippy file-output check failed for {scenario}:\n{run.stdout[-2000:]}")
    try:
        check_snapshot(base, layout, scenario)
    except Exception as exc:
        raise RuntimeError(f"Snapshot failed for {scenario}:\n{run.stdout[-2000:]}") from exc
    if layout and layout["indicators"]:
        check_indicator_packets(base, dictionaries, box_count, scenario)
    if scenario == "air":
        check_air_packets(base, dictionaries)
    if scenario == "operations":
        check_cycle_packets(base, dictionaries)
    print(f"Passed {scenario} ({len(outputs)} simulated controllers)", flush=True)


def check_box_startup(extras):
    """Replay stable input levels through the packaged Klipper button decoder."""
    buttons = runpy.run_path(str(extras / "buttons.py"))
    load_box = runpy.run_path(str(extras / "plus4_box.py"))["load_config_prefix"]

    def start_bank():
        events, commands, responses, configure = {}, [], {}, []
        mcu = SimpleNamespace(
            register_config_callback=configure.append,
            create_oid=lambda: 1,
            add_config_cmd=lambda cmd, **kw: commands.append(cmd),
            alloc_command_queue=lambda: None,
            lookup_command=lambda *a, **kw: SimpleNamespace(send=lambda args: None),
            get_query_slot=lambda oid: 100,
            seconds_to_clock=lambda seconds: round(seconds * 84000000),
            register_serial_response=lambda cb, fmt, oid: responses.update({oid: cb}),
        )
        pins = SimpleNamespace(
            lookup_pin=lambda name, **kw: {
                "chip": mcu,
                "chip_name": "mcu_box1",
                "pin": name.split(":")[1],
                "pullup": int("^" in name),
                "invert": "!" in name,
            }
        )
        objects = {
            "pins": pins,
            "gcode": SimpleNamespace(register_mux_command=lambda *a, **kw: None),
        }
        reactor = SimpleNamespace(register_async_callback=lambda cb: cb(0))
        host = SimpleNamespace(
            lookup_object=objects.get,
            load_object=lambda cfg, name: objects.get(name),
            register_event_handler=events.__setitem__,
            get_reactor=lambda: reactor,
            config_error=ValueError,
        )
        cfg = SimpleNamespace(get_printer=lambda: host, get_name=lambda: "plus4_box box1")
        objects["buttons"] = buttons["PrinterButtons"](cfg)
        box = load_box(cfg)
        if "klippy:mcu_identify" in events:
            events["klippy:mcu_identify"]()
        for build in configure:
            build()
        events["klippy:ready"]()
        assert box.get_status(0)["path_occupied"] is None
        (query,) = [cmd for cmd in commands if cmd.startswith("buttons_query ")]
        return box, int(query.split("invert=")[1]), responses[1]

    for levels in range(64):
        box, initial, report = start_bank()
        # A stable bank only generates a report when different from the
        # controller's starting comparison value. Never inject a missing one.
        if levels != initial:
            report({"ack_count": 0, "state": bytes([levels]), "#receive_time": 1.0})
        state = box.get_status(1)
        assert state["present"] == [not levels & bit for bit in (1, 2, 4, 8)], (levels, state)
        assert state["path_occupied"] == (not levels & 16)
        assert state["lane_changes"] == [0] * 4
        assert state["motion_edges"] == state["path_changes"] == 0
        report({"ack_count": 1, "state": bytes([levels ^ 0x20]), "#receive_time": 2.0})
        assert box.get_status(2)["motion_edges"] == 1
    print("Passed all 64 Box startup levels and first encoder transitions", flush=True)


def simulate(payload: Path) -> None:
    payload = payload.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "printer_data/gcodes").mkdir(parents=True)
        # Recompile Klipper's helper for the build machine in a throwaway host tree.
        shutil.copytree(
            payload / "host/klipper/klippy",
            work / "klippy",
            ignore=shutil.ignore_patterns("*.so", "*.pyc", "__pycache__"),
        )
        check_box_startup(work / "klippy/extras")
        # Check the renderer against the pinned Beacon model loader and
        # inverse polynomial, with synthetic data and no serial transport.
        beacon = work / "synthetic-beacon"
        serial = "/dev/serial/by-id/usb-Beacon_SYNTHETIC-if00"
        printer.render(
            beacon,
            stage="commission",
            probe="beacon",
            part_fan="pb4",
            beacon_serial=serial,
            x_offset=10,
            y_offset=-10,
            calibration={
                "beacon model default": {
                    "serial": serial,
                    "model_coef": [2.6, 2.4] + [0.0] * 8,
                    "model_domain": [1e-7, 2e-7],
                    "model_range": [0.2, 5.0],
                    "model_temp": 30.0,
                    "model_offset": 0.0,
                }
            },
        )
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import configparser
from extras.beacon import BeaconModel
config=configparser.ConfigParser(interpolation=None)
config.read("../synthetic-beacon/printer.cfg")
class Settings:
    section=config["beacon model default"]
    def getfloatlist(self,key,count=None):
        items=list(map(float,self.section[key].split(",")))
        assert count is None or len(items)==count
        return items
    def getfloat(self,key,*args):
        return self.section.getfloat(key)
model=BeaconModel.load("default",Settings(),None)
for z in (0.3,2.,4.9):
    assert abs(model.freq_to_dist_raw(model.dist_to_freq_raw(z))-z)<1e-7

# Exercise the bundled G28 dispatcher and Klipper templates with stationary
# synthetic hardware. Record the scripts and axis requests in issue order.
from types import SimpleNamespace
from extras.beacon import BeaconHomingHelper
from extras.gcode_macro import PrinterGCodeMacro
from gcode import GCodeCommand
trace = []
commands = {"G28": lambda cmd: trace.append("HOME " + next(iter(cmd.get_command_parameters())))}
def register(name, handler):
    if handler is None:
        return commands.pop(name)
    commands[name] = handler
def command(name, line, params):
    return GCodeCommand(gcode, name, line, params, False)
gcode = SimpleNamespace(register_command=register, create_gcode_command=command,
    respond_info=print, respond_raw=print,
    run_script_from_command=lambda text: trace.extend(text.strip().splitlines()))
tool = SimpleNamespace(get_position=lambda: [20,20,5,0],
    get_kinematics=lambda: SimpleNamespace(get_status=lambda t: {"homed_axes":"xyz"}),
    manual_move=lambda pos,speed: trace.append(pos))
objects = {"gcode":gcode, "toolhead":tool, "homing":None}
printer = SimpleNamespace(load_object=lambda cfg,name: objects[name], lookup_object=objects.get)
section = config["beacon"]
cfg = SimpleNamespace(get_name=lambda:"beacon", get_printer=lambda:printer,
    has_section=config.has_section, get=section.get, getboolean=section.getboolean,
    getfloat=lambda key,default,**kw: section.getfloat(key,default),
    getchoice=lambda key,choices,default: choices[section.get(key,default)])
macro = objects["gcode_macro"] = PrinterGCodeMacro(cfg)
macro.create_template_context = lambda: {"printer":{"configfile":{"settings":config},
    "beacon":{"model":"default"}}}
sensor = SimpleNamespace(printer=printer, gcode=gcode, reactor=SimpleNamespace(monotonic=lambda:1),
    x_offset=section.getfloat("x_offset"), y_offset=section.getfloat("y_offset"))
BeaconHomingHelper(sensor, cfg, [float(v) for v in section["home_xy_position"].split(",")])
def expected(axis, current):
    setting = f"SET_TMC_CURRENT STEPPER=stepper_{axis.lower()} CURRENT="
    return [setting+current, "G4 P2000", "HOME "+axis, "SAVE_GCODE_STATE NAME=plus4_backoff",
            "G90", f"G1 {axis}20 F3000", "M400", setting+"1.07",
            "RESTORE_GCODE_STATE NAME=plus4_backoff MOVE=0"]
y, x, z = expected("Y","0.856"), expected("X","0.642"), [[142.5,162.5],"HOME Z"]
for axes, wanted in [("",y+x+z), ("Y",y), ("X",x), ("Z",z), ("XY",y+x)]:
    trace.clear()
    commands["G28"](command("G28","G28 "+axes,dict.fromkeys(axes,"0")))
    assert trace == wanted, trace
""",
            ],
            cwd=work / "klippy",
            check=True,
            timeout=30,
        )
        print("Passed Beacon model loading, distance round trip and G28 hook order", flush=True)
        shutil.copyfile(
            Path(__file__).with_name("sim_snapshot.py"), work / "klippy/extras/plus4_snapshot.py"
        )
        for name in (
            "diagnostics",
            "retained",
            "air",
            "box",
            "four_boxes",
            "stock",
            "operations",
            *SD_JOBS,
        ):
            exercise(payload, work, name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path, help="Extracted usr/share/plus4-unofficial")
    simulate(parser.parse_args().payload)
