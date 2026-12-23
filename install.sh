#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET_DIR="${TEMU_SKILL_INSTALL_DIR:-$HOME/.agents/skills/temu-collector}"

usage() {
  cat <<'EOF'
用法：
  bash install.sh                      安装到默认目录 ~/.agents/skills/temu-collector
  bash install.sh --target <dir>       安装到指定目录
  bash install.sh --workspace <dir>    安装到 <dir>/.agents/skills/temu-collector
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --target)
      if [ "$#" -lt 2 ]; then
        echo "错误：--target 需要指定目录参数。" >&2
        exit 1
      fi
      TARGET_DIR="$2"
      shift 2
      ;;
    --workspace)
      if [ "$#" -lt 2 ]; then
        echo "错误：--workspace 需要指定项目目录参数。" >&2
        exit 1
      fi
      TARGET_DIR="$2/.agents/skills/temu-collector"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "错误：未知参数 $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

mkdir -p "$(dirname "$TARGET_DIR")"

/usr/bin/rsync -a --delete   --exclude '.chrome_profile'   --exclude 'runs'   --exclude 'settings.json'   --exclude '.venv'   --exclude '__pycache__'   --exclude '.DS_Store'   "$SCRIPT_DIR/" "$TARGET_DIR/"

chmod +x   "$TARGET_DIR/install.sh"   "$TARGET_DIR/一键安装Skill.command"   "$TARGET_DIR/启动采集器.command"   "$TARGET_DIR/temu_collector/start.sh"   "$TARGET_DIR/temu_collector/启动采集器.command"

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "已安装 temu-collector Skill 到：${TARGET_DIR}"
echo ""
echo "=== 运行环境自检 ==="
if [ -d "/Applications/Google Chrome.app" ]; then
  echo "[OK] Google Chrome 已安装"
else
  echo "[提示] 未检测到 /Applications/Google Chrome.app，请先安装 Google Chrome"
fi

if command -v uv >/dev/null 2>&1; then
  echo "[OK] uv 已安装：$(command -v uv)"
else
  echo "[提示] 未检测到 uv，请执行：curl -LsSf https://astral.sh/uv/install.sh | sh"
fi

if command -v agy >/dev/null 2>&1; then
  if [ -d "$HOME/.gemini/antigravity-cli" ]; then
    echo "[OK] agy CLI 已安装并检测到登录态：$(command -v agy)"
  else
    echo "[提示] 已找到 agy CLI（$(command -v agy)），请先执行：agy login"
  fi
else
  echo "[提示] 未检测到 agy CLI，请安装 Antigravity CLI 并执行：agy login"
fi

echo ""
echo "=== 启动方式 ==="
echo "1. 在 Antigravity 对话中直接说：帮我打开 Temu 采集工具"
echo "2. 或直接双击：${TARGET_DIR}/启动采集器.command"
