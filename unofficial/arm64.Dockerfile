# Use the verified release directory as the build context. No host binfmt changes.
# docker buildx build --platform linux/amd64 -f unofficial/arm64.Dockerfile \
#   --output type=cacheonly artifacts/unofficial/0.1.0-alpha.17
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates qemu-user
WORKDIR /packages
RUN printf '%s\n' 'deb [arch=arm64] https://ports.ubuntu.com/ubuntu-ports noble main universe' \
        >/tmp/arm64.list && \
    printf '%s\n' 'APT::Architecture "arm64";' 'Dir::Etc::sourcelist "/tmp/arm64.list";' \
        'Dir::Etc::sourceparts "-";' >/tmp/arm.conf && \
    apt-get -c /tmp/arm.conf update && \
    apt-get -c /tmp/arm.conf download libc6 libgcc-s1 libexpat1 zlib1g libffi8 libssl3t64 \
        libbz2-1.0 liblzma5 python3.12-minimal libpython3.12-minimal libpython3.12-stdlib \
        python3-cffi python3-cffi-backend python3-pycparser python3-ply && \
    for f in *.deb; do dpkg-deb -x "$f" /arm || exit 1; done
COPY plus4-unofficial-*-arm64.deb manifest.json SHA256SUMS /package/
WORKDIR /package
RUN --network=none sha256sum -c SHA256SUMS && dpkg-deb -x plus4-unofficial-*-arm64.deb /stack
WORKDIR /stack/usr/share/plus4-unofficial
ENV PYTHONHOME=/arm/usr PYTHONPATH=/arm/usr/lib/python3/dist-packages:recipe:host/klipper/klippy
RUN --network=none qemu-aarch64 /arm/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1 --library-path /arm/usr/lib/aarch64-linux-gnu /arm/usr/bin/python3.12 -B -S - <<'PY'
import sys, sysconfig
from pathlib import Path
import chelper
from unofficial import printer
from unofficial.printer.job import JobSchedule
from unofficial.box.dryer import Dryer
from unofficial.box.plus4_fm17550 import _crc_a
from unofficial.printer.service import ServicePath
from unofficial.screen.session import replay
from unofficial.__main__ import check_job
from unofficial.stack import prepare, verify
from unofficial.screen import render
assert sysconfig.get_config_var("MULTIARCH") == "aarch64-linux-gnu"
ffi,lib = chelper.get_ffi()
for axis,expect in ((b"+", 41.), (b"-", 17.)):
    stepper=ffi.gc(lib.corexy_stepper_alloc(axis),lib.free)
    assert lib.itersolve_calc_position_from_coord(stepper,29.,12.,3.)==expect
z=ffi.gc(lib.cartesian_stepper_alloc(b"z"),lib.free)
assert lib.itersolve_calc_position_from_coord(z,29.,12.,3.)==3.
drive=ffi.gc(lib.extruder_stepper_alloc(),lib.extruder_stepper_free)
assert drive!=ffi.NULL
out=Path("/tmp/diagnostics")
prepare(out,devices=["/dev/serial/by-id/usb-Klipper_stm32f401xc_TEST-if00"],environment=True,air_test=True)
assert verify(out)["air_test"]
tags = Path("/tmp/tags")
prepare(tags,devices=["/dev/serial/by-id/usb-Klipper_stm32f401xc_TEST-if00"],reader_probe=True,stationary_tags=True)
assert verify(tags)["stationary_tags"] and _crc_a(b"\x30\x04") == b"\x26\xee"
assert not Dryer(1,35,20).power_lost()["heat"]
route=ServicePath({"entry":[1,1],"approach":[1,2],"cut":[1,3],"chute":[2,3],
                   "brush_start":[3,4],"brush_end":[2,4],"z":1,"purge_mm":1,"wipes":1,
                   "clearance":[0,0,5,5]})
assert route.report()["cut_travel_mm"]==4
profile = Path("/tmp/commission")
pid = {"pid_kp": 10, "pid_ki": 1, "pid_kd": 20}
printer.render(profile, stage="commission", part_fan="stock", x_offset=0, y_offset=0,
               z_offset=1, calibration={"extruder": pid, "heater_bed": pid})
stack = Path("/tmp/observing")
prepare(stack, commission_from=profile, operations=True, runout_guard=True, observe_motion=True,
        devices=["/dev/serial/by-id/usb-Klipper_stm32f401xc_TEST-if00"])
assert verify(stack)["observe_motion"]
job = Path("/tmp/test.gcode")
job.write_bytes(b"M106 P2 S128\nM141 S25\n")
assert check_job(stack,job)["issues"][0]["line"] == 2
status = {"extruder": {"temperature":22,"target":0}, "heater_bed": {"temperature":23,"target":0},
          "temperature_sensor chamber_probe": {"temperature":24}, "fan": {"speed":0},
          "fan_generic auxiliary_cooling_fan": {"speed":0},
          "fan_generic chamber_circulation_fan": {"speed":0}}
assert len(render(status,3,panel="2.1.3")) == 3
frames = render(status,35,panel="2.1.3")
assert len(frames) == 9 and b"n5.val=0\xff\xff\xff" in frames
status.update(webhooks={"state":"ready"},print_stats={"state":"standby"},
              virtual_sdcard={"is_active":False},pause_resume={"is_paused":False})
cycle={"events_hex":"88 ff ff ff","reply_hex":"66 03 ff ff ff","now":1,
       "result":{"eventtime":1,"status":status}}
assert next(replay([cycle],"2.1.3",host_ui="2.1.3",initialize=True))["initialized"]
status.update(plus4_panel={"profile":"2.1.3","instance":"a"*32,"job":0})
status["heater_bed"]["target"] = 60
def sample(t, event="", destination=""):
    return {"events_hex":event,"reply_hex":"66 03 ff ff ff" if t < 3 else "66 23 ff ff ff",
            "navigation_hex":destination,"now":t,"result":{"eventtime":t,"status":status}}
records=[sample(1),sample(2,"65 03 22 01 ff ff ff","66 23 ff ff ff"),
         sample(3,"71 23 01 00 00 ff ff ff"),sample(5,"71 23 01 01 00 ff ff ff")]
steps=list(replay(records,"2.1.3",host_ui="2.1.3",controls=True))
assert [s["action"] for s in steps] == [None,None,"bed.target",None]
active = dict(status, print_stats={"state":"printing","filename":"sample.gcode"},
              virtual_sdcard={"is_active":True,"progress":0.6},
              plus4_panel=dict(status["plus4_panel"],job=1),
              plus4_job={"checked":True,"ok":True,"slicer_remaining_minutes":75})
start=sample(2,destination="66 11 ff ff ff")
start["result"]["status"]=active
steps=list(replay([sample(1),start],"2.1.3",host_ui="2.1.3",controls=True))
assert steps[1]["page"] == 17 and steps[1]["action"] is None
assert b't1.txt="1h15m"\xff\xff\xff' in render(active,17,panel="2.1.3")
schedule = JobSchedule()
assert printer.inspect_job(["T0\n","M600\n","T0\n"], {"T0":"slot0"}, schedule=schedule)["ok"]
assert schedule.upcoming(3) == [(8,"M600",2),(11,"T0",3)]
active["gcode_macro M600"] = {"pending":False}
active["plus4_job"]["next_change"] = {"command":"M600","slot":None,"line":2}
assert b't5.txt="Next M600 - sample.gcode"\xff\xff\xff' in render(active,17,panel="2.1.3")
paused=dict(active,print_stats={"state":"paused"},virtual_sdcard={"is_active":False},
            pause_resume={"is_paused":True},
            plus4_tools={"mapping":{"T0":"slot0","T1":"slot1"},"active_tool":None,
                         "source_slot":"slot0","pending_tool":"T1","pending_slot":"slot1","change_stage":"confirm"},
            plus4_box_guard={"state":"runout","latched":True,"slot":None,"reason":"path"})
paused["gcode_macro M600"]={"pending":True}
paused["filament_switch_sensor filament"]={"enabled":True,"filament_detected":True}
paused["plus4_box box1"]={"online":True,"path_occupied":True,"present":[False,True,False,False]}
assert b't5.txt="Verify T1 Box 1B - Arm slot1"\xff\xff\xff' in render(paused,17,panel="2.1.3")
print("Passed ARM64 Python",sys.version,"CoreXY, Z, extruder, job checks, service path, Box observation, tags, dryer, screen startup, job navigation, M73, change forecast, manual transfer and idle heater-off replay")
PY
