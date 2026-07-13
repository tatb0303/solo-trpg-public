#!/bin/sh
set -eu

mount_path="${1:-/srv/solo-trpg}"
pause_file="${TRPG_WRITE_PAUSE_FILE:-/var/lib/solo-trpg-secrets/write-paused}"
usage="$(df -P "$mount_path" | awk 'NR==2 {gsub(/%/, "", $5); print $5}')"

case "$usage" in
  ''|*[!0-9]*)
    logger -t solo-trpg-disk "unable to determine disk usage for $mount_path"
    exit 3
    ;;
esac

if [ "$usage" -ge 85 ]; then
  install -m 0644 /dev/null "$pause_file"
  logger -p user.crit -t solo-trpg-disk "disk usage is ${usage}%: stop uploads and nonessential writes until space is recovered"
  exit 2
fi
rm -f "$pause_file"
if [ "$usage" -ge 70 ]; then
  logger -p user.warning -t solo-trpg-disk "disk usage is ${usage}%: review backups and capacity"
  exit 1
fi

logger -t solo-trpg-disk "disk usage is ${usage}%"
