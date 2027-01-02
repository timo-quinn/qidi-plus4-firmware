#!/bin/sh
# Armbian calls local-premount before local_device_setup resolves root=UUID=.
# Resolve only for the Plus4 check, without changing the system's mount target.
case "${1:-}" in prereqs) echo plus4-proof; exit 0 ;; esac
case "$ROOT" in UUID=?*) ;; *) exit 0 ;; esac
[ ! -e /run/plus4-premount ] || exit 0
. /scripts/functions
wait_for_udev 10 || exit 0
device=$(resolve_device "$ROOT") || exit 0
[ -b "$device" ] || exit 0
ROOT="$device" /scripts/local-premount/plus4-proof
exit 0
