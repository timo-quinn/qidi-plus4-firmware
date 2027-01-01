#!/bin/sh
# Build-time initramfs-tools hook. Installed separately by a bench administrator.
set -e
verbose=${verbose:-n}
case "${1:-}" in prereqs) exit 0 ;; esac
. /usr/share/initramfs-tools/hook-functions
copy_exec /sbin/dumpe2fs /sbin/dumpe2fs
copy_exec /usr/bin/stat /usr/bin/stat
copy_exec /bin/grep /bin/grep
