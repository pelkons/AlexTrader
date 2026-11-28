#!/usr/bin/env bash
# Creates the Hermes profile "trader-analyst": an isolated analyst for this project.
# Isolation is the point: the terminal and files live in a fresh Docker container that mounts only the run
# folder (no network, no database, no code); market facts and the dry-run check arrive through the
# trader-tools MCP server (deploy/hermes/trader_tools.py). Put the API key in the profile's .env yourself:
#   echo 'ANTHROPIC_API_KEY=...' >> ~/.hermes/profiles/trader-analyst/.env
set -euo pipefail
HERMES=${HERMES:-$HOME/.local/bin/hermes}
PROFILE=${PROFILE:-trader-analyst}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
HOME_DIR=$HOME/.hermes/profiles/$PROFILE

"$HERMES" profile list 2>/dev/null | grep -qw "$PROFILE" || "$HERMES" profile create "$PROFILE" --no-alias --no-skills \
  --description "Trader analyst (isolated; runs from the trader scheduler)"

"$ROOT/.venv/bin/python" - "$HOME_DIR/config.yaml" "$ROOT" <<'PY'
import sys, yaml
path, root = sys.argv[1], sys.argv[2]
cfg = yaml.safe_load(open(path)) or {}
cfg["model"] = {"default": "claude-opus-5-5", "provider": "anthropic"}
cfg.setdefault("agent", {}).update(max_turns=150, reasoning_effort="high")
cfg["terminal"] = {
    **(cfg.get("terminal") or {}),
    "backend": "docker", "cwd": "/workspace", "docker_mount_cwd_to_workspace": True,
    "container_persistent": False, "docker_volumes": [], "docker_extra_args": ["--network", "none"],
    "docker_run_as_host_user": True, "timeout": 300,
}
cfg["approvals"] = {"mode": "off"}
cfg["mcp_servers"] = {"trader-tools": {
    "command": f"{__import__('os').path.expanduser('~')}/.hermes/hermes-agent/venv/bin/python",
    "args": [f"{root}/deploy/hermes/trader_tools.py"], "enabled": True}}
yaml.safe_dump(cfg, open(path, "w"), allow_unicode=True, sort_keys=False)
print("wrote", path)
PY
touch "$HOME_DIR/.env" && chmod 600 "$HOME_DIR/.env"
echo "Profile $PROFILE ready. Add ANTHROPIC_API_KEY to $HOME_DIR/.env, then: TRADER_AGENT=hermes trader analyst ..."
