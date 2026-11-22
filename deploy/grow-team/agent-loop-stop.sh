#!/usr/bin/env bash
set -euo pipefail

deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

# The bracket keeps pkill from matching its own shell.
"$deploy_dir/compose.sh" exec -T --interactive=false zulip \
    pkill -TERM -f '[g]row_team_agent_loop' || true
