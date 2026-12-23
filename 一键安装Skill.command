#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
bash "$SCRIPT_DIR/install.sh" "$@"
echo ""
read -r -p "按回车键关闭窗口..." _ || true
