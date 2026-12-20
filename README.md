# RedNote2Tg_MCP

基于 [`pokedo0/xiaohongshu-mcp`](https://github.com/pokedo0/xiaohongshu-mcp) 重新设计的解耦版小红书 → Telegram 频道转发机器人。

核心设计目标：
- **彻底解耦**：主业务只依赖内部抽象接口 `NoteProvider`，`xiaohongshu-mcp` 作为独立容器运行；小红书协议更新时只需更新并重建 `xhs-mcp` 容器，主模块零改动。
- **贴合无头浏览器的五层风控**：全局串行会话锁、四级精准熔断（L1/L2 立即熔断暂停、L3 单篇不可用跳过、L4 连续阈值暂停）、SQLite 持久化 10 分钟 / 1 小时 / 自然日硬配额、搜索条数轮换池（默认 `[40, 40, 20, 40, 60]`）、搜后阅读停顿与详情间随机延迟。
- **灵活登录与热更新**：支持 `/login_qr` 直接在 Telegram 里扫码登录，也支持 `/update_cookie` 粘贴浏览器 Cookie（兼容 Header 字符串与 Cookie-Editor JSON），原子写入 `cookies.json` v2、严格保留指纹 `seed`、触发 `xiaohongshu-mcp` 自动热加载并在校验失败时自动回滚。
- **精简聚焦**：移除 `homefeed` 模块，专注加权关键词规则采集、14 天去重、低互动过滤、单篇 `/note` 抓取与稳定媒体相册发布。

---

## 架构概览

```text
+-----------------------+     HTTP REST (Bearer Token)     +-------------------------+
|    rednote2tg-mcp     | -------------------------------> |        xhs-mcp          |
| (Python 3.12 极简容器) |                                  | (pokedo0/xiaohongshu-mcp|
|  - 调度 / 关键词规则    |  共享目录卷 ./data/xhs_cookies    |  纯无头长驻浏览器池)      |
|  - 五层风控 & SQLite   | <==============================> |  - /api/v1/feeds/search |
|  - 媒体下载 & TG 发布   |   cookies.json (保留 seed)       |  - /api/v1/feeds/detail |
+-----------+-----------+                                  +------------+------------+
            | TELEGRAM_PROXY (可选)                                     | XHS_PROXY (可选)
            v                                                           v
     Telegram Bot API                                            xiaohongshu.com
```

---

## Linux Docker Compose 快速部署

### 1. 准备代码目录

建议将两个仓库平级放置，方便独立更新 `xiaohongshu-mcp`：

```bash
mkdir -p /opt/rednote && cd /opt/rednote
git clone https://github.com/pokedo0/xiaohongshu-mcp.git xiaohongshu-mcp
# 将本项目放到 /opt/rednote/RedNote2Tg_MCP
cd /opt/rednote/RedNote2Tg_MCP
```

### 2. 准备环境变量与配置文件

```bash
cp .env.example .env
cp config/config.example.yaml config/config.yaml
cp config/item_rules.example.yaml config/item_rules.yaml
cp config/people_rules.example.yaml config/people_rules.yaml
mkdir -p data/xhs_cookies data/xhs_mcp_data logs
```

编辑 `.env`（至少填写一个随机 `XHS_MCP_AUTH_TOKEN` 和固定的整数 `XHS_FP_SEED`），并编辑 `config/config.yaml` 填入：
- `telegram.bot_token`
- `telegram.channel_id`
- `telegram.admin_user_ids`（填写你自己的 Telegram 数字 ID，用于管理命令和接收风控告警）
- `sources.keywords.rules`（支持本地 YAML 路径或远程 GitHub Gist Raw 链接）

> **注意**：`docker-compose.yml` 默认以**目录**挂载 `./data/xhs_cookies:/app/cookies`，切勿改成单文件挂载，否则原子更新 `cookies.json` 时会触发 `EBUSY` 错误。

### 3. 启动服务（直接拉取 GHCR 镜像）

```bash
docker compose pull
docker compose up -d
docker compose logs -f rednote2tg-mcp
```

首次启动如果尚未登录小红书，主程序会自动进入**降级暂停模式**并私聊通知管理员，不会反复崩溃重启。此时在 Telegram 私聊机器人执行以下任意一种登录方式：
1. 发送 `/login_qr` → 机器人直接回发小红书二维码图片 → 手机小红书 App 扫码确认 → 发 `/ping` 确认已登录 → 发 `/start_tasks` 开启定时采集。
2. 发送 `/update_cookie` → 粘贴浏览器复制的 Cookie 字符串或 Cookie-Editor 导出的 JSON 数组 → 自动保留 `seed` 写入并校验热加载 → 发 `/start_tasks` 开启定时采集。

> **风控提示**：请使用独立小号登录 `xiaohongshu-mcp`，避免使用日常主力大号。

### 4. 独立升级 `xiaohongshu-mcp`（主模块零改动）

当小红书风控或网页结构变动、`pokedo0/xiaohongshu-mcp` 发布新镜像时，只需修改 `.env` 中的 `XHS_MCP_IMAGE`（例如切到新的 `sha-xxxxxxx` 或 `latest`）：

```bash
docker compose pull xhs-mcp
docker compose up -d xhs-mcp
```

`rednote2tg-mcp` 无需修改代码，也不用重启重建；`cookies.json` 与指纹 `seed` 保存在宿主机 `./data/xhs_cookies` 卷中不会丢失。

---

## Telegram Bot 指令说明

| 指令 | 说明 |
| :--- | :--- |
| `/status` | 查看定时调度、风控熔断状态、10 分钟 / 1 小时 / 今日配额占用与下轮搜索条数 |
| `/run_once` | 立即手动执行一轮采集与发布 |
| `/start_tasks` | 启动或恢复定时采集 |
| `/stop_tasks` | 暂停定时采集 |
| `/ping` | 检测 `xiaohongshu-mcp` 健康状态与小红书登录态 |
| `/note <链接>` | 私聊抓取单篇小红书笔记（支持 `xhslink.com` 短链与网页完整链接） |
| `/update_cookie` | 粘贴更新 Cookie（兼容 Header 字符串与 Cookie-Editor JSON，保留 `seed`，校验失败自动回滚） |
| `/login_qr` | 获取小红书扫码登录二维码 |
| `/reload` | 热重载 `config.yaml` 与关键词规则文件（无需重启容器） |
| `/risk_reset` | 人工解除 L1/L2 风控熔断并清零连续错误计数 |

---

## Windows 本地启动（MCP 走 Docker 镜像 + 主程序跑本机代码）

在 Windows 上安装并启动 **Docker Desktop** 后，只需双击根目录下的 `start_windows.bat`（或在 PowerShell 运行 `.\scripts\start_windows.ps1`）：

1. 自动初始化 `data/xhs_cookies`、`logs` 与 `.env`（自动填入随机 `XHS_MCP_AUTH_TOKEN` 和固定指纹 `XHS_FP_SEED`，让容器和本机代码天然保持一致）。
2. 自动拉取并后台启动 `xhs-mcp` Docker 镜像（`ghcr.io/pokedo0/xiaohongshu-mcp:sha-4e92e04`），通过 [docker-compose.windows.yml](docker-compose.windows.yml) 仅映射到本机 `127.0.0.1:18060`，并与本机共享 `data/xhs_cookies/cookies.json`。
3. 自动创建/复用项目内 `.venv` 虚拟环境，直接在前台运行本机 `python -m rednote2tg_mcp` 代码，方便本地调试与热修改。
4. 常用快捷参数：
   ```powershell
   .\scripts\start_windows.ps1 -NoPull -SkipInstall   # 二次启动秒开（跳过拉镜像与装依赖）
   .\scripts\start_windows.ps1 -StopMcp               # 停止并移除 xhs-mcp 容器
   ```

---

## 本地开发与测试

```bash
pip install -e ".[dev]"
pytest -v
```
