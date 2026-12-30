# Arknights Self-Host Hub

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Linux%20x86__64-lightgrey.svg)](#环境要求)
[![Deploy](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ED.svg)](#快速开始)
[![Powered by MAA](https://img.shields.io/badge/Engine-MAA-orange.svg)](https://github.com/MaaAssistantArknights/MaaAssistantArknights)

一个面向 Linux 小主机 / 软路由 / NAS 的**明日方舟多账号低功耗自托管系统**。通过 Docker Compose 编排 **ReDroid 无头 Android 11** 与 **Python Web 管理服务**，集成 MAA 核心引擎，提供 Web 控制台、实时交互投屏、多账号定时调度、基建排班、自动更新与微信/邮件通知。

> 适合家里有 24 小时运行的 Linux 主机、希望多账号无人值守且账密完全留在本机的玩家。如果你只有一台主力 PC 且仅托管单账号，直接使用桌面版 MAA 会更轻量。

---

## 目录

- [核心特性](#核心特性)
- [系统架构与项目结构](#系统架构与项目结构)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [首次使用指南](#首次使用指南)
- [对外接口、环境变量与外部 Android 接入](#对外接口环境变量与外部-android-接入)
- [定时调度与自动更新](#定时调度与自动更新)
- [外网访问（可选：Cloudflare Tunnel）](#外网访问可选cloudflare-tunnel)
- [常见问题](#常见问题)
- [许可证与声明](#许可证与声明)

---

## 核心特性

- **MAA 桌面版协议任务队列（TaskQueue）**
  - 对齐 MAA 桌面端任务模型，支持一键长草全流程：**开始唤醒**、**自动公招**、**基建换班**、**刷剿灭（周计划门控 + 常驻龙门市区兜底）**、**库存保持（芯片缺口自动补齐，活动期间自动跳过）**、**理智作战（过期活动自动回退兜底关卡 `1-7`）**、**信用商店**、**奖励领取**、**仓库与干员盒同步**。
- **灵活的基建排班**
  - 支持 MAA 常规最优换班、队列轮换、自定义排班三种模式。
  - 自定义排班兼容 MAA 标准 JSON（可直接从 [明日方舟一图流](https://ark.yituliu.cn/) 图形化导出上传），系统按 `period` 时间段自动匹配当前班次。
- **多账号与多用户隔离**
  - 内置邀请码注册、管理员总览与账号归属隔离；非管理员仅能查看和操作自己名下的账号与投屏画面（他人运行期间触发隐私遮罩）。
  - **不保存游戏账密**：切号通过 MAA 原生触屏能力（`StartUp.account_name` 匹配尾号/登录名）完成，不读写游戏配置文件；同时支持**官方服**与 **Bilibili 服**双平台。
  - 内置 **40 分钟环形独占窗口**冲突校验，防止多账号定时撞车。
- **实时交互投屏与 Copilot 自动战斗**
  - 基于 `adb shell screenrecord` + WebSocket + JMuxer 提供 H.264 实时画面流（支持 `/screencap` 静态截屏兜底），支持网页端点击、滑动、文本与按键输入。
  - 支持上传或拉取作业（Copilot）并支持多作业串行执行。
- **前置体检与自动维护**
  - 任务前自动探测官方服/B服停服维护公告（维护期间跳过并通知）与客户端大版本状态（落后时先自动更新再执行）。
  - 每日定时更新 MAA 特征库、核心库与在线活动关卡列表（内置 GitHub 加速镜像回退），以及双服游戏 APK 覆盖安装（`adb install -r -d` 保留登录态）与 `.ab` 素材安全去重。
- **低功耗休眠与消息通知**
  - Web 控制台常驻内存仅约 20MB；任务完成后按策略强杀游戏并熄屏休眠（释放渲染负载，降低空载功耗）。
  - 支持 **WxPusher**（自适应 `SPT_` 极简推送与 `AT_` 应用推送）与 **SMTP 邮件** 通知，支持每日简报与 6★ 资深/高资公招提醒。

---

## 系统架构与项目结构

### 分层架构

```text
  ┌──────────────────────────────────────────────────────────┐
  │  浏览器 / 通知端（WxPusher / SMTP 邮件）                 │
  └───────────────────────────┬──────────────────────────────┘
                              │ HTTP / WebSocket (:8090)
                              │ 可选：Cloudflare Tunnel
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │  Web 控制台与接口层  bin/web_touch.py                    │
  │  多用户鉴权 · 实时投屏 · 账号/任务/排班/作业管理 API      │
  └───────────────────────────┬──────────────────────────────┘
                              │ crontab / 手动触发
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │  调度与执行层（ark_web_touch 容器）                      │
  │  ark_service_ctl.sh   排他锁、超时保护、模拟器控制        │
  │  scheduler_guard.py   40 分钟冲突检测与 crontab 同步     │
  │  maa_runner.py        MAA 任务链装配、看门狗、结算校验   │
  │  maa_config_adapter.py TaskQueue 适配与活动关卡状态校验  │
  │  hypergryph_guard.py  官服/B服停服维护与大版本前置体检   │
  │  db.py                SQLite 持久化（config/arknights.db）│
  └───────────────────────────┬──────────────────────────────┘
                              │ ADB（默认 127.0.0.1:5555）
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │  Android 执行环境（默认内置 redroid_arknights 容器）     │
  │  无头 Android 11（1280×720），运行官方服 / Bilibili 服    │
  └──────────────────────────────────────────────────────────┘
```

### 目录结构

```text
arknights-server/
├── Dockerfile                 # 构建管理器镜像（Arch Linux + Python / ADB / Docker / Cron）
├── docker-compose.yml         # 双容器编排：redroid（Android 11）+ ark_manager（控制台与调度）
├── entrypoint.sh              # 容器入口：启动 crond、写入自动更新任务、同步排班、启动 Web
├── jmuxer.min.js              # 前端 H.264 直播流解复用库
├── bin/
│   ├── web_touch.py           # Web 控制台、H.264 WebSocket 投屏与全部 REST API
│   ├── maa_runner.py          # 核心流水线：切号、装配 TaskQueue/Copilot、看门狗与简报
│   ├── maa_config_adapter.py  # MAA 桌面版配置模板、芯片库存预设、活动状态与 40 分钟冲突引擎
│   ├── maa_resource_manager.py# 官方活动任务接口同步与增量资源覆盖合并
│   ├── maa_fight_policy.py    # 日常/手动关卡计划与结算验收校验
│   ├── maa_task_overrides.py  # 登录 ROI、B服配音弹窗与连接等待增量覆盖
│   ├── hypergryph_guard.py    # 官服/B服客户端版本与停服维护时间窗探测
│   ├── scheduler_guard.py     # 多用户管理、40 分钟独占排班校验与 crontab 同步
│   ├── db.py                  # SQLite 数据访问与旧 JSON 自动迁移
│   ├── notifier.py            # WxPusher（SPT_/AT_）与 SMTP 邮件通知
│   ├── dedup_bundles.py       # 官服/B服只读 .ab 素材安全去重巡检
│   ├── ark_service_ctl.sh     # 模拟器启停、排他锁与流水线命令行入口
│   ├── update_maa.sh          # 更新 MaaResource、MAA 核心与在线活动关卡缓存
│   └── update_arknights.sh    # 检查并覆盖更新官服 / B服游戏客户端 APK
├── config/
│   ├── *.example.json         # 配置模板（accounts / users / secrets / system_settings / default_plan）
│   └── arknights.db           # 运行时自动生成的 SQLite 数据库（不入库）
├── data/                      # 运行时自动生成：Android /data 与账号仓库/干员盒缓存（不入库）
└── maa/                       # 运行时自动下载：MAA 核心库、特征库与日志（不入库）
```

---

## 环境要求

> **架构说明**：仓库默认使用的 ReDroid 镜像（`erstt/redroid:11.0.0_ndk_ChromeOS`）与 `bin/update_maa.sh` 拉取的 MAA 核心包（`linux-x86_64`）均为 **x86_64**，当前开箱仅支持 **Linux x86_64** 宿主机。

| 项目 | 最低要求 | 推荐配置 |
| :--- | :--- | :--- |
| CPU | 2 核 x86_64 | 4 核及以上（如 Intel N100 等低功耗主机） |
| 内存 | 4 GB | 8 GB（多账号或开启核显加速更宽裕） |
| 磁盘 | 25 GB 可用空间 | 40 GB+（Android 数据 + 双服游戏资源 + MAA 缓存） |
| 操作系统 | Linux，内核 ≥ 5.4 | 使用内置 ReDroid 需内核支持 `binderfs` |
| 运行时 | Docker & Docker Compose v2 | — |

---

## 快速开始

### 1. 准备 `binderfs`（仅使用内置 ReDroid 时需要）

检查宿主机是否已挂载 `/dev/binderfs`：

```bash
ls -l /dev/binderfs
```

若不存在，手动加载模块并挂载（如需开机生效，请加入开机脚本或 systemd service）：

```bash
sudo modprobe binder_linux
sudo mkdir -p /dev/binderfs
sudo mount -t binder binder /dev/binderfs
```

### 2. 克隆仓库并生成配置文件

```bash
git clone https://github.com/hukaixukai/arknights-server.git
cd arknights-server

cp config/accounts.example.json config/accounts.json
cp config/system_settings.example.json config/system_settings.json
cp config/users.example.json config/users.json
cp config/secrets.example.json config/secrets.json
cp config/default_plan.example.json config/default_plan.json
```

**修改管理员密码（必做）**：使用下方命令生成密码的 SHA-256 哈希，替换 `config/users.json` 中的 `password_hash`：

```bash
python3 -c "import hashlib; print(hashlib.sha256('你的管理员密码'.encode()).hexdigest())"
```

按需编辑其余配置：
- `config/system_settings.json`：修改邀请码 `invite_code`（留空则关闭新用户注册）。
- `config/secrets.json`：填写全局 `wxpusher_app_token`（支持 `SPT_` 或 `AT_`）与通知链接 `console_url`；也可用同名大写环境变量覆盖。
- `config/accounts.json`：首次启动时会自动迁移进 `config/arknights.db`，后续建议直接在 Web 控制台增删改账号。

> `config/` 下的真实配置文件、`config/arknights.db`、`data/` 与 `maa/` 均已加入 `.gitignore`，不会被提交。

### 3. 检查渲染模式并启动容器

打开 `docker-compose.yml`，根据宿主机是否有可用核显选择其一：

- **无核显 / 纯软件渲染**：保持 `devices` 注释，并将 `redroid` 的 `command` 中的 `androidboot.redroid_gpu_mode=host` **修改为 `androidboot.redroid_gpu_mode=guest`**（若无 `/dev/dri` 设备直通却保留 `host`，ReDroid 将无法正常渲染启动）。
- **有 Intel / AMD 核显直通**：确认宿主机 `/dev/dri/` 下实际设备节点后取消 `devices` 注释，并保留 `androidboot.redroid_gpu_mode=host`。

随后构建并启动双容器：

```bash
docker compose up -d --build
```

| 容器名 | 镜像 | 职责 |
| :--- | :--- | :--- |
| `redroid_arknights` | `erstt/redroid:11.0.0_ndk_ChromeOS` | 无头 Android 11（1280×720），通过 `127.0.0.1:5555` 暴露 ADB |
| `ark_web_touch` | `arknights-manager:latest`（本地构建） | Web 控制台（`8090`）、cron 调度器与 MAA 执行器 |

### 4. 首次初始化 MAA 与游戏客户端

容器启动后，必须先手动执行一次 MAA 初始化（下载 `libMaaCore.so`、`Python/asst` 与 `MaaResource`）：

```bash
docker exec -it ark_web_touch /app/bin/update_maa.sh
```

若模拟器内尚未安装游戏本体，可执行自动下载并安装（按需指定 `--official` 或 `--bilibili`，不加参数则同时检查安装双服）：

```bash
docker exec -it ark_web_touch /app/bin/update_arknights.sh --official
# 或同时安装官服与 B服：
# docker exec -it ark_web_touch /app/bin/update_arknights.sh
```

完成后，浏览器访问 `http://<宿主机IP>:8090` 即可进入 Web 控制台。

---

## 首次使用指南

1. **登录控制台**：访问 `http://<宿主机IP>:8090`，使用 `config/users.json` 中的管理员账号登录。
2. **新增托管账号并手动首登**：
   - 在「托管账号管理」点击新增账号，填写备注名、平台（`Official` / `Bilibili`）以及游戏账号标识（官服填手机号或末 4 位尾号，B服填登录名）。
   - 切回「实时交互投屏」，点击画面手动完成该账号的首次游戏登录（以及必要的热更新资源下载）。此后系统不保存账密，由 MAA 通过设备内已登录列表触屏切换账号。
3. **配置任务队列与基建排班**：
   - 在「一键长草」子页按需开关或调整唤醒、公招、基建、剿灭、库存保持、理智作战、信用商店等任务。
   - 如使用**自定义基建排班**：前往 [明日方舟一图流](https://ark.yituliu.cn/) 导出 MAA 格式 `.json` 排班表并上传，或在「基建换班」中选择 `Custom` 模式并指定排班文件。
   - 排班 JSON 核心结构示例（完整三班次模板见 `config/default_plan.example.json`）：

     ```json
     {
       "title": "我的排班",
       "plans": [
         {
           "name": "早",
           "period": [["10:00", "16:00"]],
           "rooms": {
             "trading": [{ "operators": ["干员A", "干员B", "干员C"], "product": "LMD" }],
             "manufacture": [{ "operators": ["干员D", "干员E", "干员F"], "product": "PureGold" }],
             "power": [{ "operators": ["干员G"] }],
             "dormitory": [{ "operators": ["干员H", "干员I"] }],
             "control": [{ "operators": ["干员J"] }]
           }
         }
       ]
     }
     ```
     > 跨午夜时段可拆为两段：`[["22:00", "23:59"], ["00:00", "10:00"]]`。房间键支持 `trading` / `manufacture` / `power` / `dormitory` / `control` / `meeting` / `hire` / `processing`。

4. **设置定时执行时段**：
   - 在「定时执行」子页为账号开启需要的班次时间。系统按 **40 分钟环形独占窗口** 自动检测跨账号冲突，保存后自动同步至容器内的系统 crontab。
5. **手动试跑验证**：
   - 在投屏页手动触发一次全套日常，通过右侧实时日志与画面确认切号、公招、基建、作战及物资同步正常；完成后即可交由定时任务无人值守运行。

---

## 对外接口、环境变量与外部 Android 接入

### 暴露端口与主要接口

`ark_web_touch` 使用 `network_mode: host`，默认监听 `8090` 端口（可通过 `PORT` 修改）。除登录/注册接口外，所有 API 与投屏通道均需登录会话校验：

| 分组 | 主要路径 |
| :--- | :--- |
| 认证与管理 | `/api/login`、`/api/register`、`/api/logout`、`/api/auth_check`、`/api/admin/overview`、`/api/admin/invite_code`、`/api/admin/user/delete` |
| 账号与调度 | `/api/accounts`、`/api/accounts/add`、`/api/accounts/update`、`/api/accounts/delete`、`/api/accounts/switch`、`/api/scheduler/timeline`、`/api/maa/timers` |
| 任务与配置 | `/api/maa/config`、`/api/maa/stages`、`/api/maa/run`、`/api/task/start`、`/api/task/stop`、`/api/task/status` |
| 排班与作业 | `/api/infrast_plans`、`/api/infrast_plans/upload`、`/api/infrast_plans/delete`、`/api/infrast_plan_info`、`/api/maa/copilot/*` |
| 投屏与交互 | `/ws/*`（H.264 直播流）、`/screencap`、`/tap`、`/swipe`、`/text`、`/key`、`/api/emulator/start`、`/api/emulator/stop`、`/api/emulator_status` |
| 看板与通知 | `/api/depot_full`、`/api/card_logs`、`/api/log_today`、`/api/notify/test`、`/api/ui/notifications`、`/api/ui/notifications/ack` |

> 请勿将 `8090` 端口直接暴露到公网；外网访问推荐使用 Cloudflare Tunnel 或带 HTTPS 的反向代理。

### 环境变量一览

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PORT` | `8090` | Web 控制台监听端口 |
| `ARK_BASE_DIR` | `/app` | 项目根目录路径 |
| `ADB_BIN` | `/usr/bin/adb` | ADB 可执行文件路径（镜像内已预装 `android-tools`） |
| `ADB_TARGET` | `127.0.0.1:5555` | `maa_runner.py` / `update_arknights.sh` / `dedup_bundles.py` 连接的 ADB 设备地址 |
| `COMPOSE_PROJECT_NAME` | `arknights` | 控制内置 `redroid` 容器时使用的 Docker Compose 项目名 |
| `DEFAULT_ADMIN_USER` | `admin` | 不可被删除的默认管理员用户名 |
| `ARK_INVITE_CODE` | `ARKNIGHTS_DEFAULT_KEY` | 数据库未初始化邀请码时的默认回退值 |
| `WXPUSHER_APP_TOKEN` | 空 | 全局默认 WxPusher Token（支持 `SPT_` / `AT_`，优先级高于 `config/secrets.json`） |
| `WXPUSHER_SPT` | 空 | `update_arknights.sh` 更新失败告警专用 WxPusher SPT（未设时回退读取 `secrets.json`） |
| `CONSOLE_URL` | 空 | 通知消息中「打开控制台」跳转地址（优先级高于 `config/secrets.json`） |

### 接入外部 Android（可选）

系统通过标准 ADB（`screencap` / `screenrecord` / `input` / `am` / `dumpsys` + MAA `asst.connect`）操控设备，不绑定特定模拟器 SDK：

- **使用内置 ReDroid（默认）**：`docker-compose.yml` 已将 ADB 映射至 `127.0.0.1:5555`，开箱即用。
- **使用外部模拟器 / 其他安卓容器 / 真机**：
  1. 可移除 `docker-compose.yml` 中的 `redroid` 服务与 `/var/run/docker.sock` 挂载（注意：移除后网页面板的「启动/停止模拟器」按钮仅对容器生效的部分将不可用）。
  2. 推荐将外部设备的 ADB 端口转发或映射至宿主机 `127.0.0.1:5555`；若使用其他 `<IP>:<PORT>`，请同时设置 `ADB_TARGET=<IP>:<PORT>` 并在容器内先执行 `adb connect <IP>:<PORT>`（当前 `web_touch.py` 与 `ark_service_ctl.sh` 优先选择 `127.0.0.1:5555` 或 `adb devices` 中已在线的首个设备）。

---

## 定时调度与自动更新

### 自动运维任务

`entrypoint.sh` 在容器启动时会自动启动 `crond`，写入两条每日基础运维任务，并同步所有账号的业务定时：

- `04:30`：`/app/bin/update_maa.sh` —— 增量拉取 `MaaResource`，通过 `api.maa.plus` 检查并更新 MAA 核心（旧 `libMaaCore.so` 备份至 `maa/backup/`），并同步官方活动任务与在线关卡列表；网络受限时自动回退 `ghfast.top` 镜像。
- `04:45`：`/app/bin/update_arknights.sh` —— 分别检查官服与 B服最新 APK（含体积与 ZIP/Manifest 完整性校验），版本落后时使用 `adb install -r -d` 无损覆盖安装并回检版本号，随后运行 `dedup_bundles.py` 做双服 `.ab` 素材巡检；失败时通过 WxPusher SPT 告警。

手动执行示例：

```bash
docker exec -it ark_web_touch /app/bin/update_maa.sh
docker exec -it ark_web_touch /app/bin/update_maa.sh --sync-tasks-only
docker exec -it ark_web_touch /app/bin/update_arknights.sh --official --force
```

### 并发互斥与超时保护

- **单模拟器排他锁**：`bin/ark_service_ctl.sh` 与 `bin/maa_runner.py` 均使用文件锁（`flock`）。如果上一轮任务尚未结束，新触发的调度会安全跳过，不会强行抢占或导致串号。
- **超时与中止处理**：`ark_service_ctl.sh` 对单次流水线施加 `3000s`（50 分钟）硬超时；当任务收到 `SIGTERM`/`SIGINT`（超时或手动中止）时，`maa_runner.py` 会立即中止 MAA 任务链、跳过“任务完成”简报，并按退出策略收尾。

---

## 外网访问（可选：Cloudflare Tunnel）

家用宽带通常没有公网 IPv4，推荐使用 **Cloudflare Tunnel** 实现免端口映射的 HTTPS 外网访问：

1. 将域名（自有域名或免费二级域名）的 DNS 托管至 Cloudflare。
2. 登录 [Cloudflare Zero Trust](https://one.dash.cloudflare.com/) → **Networks → Tunnels** → **Create a Tunnel**，选择 Docker 部署方式获取 `<TOKEN>`。
3. 在宿主机运行 `cloudflared`（使用 `--network host` 或指向宿主机内网地址，确保能访问 `8090`）：

   ```bash
   docker run -d --name cloudflare_tunnel --restart=always --network host \
     cloudflare/cloudflared:latest tunnel --no-autoupdate run --token <你的_TOKEN>
   ```

4. 在 Tunnel 的 **Public Hostname** 中新增一条路由：`Type = HTTP`，`URL = http://127.0.0.1:8090`，绑定到你的子域名（如 `ark.example.com`）即可。

---

## 常见问题

**Q：启动 `redroid_arknights` 后黑屏、反复重启或 ADB 连不上？**
1. 检查宿主机是否已挂载 `/dev/binderfs`（`ls /dev/binderfs`）。
2. 检查 `docker-compose.yml` 中的渲染模式：如果注释了 `/dev/dri/*` 设备直通，必须把 `androidboot.redroid_gpu_mode=host` 改为 `guest`。
3. 首次冷启动需要 30–60 秒完成引导，可在容器内排查：
   ```bash
   docker exec -it ark_web_touch adb connect 127.0.0.1:5555
   docker exec -it ark_web_touch adb devices
   docker exec -it ark_web_touch adb shell getprop sys.boot_completed
   ```

**Q：为什么任务结束后 `redroid_arknights` 容器还在运行，没有被 `docker stop`？**
当前 `stop_emu` 的默认行为是**强杀游戏全部进程并发送熄屏键（`keyevent 223`）进入休眠**，而非频繁停止/重建 Android 容器——这是为了避免反复启停容器导致核显驱动或宿主系统不稳定。任务结束后 GPU 与游戏内存均已释放。

**Q：多账号如何避免串号和互相看到画面？**
- 切号由 MAA 原生触屏（`StartUp.account_name`）在已登录账号列表中按尾号/登录名切换，不覆盖游戏 `shared_prefs` 文件；每个账号的仓库、干员盒缓存按 `account_id` 独立存放在 `data/account_profiles/<acc_id>/` 与 SQLite 中。
- 投屏与触控接口按登录用户做归属校验，非管理员用户无法查看或操作正在运行他人任务的画面。

**Q：公招会不会误用加急券？**
不会。`maa_runner.py` 对公招任务固定设置 `expedite: False` / `expedited: False`，并按游戏日（每日 04:00 重置）严格统计 `daily_limit`（默认 4 次/天），配额用完后仅收取已完成干员和刷新词条，不再新开槽位。

**Q：保存定时任务时提示「时段冲突」？**
系统要求全服所有启用账号的定时班次间隔至少 **40 分钟**（支持跨午夜检测），避免多账号在同一模拟器上重叠。错开各账号的定时班次即可。

**Q：自动化托管是否有封号风险？**
本项目仅基于 MAA 做图像识别与模拟点击，不修改游戏客户端或内存数据，但任何自动化行为均存在理论风险，请合理控制日常频次并自行评估。

---

## 许可证与声明

- 开源协议：[MIT License](LICENSE)
- 致谢：核心自动化能力基于 [MaaAssistantArknights (MAA)](https://github.com/MaaAssistantArknights/MaaAssistantArknights)，无头 Android 环境基于 [ReDroid](https://github.com/remote-android/redroid-doc)，H.264 播放基于 [JMuxer](https://github.com/samirkumardas/jmuxer)。
- 免责声明：本项目仅供个人学习与低功耗自托管交流使用，使用前请自行确认遵守《明日方舟》相关用户协议。
