#!/usr/bin/env bash
# Install or uninstall the systemd --user timer for aiswarm-quota.
set -euo pipefail

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE="$UNIT_DIR/aiswarm-quota.service"
TIMER="$UNIT_DIR/aiswarm-quota.timer"

if [ "${1:-install}" = "uninstall" ]; then
  systemctl --user disable --now aiswarm-quota.timer 2>/dev/null || true
  rm -f "$SERVICE" "$TIMER"
  systemctl --user daemon-reload
  echo "Uninstalled aiswarm-quota.timer"
  exit 0
fi

BIN="$(command -v aiswarm-quota || true)"
if [ -z "$BIN" ]; then
  echo "aiswarm-quota not on PATH; run 'make install-aiswarm' first." >&2
  exit 1
fi

INTERVAL="${QUOTA_INTERVAL:-30min}"
PROVIDERS_ARG=""
if [ -n "${QUOTA_PROVIDERS:-}" ]; then
  PROVIDERS_ARG=" --providers $QUOTA_PROVIDERS"
fi
DB_ARG=""
if [ -n "${AISWARM_QUOTA_DB:-}" ]; then
  DB_ARG=" --db $AISWARM_QUOTA_DB"
fi

mkdir -p "$UNIT_DIR"

cat > "$SERVICE" <<EOF
[Unit]
Description=Sample AI provider quotas into aiswarm history DB

[Service]
Type=oneshot
Environment=PATH=$PATH
ExecStart=$BIN sample$PROVIDERS_ARG$DB_ARG
EOF

cat > "$TIMER" <<EOF
[Unit]
Description=Periodic AI provider quota sampling ($INTERVAL)

[Timer]
OnBootSec=1min
OnUnitActiveSec=$INTERVAL
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now aiswarm-quota.timer
systemctl --user status aiswarm-quota.timer --no-pager || true
