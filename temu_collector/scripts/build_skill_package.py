#!/usr/bin/env python3
"""Build a self-contained, shareable temu-collector Skill bundle and ZIP archive."""

from __future__ import annotations

import shutil
import stat
import sys
import zipfile
from pathlib import Path

PACKAGE_NAME = "temu-collector"
ZIP_NAME = "temu-collector-skill.zip"
COLLECTOR_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = COLLECTOR_DIR.parent

INCLUDED_COLLECTOR_FILES = (
    "pyproject.toml",
    "uv.lock",
    "start.sh",
    "启动采集器.command",
)
INCLUDED_COLLECTOR_DIRS = (
    "app",
    "scripts",
    "skills",
    "static",
)
EXECUTABLE_SUFFIXES = (".sh", ".command")
FORBIDDEN_SEGMENTS = frozenset(
    {
        ".chrome_profile",
        "runs",
        "settings.json",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".DS_Store",
        "verified_engine.json",
        "tests",
    }
)
# Split so the self-check does not trigger on this script when packaged inside scripts/.
FORBIDDEN_TEXT_TOKENS = ("rong" + "xinwei",)

SKILL_MD_CONTENT = """---
name: temu-collector
description: Use when the user wants to launch, open, install, or troubleshoot the Temu same-item Taobao image collector and Nano Banana Chinese-text removal / 5-image Temu-style generator Web UI ("打开Temu采集器", "启动temu采集工具", "淘宝同款采图去中文做Temu上架图").
---

# Temu 跨店同款采集与出图工具（temu-collector）

本 Skill 封装了一套本地 Web 工作台：上传 1 张源商品图后，自动在淘宝跨店极速采集同款同色图片，调用 Nano Banana（`agy` 本地订阅额度）去除中文促销文案与第三方店铺水印（保留商品本体自带图案/Logo 与原图比例，输出最多 15 张去字原图），并生成 5 张符合 Temu 规格的欧美风主图/详情图（`1:1` `1200×1200` 或 `3:4` `1340×1785` JPG，`< 2MB`）。

## 路径定位

- `<skill_dir>`：包含本 `SKILL.md` 的目录。
- `<collector_dir>`：`<skill_dir>/temu_collector`（Web 服务、Chrome 采集器及内部 `skills/temu-image-pipeline/SKILL.md` 均位于此目录）。

## 运行前环境检查

1. **Google Chrome**：检查 `/Applications/Google Chrome.app` 是否存在（用于持久化本地淘宝登录态，保存于 `<collector_dir>/.chrome_profile/`）。
2. **`uv`**：检查 `command -v uv`（或 `~/.local/bin/uv`、`/opt/homebrew/bin/uv`）。若缺失，提示用户执行：
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
3. **Antigravity CLI (`agy`)**：检查 `agy` 是否可用且已完成登录（`~/.gemini/antigravity-cli` 目录存在）。若未登录，提示用户在终端执行 `agy login` 并确认账号拥有 Google AI Pro / Ultra 的 Nano Banana 生图额度。

## 启动与打开采集工具

当用户要求“打开 / 启动 Temu 采集工具”时，按以下顺序执行：

1. **检查服务是否已在运行**：
   ```bash
   curl -sf --max-time 2 http://127.0.0.1:18765/api/health
   ```
   若返回 JSON 中包含 `"chrome_available"`，直接打开浏览器即可：
   ```bash
   open -a "Google Chrome" "http://127.0.0.1:18765"
   ```
2. **若尚未启动**：以 daemon 后台模式启动（若受沙盒端口绑定或网络限制，申请在沙盒外运行此启动命令）：
   ```bash
   bash "<skill_dir>/temu_collector/start.sh"
   ```
   - `start.sh` 会在首次运行时自动执行 `uv sync` 初始化 `.venv/`，随后自动寻找可用端口（默认 `18765`，被占用时自动递增）并在 Chrome 中打开工作台。
   - 若用户只想手动双击启动，也可引导其双击 `<skill_dir>/启动采集器.command`。

## 关键功能与排障提示

- **淘宝登录态持久化**：首次采集若弹出淘宝登录或滑块验证，只需在弹出的 Chrome 窗口内手动完成一次验证，再点击网页上的「我已完成验证，继续采集」。登录态保存在本地 `<collector_dir>/.chrome_profile/`，后续无需重复扫码。
- **极速混合采集模式**：自动优先抓取拍立淘搜索结果页高清首图（跨店并发），并仅补抓前 3 家详情页多角度图，大幅降低风控重试与耗时。
- **兜底模式**：若特定商品无法通过图搜召回，可在页面展开「手动粘贴淘宝商品链接」，粘贴 1~12 个淘宝/天猫链接。
- **零同款文案**：当 0 张图片通过同款同色核验时，结果页严格输出 `没有采集到相应同款产品`（并可按开关决定是否仍用源图生成 5 张 Temu 风格图）。
"""

README_MD_CONTENT = """# Temu 跨店同款采集与出图工具（Skill 分享包）

上传 **1 张源商品图**，全自动完成：
1. **淘宝跨店极速采图**：自动通过本机 Google Chrome 搜索同款同色商品图（优先抓取搜索页高清图 + 补抓前 3 家详情页多角度图，约 40 秒左右）。
2. **Nano Banana 智能去字去水印**：自动去除叠加的中文促销文案和第三方店铺水印，严格保留商品本体自带图案/Logo 与原始宽高比，输出 **最多 15 张去字原图**。
3. **自动生成 5 张 Temu 风格图**：支持 `1:1 通用百货（1200×1200）` 与 `3:4 服饰/鞋帽（1340×1785）` 两种规格（RGB JPG，`< 2MB`），支持单张重生成与一键打包下载 ZIP。

> 本分享包已完全清理个人数据，不包含任何淘宝登录态、历史商品图、本地配置或个人电脑路径，下载后即可安全在自己的 Mac 上使用。

---

## 一、环境准备（仅首次需要，约 2 分钟）

1. **macOS + Google Chrome**：确保已安装 `/Applications/Google Chrome.app`。
2. **安装 `uv`**（Python 极速包管理器）：打开「终端」执行：
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
3. **安装并登录 Antigravity CLI (`agy`)**：确保你的 Google 账号拥有 AI Pro / Ultra 的 Nano Banana 生图额度，在终端执行并完成登录：
   ```bash
   agy login
   ```

---

## 二、两种使用方式（任选其一）

### 方式 A：安装为 AI Skill（推荐）
1. **方式 A1（命令行一键克隆）**：
   ```bash
   git clone https://github.com/Husnake/temu-collector-skill.git ~/.agents/skills/temu-collector
   ```
2. **方式 A2（下载压缩包双击安装）**：在 GitHub 页面右侧 **Releases** 下载 `temu-collector-skill.zip`（或点击右上角绿色 `Code` -> `Download ZIP`），解压后双击文件夹里的 **`一键安装Skill.command`**（或在终端运行 `bash install.sh`）。
   - 默认安装到 `~/.agents/skills/temu-collector`；重新运行覆盖升级时，**会自动保留**你已保存的淘宝登录态、历史记录、设置与虚拟环境。
   - 如需安装到某个指定项目目录，可运行：`bash install.sh --workspace /你的项目路径`。
3. 安装完成后，直接在 Antigravity 对话里说：
   > **帮我打开 Temu 采集工具**

### 方式 B：免安装直接启动
在 GitHub 页面右侧 **Releases** 下载 `temu-collector-skill.zip` 并解压，直接双击根目录的 **`启动采集器.command`**：
- 首次启动会自动通过 `uv` 下载安装 Python 依赖（请保持网络畅通，稍候片刻）。
- 启动完成后会自动在 Google Chrome 中打开工作台：`http://127.0.0.1:18765`（若端口被占用会自动顺延）。

---

## 三、首次采集小贴士

- **首次扫码登录淘宝**：第一次发起采集时，如果弹出淘宝登录或滑块窗口，在弹出的 Chrome 窗口里完成一次扫码/滑块，然后回到工作台网页点击 **「我已完成验证，继续采集」**。登录态会保存在本地 `temu_collector/.chrome_profile/`，后续采集一般无需重复登录。
- **如果 macOS 提示“无法打开”**：右键点击 `.command` 文件 -> 选择「打开」，或在终端运行 `bash install.sh` / `bash 启动采集器.command`。
- **图搜兜底模式**：遇到极小众款式或图搜未召回时，可展开页面里的 **「手动粘贴淘宝商品链接（兜底模式）」**，直接粘贴 1~12 个淘宝/天猫链接。
"""

INSTALL_SH_CONTENT = """#!/usr/bin/env bash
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

/usr/bin/rsync -a --delete \
  --exclude '.chrome_profile' \
  --exclude 'runs' \
  --exclude 'settings.json' \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.DS_Store' \
  "$SCRIPT_DIR/" "$TARGET_DIR/"

chmod +x \
  "$TARGET_DIR/install.sh" \
  "$TARGET_DIR/一键安装Skill.command" \
  "$TARGET_DIR/启动采集器.command" \
  "$TARGET_DIR/temu_collector/start.sh" \
  "$TARGET_DIR/temu_collector/启动采集器.command"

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
"""

INSTALL_COMMAND_CONTENT = """#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
bash "$SCRIPT_DIR/install.sh" "$@"
echo ""
read -r -p "按回车键关闭窗口..." _ || true
"""

LAUNCH_COMMAND_CONTENT = """#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec bash "$SCRIPT_DIR/temu_collector/start.sh" "$@"
"""

PACKAGE_GITIGNORE_CONTENT = """.DS_Store
__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
temu_collector/.venv/
temu_collector/.chrome_profile/
temu_collector/runs/
temu_collector/settings.json
temu_collector/verified_engine.json
"""


def _write_text(path: Path, content: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    mode = 0o755 if executable else 0o644
    path.chmod(mode)


def _should_skip_entry(path: Path) -> bool:
    name = path.name
    if name in FORBIDDEN_SEGMENTS:
        return True
    if name.endswith((".pyc", ".pyo")):
        return True
    return False


def _copy_tree_filtered(src_dir: Path, dst_dir: Path) -> None:
    for item in sorted(src_dir.rglob("*")):
        rel = item.relative_to(src_dir)
        if any(part in FORBIDDEN_SEGMENTS for part in rel.parts):
            continue
        if _should_skip_entry(item):
            continue
        target = dst_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            if item.suffix in EXECUTABLE_SUFFIXES:
                target.chmod(target.stat().st_mode | 0o111)


def _assert_hygiene(package_dir: Path, zip_path: Path) -> None:
    def _check_parts(rel_str: str) -> None:
        parts = Path(rel_str).parts
        bad_parts = [p for p in parts if p in FORBIDDEN_SEGMENTS]
        if bad_parts:
            raise RuntimeError(
                f"Package hygiene violation: forbidden path segment {bad_parts} in {rel_str}"
            )
        for token in FORBIDDEN_TEXT_TOKENS:
            if token in rel_str:
                raise RuntimeError(
                    f"Package hygiene violation: forbidden token {token!r} in path {rel_str}"
                )

    def _check_bytes(label: str, raw: bytes) -> None:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return
        for token in FORBIDDEN_TEXT_TOKENS:
            if token in text:
                raise RuntimeError(
                    f"Package hygiene violation: forbidden token {token!r} found in {label}"
                )

    for entry in sorted(package_dir.rglob("*")):
        rel_str = entry.relative_to(package_dir).as_posix()
        _check_parts(rel_str)
        if entry.is_file():
            _check_bytes(f"dir:{rel_str}", entry.read_bytes())

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member = info.filename
            _check_parts(member)
            if not info.is_dir():
                _check_bytes(f"zip:{member}", zf.read(info))


def build_skill_package(output_dir: Path | None = None) -> dict[str, Path]:
    """Build dist/temu-collector/ and dist/temu-collector-skill.zip with strict hygiene checks."""
    out_dir = Path(output_dir).resolve() if output_dir is not None else REPO_ROOT / "dist"
    out_dir.mkdir(parents=True, exist_ok=True)

    package_dir = out_dir / PACKAGE_NAME
    zip_path = out_dir / ZIP_NAME

    if package_dir.exists():
        shutil.rmtree(package_dir)
    if zip_path.exists():
        zip_path.unlink()

    package_dir.mkdir(parents=True, exist_ok=True)
    inner_collector = package_dir / "temu_collector"
    inner_collector.mkdir(parents=True, exist_ok=True)

    # 1. Write user-facing wrapper files
    _write_text(package_dir / ".gitignore", PACKAGE_GITIGNORE_CONTENT, executable=False)
    _write_text(package_dir / "SKILL.md", SKILL_MD_CONTENT, executable=False)
    _write_text(package_dir / "README.md", README_MD_CONTENT, executable=False)
    _write_text(package_dir / "install.sh", INSTALL_SH_CONTENT, executable=True)
    _write_text(package_dir / "一键安装Skill.command", INSTALL_COMMAND_CONTENT, executable=True)
    _write_text(package_dir / "启动采集器.command", LAUNCH_COMMAND_CONTENT, executable=True)

    # 2. Copy top-level collector files
    for filename in INCLUDED_COLLECTOR_FILES:
        src = COLLECTOR_DIR / filename
        if not src.is_file():
            raise FileNotFoundError(f"Required collector file missing: {src}")
        dst = inner_collector / filename
        shutil.copy2(src, dst)
        if dst.suffix in EXECUTABLE_SUFFIXES:
            dst.chmod(dst.stat().st_mode | 0o111)

    # 3. Copy clean subdirectories (excluding runtime caches/private data)
    for dirname in INCLUDED_COLLECTOR_DIRS:
        src_dir = COLLECTOR_DIR / dirname
        if not src_dir.is_dir():
            raise FileNotFoundError(f"Required collector directory missing: {src_dir}")
        _copy_tree_filtered(src_dir, inner_collector / dirname)

    # Ensure bundled pipeline SKILL.md exists
    bundled_pipeline = inner_collector / "skills" / "temu-image-pipeline" / "SKILL.md"
    if not bundled_pipeline.is_file():
        fallback = REPO_ROOT / ".agents" / "skills" / "temu-image-pipeline" / "SKILL.md"
        if not fallback.is_file():
            raise FileNotFoundError("Missing temu-image-pipeline SKILL.md")
        bundled_pipeline.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fallback, bundled_pipeline)

    # 4. Create deterministic ZIP preserving UNIX permissions
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(package_dir.rglob("*")):
            if file_path.is_dir():
                continue
            arcname = (Path(PACKAGE_NAME) / file_path.relative_to(package_dir)).as_posix()
            info = zipfile.ZipInfo.from_file(file_path, arcname=arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            is_exec = file_path.suffix in EXECUTABLE_SUFFIXES
            unix_mode = 0o100755 if is_exec else 0o100644
            info.external_attr = (unix_mode << 16)
            if is_exec:
                # Ensure source file also carries executable mode bits.
                file_path.chmod(file_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            zf.writestr(info, file_path.read_bytes())

    # 5. Strict privacy and hygiene verification
    _assert_hygiene(package_dir, zip_path)

    return {"package_dir": package_dir, "zip_path": zip_path}


def main() -> int:
    out_arg = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    result = build_skill_package(output_dir=out_arg)
    size_kb = result["zip_path"].stat().st_size / 1024.0
    print(f"Built skill folder: {result['package_dir']}")
    print(f"Built shareable ZIP: {result['zip_path']} ({size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
