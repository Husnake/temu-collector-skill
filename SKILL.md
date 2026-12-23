---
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
