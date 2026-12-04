#!/usr/bin/env bash
# Install a loopback-only dashboard service on a systemd server.
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${DASHBOARD_PORT:-8765}"
[[ "$PORT" =~ ^[0-9]+$ ]] && ((PORT >= 1024 && PORT <= 65535)) || { echo "Invalid DASHBOARD_PORT" >&2; exit 1; }
[[ "$APP_DIR" != *$'\n'* && "$APP_DIR" != *' '* ]] || { echo "APP_DIR must not contain spaces or newlines" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo or as root" >&2; exit 1; }
[ -x "$APP_DIR/.venv/bin/python" ] || { echo "Missing $APP_DIR/.venv/bin/python" >&2; exit 1; }
cd "$APP_DIR"
.venv/bin/python -m nba_data.dashboard
cat > /etc/systemd/system/nba-dashboard.service <<EOF
[Unit]
Description=NBA static dashboard
After=network.target
[Service]
Type=simple
WorkingDirectory=$APP_DIR/dashboard
ExecStart=$APP_DIR/.venv/bin/python -m http.server $PORT --bind 127.0.0.1
Restart=on-failure
NoNewPrivileges=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now nba-dashboard.service
systemctl restart nba-dashboard.service
systemctl is-active --quiet nba-dashboard.service
printf 'Dashboard listening on 127.0.0.1:%s\n' "$PORT"
