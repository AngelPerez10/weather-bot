#!/usr/bin/env bash
set -euo pipefail

exec 9>/run/lock/certainty-snipe-bot-deploy.lock
if ! flock -n 9; then
  echo "Another certainty-snipe deployment is already running." >&2
  exit 1
fi

APP_DIR=/opt/certainty-snipe-bot
ENV_FILE=/etc/certainty-snipe-bot.env
STATE_DIR=/var/lib/certainty-snipe-bot
LOG_DIR=/var/log/certainty-snipe-bot
ARCHIVE=/tmp/certainty-snipe-bot.tar.gz
STAGE=/opt/certainty-snipe-bot.stage
BACKUP=/opt/certainty-snipe-bot.previous

if [[ ${EUID} -ne 0 ]]; then
  echo "Run this installer as root." >&2
  exit 1
fi

if [[ ! -f ${ARCHIVE} ]]; then
  echo "Missing ${ARCHIVE}." >&2
  exit 1
fi

apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv

id -u snipebot >/dev/null 2>&1 || useradd --system --home-dir "${STATE_DIR}" --shell /usr/sbin/nologin snipebot
install -d -o snipebot -g snipebot -m 0750 "${STATE_DIR}" "${LOG_DIR}"

rm -rf "${STAGE}"
install -d -m 0755 "${STAGE}"
tar -xzf "${ARCHIVE}" -C "${STAGE}"

python3 -m venv "${STAGE}/venv"
"${STAGE}/venv/bin/pip" install -q --upgrade pip
"${STAGE}/venv/bin/pip" install -q "${STAGE}/backend[dev]"
"${STAGE}/venv/bin/python" -m pytest "${STAGE}/backend/tests" -q
rm -rf "${STAGE}/venv"

systemctl stop certainty-snipe-bot.service 2>/dev/null || true
if [[ -e ${APP_DIR} ]]; then
  rm -rf "${BACKUP}"
  mv "${APP_DIR}" "${BACKUP}"
fi
mv "${STAGE}" "${APP_DIR}"

if ! python3 -m venv "${APP_DIR}/venv" || \
   ! "${APP_DIR}/venv/bin/pip" install -q --upgrade pip || \
   ! "${APP_DIR}/venv/bin/pip" install -q "${APP_DIR}/backend"; then
  echo "Runtime installation failed; restoring the previous release." >&2
  rm -rf "${APP_DIR}"
  if [[ -e ${BACKUP} ]]; then
    mv "${BACKUP}" "${APP_DIR}"
    systemctl start certainty-snipe-bot.service 2>/dev/null || true
  fi
  exit 1
fi

install -m 0644 "${APP_DIR}/deploy/certainty-snipe-bot.service" /etc/systemd/system/certainty-snipe-bot.service
if [[ ! -f ${ENV_FILE} ]]; then
  cat >"${ENV_FILE}" <<'EOF'
SNIPE_HOST=127.0.0.1
SNIPE_PORT=8787
SNIPE_STATE_PATH=/var/lib/certainty-snipe-bot/paper_state.json
SNIPE_WATCHLIST_PATH=/var/lib/certainty-snipe-bot/sports_watchlist.json
SNIPE_ARB_MONITOR_ENABLED=true
SNIPE_ARB_TAKER_FEE_RATE=0.05
SNIPE_ARB_EDGE_BUFFER=0.005
SNIPE_ARB_NEAR_MISS_SLACK=0.01
SNIPE_ARB_SHADOW_NOTIONAL_USD=25
SNIPE_ARB_SCAN_EVERY_SEC=2.5
SNIPE_ARB_MLB_DAILY_ENABLED=true
SNIPE_ARB_MLB_SERIES_ID=3
SNIPE_ARB_MLB_REFRESH_SEC=60
SNIPE_ARB_MLB_TIMEZONE=America/New_York
SNIPE_KICKOFF_SHADOW_ENABLED=true
SNIPE_KICKOFF_HOT_LANE_ENABLED=false
SNIPE_KICKOFF_SHADOW_POLL_SEC=1.5
SNIPE_KICKOFF_SHADOW_DAILY_BUDGET=80
SNIPE_LIVE_EXECUTION_ENABLED=false
EOF
  chmod 0600 "${ENV_FILE}"
  chown root:root "${ENV_FILE}"
fi

chown -R root:root "${APP_DIR}"
systemctl daemon-reload
systemctl enable --now certainty-snipe-bot.service
systemctl is-active --quiet certainty-snipe-bot.service
healthy=false
for _attempt in {1..20}; do
  if curl -fsS --max-time 2 http://127.0.0.1:8787/api/health; then
    healthy=true
    break
  fi
  sleep 0.5
done
if [[ ${healthy} != true ]]; then
  systemctl status certainty-snipe-bot.service --no-pager -n 30 >&2 || true
  exit 1
fi
echo
echo "Paper/shadow deployed. Environment: ${ENV_FILE}"
echo "Previous release, if any: ${BACKUP}"
