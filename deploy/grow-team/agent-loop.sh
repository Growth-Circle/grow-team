#!/usr/bin/env bash
set -euo pipefail

deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
docker_socket=${DOCKER_SOCKET:-/run/grow-team-docker/docker.sock}
poll_seconds=${DOCKER_SOCKET_POLL_SECONDS:-5}
code=$(base64 -w0 "$deploy_dir/agent_loop.py")

# The socket can be missing for a while after boot or a Docker restart. A
# unit condition would skip the start for good, so wait here and let the
# unit stay up. This says so once a minute.
polls=0
until [ -S "$docker_socket" ]; do
    if [ $((polls % 12)) -eq 0 ]; then
        echo "waiting for the Docker socket $docker_socket" >&2
    fi
    polls=$((polls + 1))
    sleep "$poll_seconds"
done

# The marker comment lets stop and start find a loop that outlived its client.
exec "$deploy_dir/compose.sh" exec -T --interactive=false --user zulip zulip \
    sh -c "umask 077; exec /home/zulip/deployments/current/.venv/bin/python -B \
    /home/zulip/deployments/current/manage.py shell -c \
    \"import base64; exec(base64.b64decode('$code')) # grow_team_agent_loop\""
