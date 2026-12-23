#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

HOST="127.0.0.1"
PORT="${TEMU_COLLECTOR_PORT:-18765}"

is_collector_ready() {
  local port="$1"
  local body
  body="$(curl -sf --max-time 2 "http://${HOST}:${port}/api/health" 2>/dev/null || true)"
  [[ "$body" == *'"chrome_available"'* ]]
}

is_port_in_use() {
  local port="$1"
  /usr/bin/python3 -c 'import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.3)
try:
    sys.exit(0 if s.connect_ex((sys.argv[1], int(sys.argv[2]))) == 0 else 1)
finally:
    s.close()' "$HOST" "$port"
}

open_browser() {
  if [ -d "/Applications/Google Chrome.app" ]; then
    open -a "Google Chrome" "$URL" >/dev/null 2>&1 || open "$URL" >/dev/null 2>&1 || true
  else
    open "$URL" >/dev/null 2>&1 || true
  fi
}

if ! command -v uv >/dev/null 2>&1; then
  echo "错误：未检测到 uv，请先安装 uv（https://docs.astral.sh/uv/）后重试。" >&2
  exit 1
fi

if is_collector_ready "$PORT"; then
  URL="http://${HOST}:${PORT}"
  echo "Temu 采集器已在运行：${URL}"
  open_browser
  exit 0
fi

# If another local service already occupies PORT, automatically step to the next free port
if [ -z "${TEMU_COLLECTOR_PORT:-}" ]; then
  while is_port_in_use "$PORT"; do
    if is_collector_ready "$PORT"; then
      URL="http://${HOST}:${PORT}"
      echo "Temu 采集器已在运行：${URL}"
      open_browser
      exit 0
    fi
    PORT=$((PORT + 1))
  done
elif is_port_in_use "$PORT"; then
  echo "错误：指定端口 ${PORT} 已被其他程序占用，请更换 TEMU_COLLECTOR_PORT 后重试。" >&2
  exit 1
fi

URL="http://${HOST}:${PORT}"

cd "$SCRIPT_DIR"

if [ ! -d "$SCRIPT_DIR/.venv" ]; then
  echo "首次运行：正在通过 uv 自动初始化 Python 运行环境，请稍候..."
  uv sync
fi

(
  for _ in $(seq 1 60); do
    if is_collector_ready "$PORT"; then
      open_browser
      exit 0
    fi
    sleep 0.5
  done
  echo "提示：服务启动超时，请手动访问 ${URL}" >&2
) &
WATCHER_PID=$!

cleanup() {
  kill "$WATCHER_PID" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

echo "正在启动 Temu 跨店图采集与出图工作台：${URL}"
uv run uvicorn app.main:app --host "$HOST" --port "$PORT"
