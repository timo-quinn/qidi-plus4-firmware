# Use the verified release directory as the build context. No host binfmt changes.
# docker buildx build --platform linux/amd64 -f unofficial/arm64.Dockerfile \
#   --output type=cacheonly artifacts/unofficial/0.1.0-alpha.10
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
print("Passed ARM64 Python",sys.version,"CoreXY, Z, extruder, job checks, Box observation profile and passive screen")
PY
