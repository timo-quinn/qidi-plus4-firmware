#!/bin/sh
# initramfs-tools local-premount. A missing witness means stock-only.
case "$1" in prereqs) exit 0 ;; esac
umask 077
rm -f /run/plus4-premount
[ -b "$ROOT" ] || exit 0
header=$(LC_ALL=C dumpe2fs -h "$ROOT" 2>/dev/null) || exit 0
features=$(printf '%s\n' "$header" | grep '^Filesystem features:') || exit 0
case " $features " in *" needs_recovery "*|*" orphan_present "*) exit 0 ;; esac
case " $features " in *" has_journal "*) ;; *) exit 0 ;; esac
case " $features " in *" extents "*|*" extent "*) ;; *) exit 0 ;; esac
printf '%s\n' "$header" | grep -Eq '^Filesystem state: +clean$' || exit 0
id=$(cat /proc/sys/kernel/random/boot_id) || exit 0
dev=$(stat -Lc '%t:%T' "$ROOT") || exit 0
printf '%s %s\n' "$id" "$dev" > /run/plus4-premount || exit 0
