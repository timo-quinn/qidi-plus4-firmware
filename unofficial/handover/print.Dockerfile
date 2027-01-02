FROM scratch AS previous
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS builder
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates git make gcc libc6-dev gcc-arm-none-eabi binutils-arm-none-eabi \
    libnewlib-arm-none-eabi gcc-aarch64-linux-gnu libc6-dev-arm64-cross dpkg-dev \
    python3 python3-pytest python3-serial python3-greenlet python3-cffi python3-jinja2 \
    python3-can python3-numpy python3-yaml
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends python3-pil
# Host bridge only. The packaged Klippy runtime has no JWT dependency.
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv && \
    python3 -m venv --system-site-packages /bridge && \
    echo 'PyJWT==2.15.1 --hash=sha256:42d59d631f7768a1028a64c7ff581a9bf7519804daf91fc5b6c56e30eec5e193' | \
    /bridge/bin/python -m pip install --only-binary=:all: --require-hashes -r /dev/stdin
ENV PATH=/bridge/bin:$PATH
COPY --from=archive / /zip/
COPY handover/host_store.py handover/incidents.py handover/pairing.py handover/panel_more.py handover/panel_mqtt.py handover/panel_accounts.py ./unofficial/handover/
COPY handover/runout.py handover/station.py handover/colours.py handover/reload_store.py handover/feed.py handover/feed_rehearsal.py handover/accounts.py handover/accessories.py handover/box_environment.py handover/panel_files.py handover/panel_images.py handover/panel_wifi.py handover/install.py handover/provision.py handover/control.py handover/resident.py handover/candidate.py handover/printing.py handover/printctl.py handover/slicer.py handover/octoprint.py handover/box_view.py handover/job_library.py handover/cloud.py handover/updates.py handover/usb.py handover/job_history.py handover/run_log.py handover/power_loss.py handover/preferences.py handover/dashboard.py handover/peripherals.py handover/announcements.py handover/device_report.py handover/notifier.py handover/lighting.py handover/manual.py handover/print_status.py handover/bridge_rpc.py handover/camera.py handover/timelapse.py handover/reporting.py handover/mqtt_controls.py handover/mqtt_bridge.py handover/mqtt_report.py handover/studio.py handover/*.service handover/*.sh handover/rehearsal.py ./unofficial/handover/
COPY remote_agent.py ./unofficial/
RUN --network=none <<'SH'
set -eu
cd /zip
sha256sum -c SHA256SUMS
set -- $(cat SHA256SUMS)
cd /src
python3 -B -m unofficial.handover.provision --bundle /zip/$2 --sha256 $1 --out /test
cp -r /test/payload/recipe/unofficial/. /src/unofficial/
SH
USER nobody

# Optional second archive context for a two-release installation and recovery.
FROM builder AS host-store
COPY --from=previous / /previous/
RUN --network=none python3 -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from unofficial.handover.rehearsal import simulate
with TemporaryDirectory() as work:
    simulate(Path("/test/payload"), Path(work), "host-store")
PY

FROM builder AS checks
RUN --network=none python3 -B -m unofficial.handover.rehearsal /test/payload
