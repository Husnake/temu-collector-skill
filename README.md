# Temu 跨店同款采集与出图工具（Skill 分享包）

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
