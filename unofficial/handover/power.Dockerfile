FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS emulator
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends qemu-system-x86 cpio gzip && \
    apt-get download $(apt-cache depends linux-image-virtual | awk '/Depends: linux-image-[0-9]/{print $2;exit}') && \
    dpkg-deb -x linux-image-*.deb /kernel && cp /kernel/boot/vmlinuz-* /vmlinuz
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS guest
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends systemd systemd-sysv dbus python3 mount e2fsprogs && apt-get clean && useradd -m mks
FROM emulator AS test
COPY --from=guest /usr/ /vm/usr/
COPY --from=guest /etc/ /vm/etc/
WORKDIR /vm
RUN ln -s usr/bin bin && ln -s usr/lib lib && ln -s usr/lib64 lib64 && ln -s usr/sbin sbin && mkdir -p usr/local/lib/plus4-handover dev proc sys run tmp var/log var/lib root home/mks && chmod 1777 tmp && touch etc/machine-id
RUN apt-get update && apt-get install -y --no-install-recommends e2fsprogs
COPY remote_agent.py handover/reload_store.py handover/run_log.py handover/printing.py handover/resident.py handover/control.py handover/bench.py handover/power.py handover/premount.sh usr/local/lib/plus4-handover/
COPY handover/*.service etc/systemd/system/
RUN <<'SH'
set -eu
cd etc/systemd/system
mkdir -p multi-user.target.wants
ln -s /dev/null QIDILink-client.service
for unit in klipper moonraker makerbase-client; do
    printf '[Service]\nExecStart=/bin/sleep infinity\n[Install]\nWantedBy=multi-user.target\n' > "$unit.service"
    ln -s "../$unit.service" multi-user.target.wants/
done
sed -i -e 's/control.py/bench.py/g' \
    -e 's|^ExecStart=/usr/local.*|ExecStart=/usr/bin/python3 -IB /usr/local/lib/plus4-handover/bench.py candidate|' \
    -e '/^After=/a After=fixture-disk.service' plus4-*.service
cp plus4-*.service /vm/usr/local/lib/plus4-handover/
cat >fixture-disk.service <<'EOF'
[Service]
Type=oneshot
RemainAfterExit=yes
Environment=ROOT=/dev/vda
ExecStart=/bin/sh /usr/local/lib/plus4-handover/premount.sh
ExecStart=/bin/mount /dev/vda /var/lib
ExecStart=/bin/mkdir -p -m 0700 /var/lib/plus4-handover
ExecStop=/usr/bin/python3 -IB /usr/local/lib/plus4-handover/power.py unmount
StandardOutput=journal+console
EOF
cat >power-test.service <<'EOF'
[Unit]
After=plus4-boot.service
[Service]
Type=oneshot
StandardOutput=journal+console
ExecStart=/usr/bin/python3 -IB /usr/local/lib/plus4-handover/power.py
EOF
for name in fixture-disk plus4-boot power-test; do ln -s "../$name.service" multi-user.target.wants/; done
SH
ARG PRINT_MODE=0
RUN --network=none <<'SH'
set -eu
find . -print0 | cpio --null -o --format=newc | gzip -1 >/tmp/initrd.gz
truncate -s 48M /tmp/disk
mkfs.ext4 -q /tmp/disk
for stage in activate resume dirty late dirty revoke; do
    if [ "$stage" = late ] || [ "$stage" = revoke ]; then cp /tmp/clean /tmp/disk; fi
    log="/tmp/$stage.log"
    echo "Starting guest $stage"
    qemu-system-x86_64 -nodefaults -machine accel=tcg -cpu max -m 1600 -smp 2 -serial stdio -display none -no-reboot -nic none -drive file=/tmp/disk,format=raw,if=virtio,cache=writethrough -kernel /vmlinuz -initrd /tmp/initrd.gz -append "console=ttyS0 quiet rdinit=/lib/systemd/systemd plus4_test_guest=1 systemd.unit=multi-user.target systemd.show_status=no systemd.log_level=warning scenario=$stage printmode=$PRINT_MODE panic=1" > "$log" 2>&1 &
    guest=$!
    for i in $(seq 1 130); do
        kill -0 "$guest" 2>/dev/null || break
        if { [ "$stage" = resume ] || [ "$stage" = late ]; } && grep -q "POWER_PASS $stage" "$log"; then
            kill -KILL "$guest"
            break
        fi
        sleep 1
    done
    if kill -0 "$guest" 2>/dev/null; then kill -KILL "$guest" || true; fi
    wait "$guest" || true
    tail -65 "$log"
    grep -q "POWER_PASS $stage" "$log"
    if [ "$stage" = activate ]; then cp /tmp/disk /tmp/clean; fi
done
SH
