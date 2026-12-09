#!/usr/bin/env bash
# 一键部署至个人低配 Linux 云服务器 Cron 的运行脚本
# 用法：
#   ./scripts/vps_cron.sh collect   # 每 15 分钟采集并推回 DATA_REPO
#   ./scripts/vps_cron.sh digest    # 早晚简报推送
set -euo pipefail

MODE="${1:-collect}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

# 加载本地 .env（不会被 Git 追踪）
if [ -f "${REPO_ROOT}/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.env"
  set +a
fi

DATA_DIR="${EVENT_RADAR_DATA_DIR:-${REPO_ROOT}/_data_repo}"
STATE_DIR="${EVENT_RADAR_STATE_DIR:-${REPO_ROOT}/.cache/event-radar-state}"
mkdir -p "${STATE_DIR}"

if [ -z "${DATA_REPO:-}" ]; then
  echo "[ERROR] DATA_REPO is not set in .env or environment." >&2
  exit 1
fi

if [ -n "${DATA_REPO_TOKEN:-}" ]; then
  REMOTE_URL="https://x-access-token:${DATA_REPO_TOKEN}@github.com/${DATA_REPO}.git"
else
  REMOTE_URL="https://github.com/${DATA_REPO}.git"
fi

if [ ! -d "${DATA_DIR}/.git" ]; then
  git clone --depth=20 "${REMOTE_URL}" "${DATA_DIR}"
  git -C "${DATA_DIR}" config user.name "event-radar-vps-bot"
  git -C "${DATA_DIR}" config user.email "event-radar-bot@users.noreply.github.com"
else
  git -C "${DATA_DIR}" pull --rebase origin main
fi

if [ "${MODE}" = "collect" ]; then
  python3 -m event_radar collect --data-dir "${DATA_DIR}" --state-dir "${STATE_DIR}"
  python3 -m event_radar build-views --data-dir "${DATA_DIR}"
elif [ "${MODE}" = "digest" ]; then
  python3 -m event_radar build-views --data-dir "${DATA_DIR}"
  HOUR_CN=$(TZ=Asia/Shanghai date +%H)
  if [ "${HOUR_CN}" -lt 12 ]; then
    WIN="morning"
  else
    WIN="evening"
  fi
  python3 -m event_radar digest --data-dir "${DATA_DIR}" --window "${WIN}" --notify
else
  echo "[ERROR] Unknown mode: ${MODE}. Use 'collect' or 'digest'." >&2
  exit 2
fi

if [ -n "$(git -C "${DATA_DIR}" status --porcelain data/ views/)" ]; then
  git -C "${DATA_DIR}" add data/ views/
  TS_UTC8=$(TZ=Asia/Shanghai date +"%Y-%m-%d %H:%M:%S +0800")
  git -C "${DATA_DIR}" commit -m "chore(data): append event-radar records & refresh views from vps (${TS_UTC8})"
  git -C "${DATA_DIR}" pull --rebase origin main
  git -C "${DATA_DIR}" push origin main
fi
