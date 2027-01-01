# Intercept the first serial connect inside an isolated ARM64 user-mode emulator.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS build
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates qemu-user
RUN apt-get update && apt-get install -y --no-install-recommends python3
WORKDIR /src
COPY unofficial/remote_agent.py unofficial/
COPY unofficial/handover/*.py unofficial/handover/*.service unofficial/handover/*.sh unofficial/handover/
COPY --from=archive / /zip/
ARG PRINT_MODE=0
RUN --network=none <<'SH'
set -eu
cd /zip
sha256sum -c SHA256SUMS
set -- $(cat SHA256SUMS)
cd /src
python3 -B -m unofficial.handover.provision --bundle /zip/$2 --sha256 $1 --out /usr/local/lib/plus4-handover
mkdir -p /etc/systemd/system
cp /usr/local/lib/plus4-handover/plus4-handover.service /etc/systemd/system/
python3 -IB - "$1" <<'PY'
import sys
sys.path.insert(0, "/usr/local/lib/plus4-handover")
import control
control.verify_release(sys.argv[1])
# The optional bridge uses the operating system Python, outside Klippy.
import slicer, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as tmp:
    assert not slicer.Library(Path(tmp)).items(False)
PY
mkdir -p /run/plus4-diagnostics /run/plus4-recovery
chown nobody /run/plus4-diagnostics
install -d -m 0700 -o nobody /var/lib/plus4-box
echo '{"box":"/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SYNTHETIC-if00"}' > /run/plus4-recovery/device
if [ "$PRINT_MODE" = 1 ]; then
    echo 1234567890abcdef1234567890abcdef >/etc/machine-id
    PYTHONPATH=/usr/local/lib/plus4-handover/payload/recipe python3 -B - "$1" <<'PY'
import json, sys
from pathlib import Path
from unofficial import printer
from unofficial.handover import printing
root=Path("/usr/local/lib/plus4-handover")
device=Path("/run/plus4-recovery/device")
req=json.loads(device.read_bytes())
profile=Path("/tmp/fixture")
printer.render(profile,stage="commission",part_fan="stock",x_offset=0,y_offset=0,z_offset=1,
               calibration={"extruder":{"pid_kp":10,"pid_ki":1,"pid_kd":20},"heater_bed":{"pid_kp":30,"pid_ki":2,"pid_kd":40}})
machine=Path("/etc/machine-id").read_text().strip()
lanes={s:dict(machine=machine,box=req["box"],slot=s,invert_dir=False,rotation_distance=13.6,step_mm=0.25,
       path_max_mm=1,total_max_mm=2,gap_mm=0.5,trace_sha256="a"*64) for s in ("slot0","slot1","slot2","slot3")}
service=dict(entry=[10,10],approach=[12,10],cut=[13,10],chute=[10,15],brush_start=[11,15],
             brush_end=[14,15],z=1,purge_mm=1,wipes=2,clearance=[9,9,16,16])
printing.provision(root,profile,sys.argv[1],machine,req["box"],panel="2.1.3",slot="slot0",
    colours=dict(tools={"T0":"slot0","T1":"slot1"},lanes=lanes,service=service,hotend=205,park_mm=0.25,automatic=dict(release_mm=0.5,engage_mm=0.5,spares={"T1":["slot2","slot3"]},motion_distance=10,purge_by_tool_mm={"T0":{"T1":2}},
        materials={"T0":dict(filament_id="PLA01",hotend=205,min_temp=190,max_temp=220,purge_mm=1),
                   "T1":dict(filament_id="PLA02",hotend=215,min_temp=200,max_temp=230,purge_mm=1.5)},
        standalone=dict(area=[8,8,25,25],travel_z=4),
        transit=dict(area=[8,8,25,25],travel_z=4),end_unload=dict(area=[8,8,25,25],travel_z=4),
        runout=dict(area=[8,8,25,25],travel_z=4,path_max_mm=1,tail_min_mm=0.5,tail_max_mm=1.5))))
req.update(sha256=sys.argv[1],profile=printing.digest((root/printing.MANIFEST).read_bytes()))
device.write_text(json.dumps(req))
PY
fi
SH
USER nobody
WORKDIR /run/plus4-diagnostics
RUN --network=none <<'SH'
set -eu
base=/usr/local/lib/plus4-handover
cd "$base/payload"
export HOME=/run/plus4-diagnostics NOTIFY_SOCKET=/nonexistent PYTHONHOME=$PWD/runtime/usr
export PYTHONPATH=$PYTHONHOME/lib/python3/dist-packages:$PWD/recipe:$PWD/host/klipper/klippy
libs=$PYTHONHOME/lib/aarch64-linux-gnu
timeout 320 qemu-aarch64 -L "$PWD/runtime" "$libs/ld-linux-aarch64.so.1" --library-path "$libs:$libs/blas:$libs/lapack" "$PYTHONHOME/bin/python3.12" -s -B -S -P - <<'PY'
import sys,os,runpy,faulthandler
from pathlib import Path
faulthandler.dump_traceback_later(115,repeat=True)
import klippy,serialhdl
# A configuration error leaves Klippy serving its error state forever.
# Surface the cause instead of waiting for the transport timeout.
original_state = klippy.Printer._set_state
def report_state(self, message):
    original_state(self, message)
    detail, state = self.get_state_message()
    if state in ("error", "shutdown"):
        print("ARM64 startup failed", detail, flush=True)
        os._exit(1)
klippy.Printer._set_state = report_state
def stop(self,port,baud,*args):
    assert port in ("/dev/ttyS0","/dev/ttyS2","/dev/serial/by-id/usb-Klipper_QIDI_BOX_V1_1.1.1_SYNTHETIC-if00")
    if port.startswith("/dev/ttyS"):
        assert baud == 500000
    assert "extras.plus4_handover" in sys.modules
    if os.environ.get("PRINT_MODE")=="1":
        assert "extras.plus4_job" in sys.modules
        assert {"extras.plus4_box_guard","extras.plus4_panel","accessories","print_status","run_log","feed","extras.manual_stepper","colours","station","reload_store","extras.plus4_tools"} <= sys.modules.keys()
        import unofficial.screen.session, serial
        assert Path("/run/plus4-diagnostics/klippy.sock").is_socket()
        print("Commissioned ARM64 job module and socket active",flush=True)
    print("Reached retained transport in packaged ARM64 Klippy",port,baud,flush=True)
    Path("/run/plus4-diagnostics/intercepted").touch()
    os._exit(0)
serialhdl.SerialReader.connect_uart=stop
runpy.run_path("/usr/local/lib/plus4-handover/candidate.py",run_name="__main__")
raise RuntimeError("missing transport")
PY
test -f /run/plus4-diagnostics/intercepted
SH
