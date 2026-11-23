#!/usr/bin/env bash
set -euo pipefail

deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
code=$(base64 -w0 "$deploy_dir/agent_loop.py")

# The marker comment lets stop and start find a loop that outlived its client.
exec "$deploy_dir/compose.sh" exec -T --interactive=false --user zulip zulip \
    sh -c "umask 077; exec /home/zulip/deployments/current/.venv/bin/python -B \
    /home/zulip/deployments/current/manage.py shell -c \
    \"import base64; exec(base64.b64decode('$code')) # grow_team_agent_loop\""
