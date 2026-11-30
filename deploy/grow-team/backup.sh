#!/usr/bin/env bash
set -euo pipefail
umask 077

exec 9>/run/grow-team-backup.lock
flock --nonblock 9
compose=/opt/grow-team/deploy/compose.sh
backup_root=/var/backups/grow-team
env_file=${BACKUP_ENV:-/etc/grow-team/offsite-backup.env}

# Read single settings instead of sourcing the file, which also holds the R2 secret.
env_value() {
    [ -r "$env_file" ] || return 0
    sed -En "s/^(export )?$1=//p" "$env_file" | tail -n 1 | tr -d "\"'\r"
}
recipient=${AGE_RECIPIENT:-$(env_value AGE_RECIPIENT)}
keep=${BACKUP_KEEP:-$(env_value BACKUP_KEEP)}
keep=${keep:-14}

mkdir -p "$backup_root"
backup_dir=$(mktemp -d "$backup_root/$(date -u +%Y%m%dT%H%M%SZ)-zulip.XXXXXXXX")

# The container shell expands these variables.
# shellcheck disable=SC2016
"$compose" exec -T --interactive=false --user zulip zulip sh -c \
    'set -eu
   umask 077
   staging=$(mktemp -d /tmp/grow-team-backup.XXXXXXXX)
   trap '\''rm -f -- "$staging/zulip.tar.gz"; rmdir -- "$staging"'\'' EXIT
   /home/zulip/deployments/current/manage.py backup --output="$staging/zulip.tar.gz" >&2
   cat "$staging/zulip.tar.gz"' >"$backup_dir/zulip.tar.gz.partial"
mv -- "$backup_dir/zulip.tar.gz.partial" "$backup_dir/zulip.tar.gz"
operations_paths=(
    etc/grow-team opt/grow-team/deploy
    etc/systemd/system/grow-team.service
    etc/systemd/system/grow-team.slice
    etc/systemd/system/grow-team-docker.service
    etc/systemd/system/grow-team-cloudflared.service
    etc/systemd/system/grow-team-ai-tunnel.service
    etc/systemd/system/grow-team-backup.service
    etc/systemd/system/grow-team-backup.timer
    etc/systemd/system/grow-team-agent-reconcile.service
    etc/systemd/system/grow-team-agent-reconcile.timer
    etc/systemd/system/grow-team-agent-loop.service
)
# etc/grow-team holds secrets, so with a recipient the archive is streamed
# through age and never exists on disk as plaintext.
if [ -n "$recipient" ]; then
    operations=operations.tar.gz.age
    tar -C / -czf - "${operations_paths[@]}" \
        | age --encrypt --recipient "$recipient" --output "$backup_dir/$operations.partial"
    mv -- "$backup_dir/$operations.partial" "$backup_dir/$operations"
else
    operations=operations.tar.gz
    echo "backup: warning: AGE_RECIPIENT is not set; $operations is stored unencrypted and contains /etc/grow-team/secrets." >&2
    tar -C / -czf "$backup_dir/$operations" "${operations_paths[@]}"
fi
chmod 600 "$backup_dir/zulip.tar.gz" "$backup_dir/$operations"
tar -tzf "$backup_dir/zulip.tar.gz" >"$backup_dir/files.txt"
(
    cd "$backup_dir"
    sha256sum zulip.tar.gz "$operations" >SHA256SUMS
    sha256sum --check SHA256SUMS
)

# Pruning runs last, so any earlier failure leaves every old backup in place.
# Only complete sets (SHA256SUMS is written last) named like backup_dir count.
case $keep in
    '' | *[!0-9]* | 0)
        echo "backup: warning: BACKUP_KEEP must be a positive number, got '$keep'; not pruning old backups." >&2
        keep=
        ;;
esac
if [ -n "$keep" ]; then
    mapfile -t previous < <(
        for candidate in "$backup_root"/*-zulip.*; do
            [ "$candidate" != "$backup_dir" ] || continue
            [ -d "$candidate" ] && [ ! -L "$candidate" ] && [ -f "$candidate/SHA256SUMS" ] || continue
            [[ $(basename "$candidate") =~ ^[0-9]{8}T[0-9]{6}Z-zulip\.[A-Za-z0-9]{8}$ ]] || continue
            printf '%s\n' "$candidate"
        done | sort
    )
    keep=$((10#$keep))
    excess=$((${#previous[@]} - (keep - 1)))
    for ((i = 0; i < excess; i++)); do
        echo "backup: pruning ${previous[i]}" >&2
        rm -rf -- "${previous[i]}"
    done
fi
printf 'Backup: %s\n' "$backup_dir"
