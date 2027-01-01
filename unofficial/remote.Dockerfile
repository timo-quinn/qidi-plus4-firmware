# Build locally from a verified Plus4 release. See REMOTE.md.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS build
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

RUN apt-get -c /tmp/arm.conf download python3-greenlet python3-serial python3-jinja2 python3-markupsafe libstdc++6 python3-numpy libblas3 liblapack3 libgfortran5 python3-yaml libyaml-0-2 python3-six && \
    for f in *.deb; do dpkg-deb -x "$f" /arm || exit 1; done
RUN apt-get update && apt-get install -y --no-install-recommends python3
COPY plus4-unofficial-*-arm64.deb manifest.json SHA256SUMS /package/
WORKDIR /package
RUN --network=none sha256sum -c SHA256SUMS && dpkg-deb -x plus4-unofficial-*-arm64.deb /stack
WORKDIR /stack/usr/share/plus4-unofficial
RUN --network=none PYTHONPATH=recipe python3 -B -m unofficial.remote_bundle
# Run only extracted code with the extracted dynamic loader and no network.
RUN --network=none <<'SH'
set -eu
cd /tmp/.plus4-unofficial/0.*
export PYTHONHOME=$PWD/runtime/usr
export PYTHONPATH=$PYTHONHOME/lib/python3/dist-packages:$PWD/recipe:$PWD/host/klipper/klippy
libs=$PYTHONHOME/lib/aarch64-linux-gnu
timeout 360 qemu-aarch64 -L "$PWD/runtime" "$libs/ld-linux-aarch64.so.1" \
    --library-path "$libs:$libs/blas:$libs/lapack" "$PYTHONHOME/bin/python3.12" -B -S - <<'PY'
from pathlib import Path
import chelper
chelper.get_ffi()
print('Loaded staged ARM64 helper', flush=True)
import extras.beacon, greenlet, jinja2, numpy, serial
from unofficial.stack import prepare, verify
dest=Path("/tmp/diagnostics")
prepare(dest, devices=["/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SAMPLE-if00"],
        retained_box=True, environment=True, probe="beacon")
assert verify(dest)["retained_box"]
print("Passed staged ARM64 host and retained Box diagnostics")
PY
export TRIAL_HOME="$PYTHONHOME" TRIAL_PATH="$PYTHONPATH"
unset PYTHONHOME PYTHONPATH
python3 - qemu-aarch64 -L "$PWD/runtime" "$libs/ld-linux-aarch64.so.1" \
    --library-path "$libs:$libs/blas:$libs/lapack" "$TRIAL_HOME/bin/python3.12" -s -B -S -P <<'PY'
import os, socket, subprocess, sys, tempfile, time
from pathlib import Path
with tempfile.TemporaryDirectory() as work:
    root=Path(work)
    address=str(root/"notify")
    with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
        sock.bind(address)
        sock.settimeout(1)
        env=dict(os.environ,PYTHONHOME=os.environ["TRIAL_HOME"], PYTHONPATH=os.environ["TRIAL_PATH"],NOTIFY_SOCKET=address,RUNTIME_DIRECTORY=work)
        # Docker provides an isolated /dev. Use a distinct synthetic parent device number.
        with subprocess.Popen([*sys.argv[1:], "recipe/unofficial/trial.py","-1"],env=env) as process:
            try:
                deadline=time.monotonic()+320
                while True:
                    if process.poll() is not None or time.monotonic()>deadline:
                        raise RuntimeError("Trial exited or stalled before readiness")
                    try:
                        assert sock.recv(512)==b"READY=1"
                        break
                    except socket.timeout:
                        continue
                time.sleep(1)
                assert process.poll() is None
                assert all((root/("packets"+suffix)).is_file() for suffix in ("","-U_1","-mcu_box1"))
                print("Klippy trial notified readiness with all three file transports")
            finally:
                process.kill()
PY
SH

FROM scratch
COPY --from=build /out/ /
