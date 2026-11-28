#!/usr/bin/env bash
# Install the systemd user units for this checkout and start the minute timer, the site and (optionally) the tunnel.
# Units in deploy/systemd are templates: __ROOT__ becomes this checkout, __PATH__ a PATH that finds `claude`.
# Safe to run again after `git pull`.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
units=~/.config/systemd/user
mkdir -p "$units"

claude_bin="$(command -v claude || true)"
[ -n "$claude_bin" ] || { echo "claude (Claude Code CLI) not found in PATH: install it and log in first" >&2; exit 1; }
path="$root/.venv/bin:$(dirname "$claude_bin"):/usr/local/bin:/usr/bin:/bin"
cloudflared="$(command -v cloudflared || echo /usr/local/bin/cloudflared)"

for f in "$root"/deploy/systemd/*; do
  dest="$units/$(basename "$f")"
  rm -f "$dest"  # older installs linked the units instead of copying them
  sed -e "s#__ROOT__#$root#g" -e "s#__PATH__#$path#g" -e "s#__CLOUDFLARED__#$cloudflared#g" "$f" > "$dest"
done
systemctl --user daemon-reload
systemctl --user enable --now trader-tick.timer trader-web.service
if [ -f "$root/var/cloudflared.yml" ]; then
  systemctl --user enable --now trader-tunnel.service
  systemctl --user restart trader-tunnel.service
else
  echo "var/cloudflared.yml not found: the site stays on 127.0.0.1:18090 (see README, section on the site)"
fi
systemctl --user restart trader-web.service
systemctl --user list-timers trader-tick.timer --no-pager
