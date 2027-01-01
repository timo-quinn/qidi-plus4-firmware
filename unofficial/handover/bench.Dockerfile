FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS emulator
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends qemu-system-x86 cpio gzip && \
    apt-get download $(apt-cache depends linux-image-virtual | awk '/Depends: linux-image-[0-9]/{print $2;exit}') && \
    dpkg-deb -x linux-image-*.deb /kernel && cp /kernel/boot/vmlinuz-* /vmlinuz
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS guest
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends systemd systemd-sysv dbus python3 && apt-get clean && useradd -m mks
FROM emulator AS test
COPY --from=guest /usr/ /vm/usr/
COPY --from=guest /etc/ /vm/etc/
WORKDIR /vm
RUN ln -s usr/bin bin && ln -s usr/lib lib && ln -s usr/lib64 lib64 && ln -s usr/sbin sbin && mkdir -p usr/local/lib/plus4-handover dev proc sys run tmp var/log var/lib root home/mks && chmod 1777 tmp && touch etc/machine-id
COPY remote_agent.py handover/printing.py handover/resident.py handover/control.py handover/bench.py usr/local/lib/plus4-handover/
COPY handover/plus4-handover.service etc/systemd/system/
RUN <<'SH'
set -eu
cd etc/systemd/system
sed -i -e 's/control.py/bench.py/g' \
    -e 's|^ExecStart=.*|ExecStart=/usr/bin/python3 -IB /usr/local/lib/plus4-handover/bench.py candidate|' \
    -e 's/TimeoutStartSec=90/TimeoutStartSec=17/' -e 's/WatchdogSec=15/WatchdogSec=5/' \
    -e 's/RuntimeMaxSec=120/RuntimeMaxSec=13/' plus4-handover.service
for unit in klipper moonraker makerbase-client QIDILink-client; do
cat >"$unit.service" <<'EOF'
[Service]
ExecStart=/bin/sleep infinity
EOF
done
sed -i '/^ExecStart=/i ExecStartPre=/usr/bin/test ! -f /run/fail-screen' makerbase-client.service
cat >plus4-test.service <<'EOF'
[Unit]
After=basic.target
[Service]
Type=oneshot
TimeoutStartSec=280
StandardOutput=journal+console
ExecStart=/usr/bin/python3 -IB /usr/local/lib/plus4-handover/bench.py suite
EOF
SH
RUN --network=none <<'SH'
set -eu
find . -print0 | cpio --null -o --format=newc | gzip -1 >/tmp/initrd.gz
timeout 300 qemu-system-x86_64 -nodefaults -machine accel=tcg -cpu max -m 1600 -smp 2 -serial stdio -display none -no-reboot -nic none -kernel /vmlinuz -initrd /tmp/initrd.gz -append 'console=ttyS0 quiet rdinit=/lib/systemd/systemd plus4_test_guest=1 systemd.unit=plus4-test.service systemd.show_status=no systemd.log_level=warning panic=1' > /tmp/log 2>&1 || true
tail -80 /tmp/log
grep -q 'HANDOVER_PASS' /tmp/log
SH
