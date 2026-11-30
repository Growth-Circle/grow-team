#!/usr/bin/env bash
# Keep the shared disk from filling up, and tell the owners when a unit fails.
# Usage: disk-guard.sh trim-go-cache | check | unit-failed UNIT
set -euo pipefail

deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
go_cache=${GO_CACHE_DIR:-/home/hermesadmin/.cache/go-build}
state_dir=${DISK_GUARD_STATE_DIR:-/var/lib/grow-team}
alert_percent=${DISK_ALERT_PERCENT:-80}
# One DM per window while the disk stays full, so owners are not paged hourly.
alert_every_seconds=$((12 * 3600))
# A unit that fails in a loop would otherwise page the owners every few minutes.
unit_failed_every_seconds=3600

trim_go_cache() {
    [ -d "$go_cache" ] || exit 0
    # Other tenants build with this cache at any time. A running build touches
    # the entries it uses, so anything untouched for a day is safe to drop;
    # `go clean -cache` would break builds in progress.
    find "$go_cache" -type f -name '*-[ad]' -mtime +1 -delete
    du -sh "$go_cache"
}

used_percent() {
    df --output=pcent / | tail -1 | tr -dc 0-9
}

dm_owners() {
    "$deploy_dir/compose.sh" exec -T --interactive=false --user zulip \
        --env GUARD_ALERT_TEXT="$1" \
        zulip /home/zulip/deployments/current/manage.py shell -c '
import os
from django.conf import settings
from zerver.actions.message_send import internal_send_private_message
from zerver.models import Realm, UserProfile
from zerver.models.users import get_system_bot

for realm in Realm.objects.filter(deactivated=False).exclude(string_id=settings.SYSTEM_BOT_REALM):
    bot = get_system_bot(settings.NOTIFICATION_BOT, realm.id)
    for owner in UserProfile.objects.filter(
        realm=realm, role=UserProfile.ROLE_REALM_OWNER, is_active=True, is_bot=False
    ):
        internal_send_private_message(bot, owner, os.environ["GUARD_ALERT_TEXT"])
'
}

check() {
    local used last now
    used=$(used_percent)
    echo "disk used: ${used}%"
    [ "$used" -ge "$alert_percent" ] || exit 0

    mkdir -p "$state_dir"
    now=$(date +%s)
    last=$(cat "$state_dir/disk-alert.last" 2>/dev/null || echo 0)
    if [ $((now - last)) -lt "$alert_every_seconds" ]; then
        echo "alert already sent at $(date -d "@$last" -Is)"
        exit 0
    fi

    local avail
    avail=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
    dm_owners "Disk $(hostname) terpakai ${used}% (sisa ${avail} GB). Deploy berhenti otomatis di bawah 20 GB. Cek \`sudo du -xh -d1 / | sort -h\`."
    echo "$now" >"$state_dir/disk-alert.last"
}

unit_failed() {
    local unit=$1 marker last now
    if ! [[ $unit =~ ^[A-Za-z0-9:_.@-]+$ ]]; then
        echo "Usage: $0 unit-failed UNIT" >&2
        exit 2
    fi

    mkdir -p "$state_dir"
    marker="$state_dir/unit-failed-$unit.last"
    now=$(date +%s)
    last=$(cat "$marker" 2>/dev/null || echo 0)
    if [ $((now - last)) -lt "$unit_failed_every_seconds" ]; then
        echo "alert for $unit already sent at $(date -d "@$last" -Is)"
        exit 0
    fi

    dm_owners "Unit $unit di $(hostname) gagal dan systemd berhenti menjalankannya. Cek \`journalctl -u $unit -n 100\`, lalu \`sudo systemctl reset-failed $unit && sudo systemctl start $unit\`."
    echo "$now" >"$marker"
}

case ${1:-} in
    trim-go-cache) trim_go_cache ;;
    check) check ;;
    unit-failed) unit_failed "${2:-}" ;;
    *)
        echo "Usage: $0 trim-go-cache | check | unit-failed UNIT" >&2
        exit 2
        ;;
esac
