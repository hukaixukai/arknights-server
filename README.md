# Arknights Self-Host Hub · 明日方舟多账号低功耗自托管系统

> **关键词**：明日方舟 / Arknights / 多账号托管 / 自动挂机 / 基建排班 / 公招 / MAA / MaaAssistantArknights / ReDroid / 无头安卓 / Docker / 自托管 / Self-Hosted / 低功耗小主机 / 软路由 / NAS / 内网穿透 / Cloudflare Tunnel / 微信通知

一个跑在 Linux 小主机上的明日方舟多账号自动托管系统。包含 Web 控制台、实时投屏、多账号隔离、定时任务调度，以及可选的微信通知。

---

## 目录

- [这是什么](#这是什么)
- [适合谁用](#适合谁用)
- [硬件与系统要求](#硬件与系统要求)
- [架构](#架构)
- [核心能力](#核心能力)
- [部署步骤](#部署步骤)
- [第一次使用](#第一次使用)
- [外网访问：免费域名 + Cloudflare Tunnel](#外网访问免费域名--cloudflare-tunnel)
- [常见问题 (FAQ)](#常见问题-faq)
- [未来规划](#未来规划)
- [贡献者](#贡献者)
- [许可证](#许可证)

---

## 这是什么

市面上的方舟托管方案通常分两类：一类是收费的云端托管，账号密码要交到别人手里；另一类是自己开着台式机跑模拟器，功耗高、常年不关机也不现实。

这个项目走第三条路：把整套托管跑在家里那台本来就 24 小时通电的小机器上。模拟器平时处于停止状态，只有到了你设定的时段才按需启动，跑完任务立刻释放内存。控制面板常驻内存约 20MB。

它不是某个现成工具的封装，而是把几个组件粘合起来的一套完整服务：

- 用 **ReDroid** 提供无头 Android 环境（直接跑在宿主内核上，比传统虚拟机轻得多）；
- 用 **MAA** 做图像识别和日常任务执行；
- 用 **ADB** 在两者之间传指令；
- 用**一个 Python 脚本**提供 Web 控制台、投屏和 API。

目标只有两个：省电，以及账号数据完全留在自己手里。

其中最有价值的一块是**基建排班**：你可以导入 MAA 格式的排班文件，自己决定每天换几次班、每次用哪些干员，系统到点自动登入执行。详见[核心能力](#核心能力)。

---

## 适合谁用

- 家里有一台常开的 Linux 小主机（软路由、迷你主机、NAS、工控机、旧笔记本都行）；
- 有多个方舟账号，或者需要帮亲友一起打理日常；
- 不想把游戏账密托管在第三方平台；
- 希望模拟器平时不占资源，只在需要时跑一下。

如果你只有一台主力电脑，平时就想随手点两下 MAA，那这个项目对你来说偏重了，直接用桌面版 MAA 更合适。

---

## 硬件与系统要求

平时（绝大多数时间）只有 Web 面板在跑，内存占用约 **20MB**，CPU 基本为 0。到定时任务时段才会拉起模拟器和 MAA，此时内存峰值约 **1.8–2.5GB**，CPU 占用约 15%–35%，任务结束后立刻回落。

**默认安装方式为 Docker Compose 部署**：仓库自带 `Dockerfile` 与 `docker-compose.yml`，一条命令即可拉起管理服务与无头安卓环境。

最低配置：

| 项目 | 要求 |
| --- | --- |
| CPU | 2 核及以上，64 位（x86_64 或 ARM64） |
| 内存 | 4GB（多账号建议 8GB） |
| 存储 | 25GB 以上可用空间（安卓镜像 + 游戏本体） |
| 系统 | Linux，内核 ≥ 5.4；使用内置 ReDroid 时需支持 `binderfs` |
| 其他 | Docker 与 Docker Compose；以及一个**能通过 ADB 连接的 Android 环境**（内置 ReDroid、外部模拟器、真机或其他 Linux 安卓容器均可） |

---

## 架构

整个系统像一条流水线，从上到下一共四层。理解这四层，就能理解它是怎么工作的。

```
  ┌─────────────────────────────────────────────────┐
  │  ① 你（浏览器 / 微信）                          │
  │     打开网页下指令、收通知                       │
  └───────────────────────┬─────────────────────────┘
                          │ 可选：家里没公网 IP 时，走 Cloudflare Tunnel
                          ▼
  ┌─────────────────────────────────────────────────┐
  │  ② Web 控制台  web_touch.py                     │
  │     面板 + 投屏 + API，常驻内存约 20MB           │
  └───────────────────────┬─────────────────────────┘
                          │ 到点自动唤醒
                          ▼
  ┌─────────────────────────────────────────────────┐
  │  ③ 调度大脑                                     │
  │     scheduler_guard.py  写 crontab、防时段撞车   │
  │     maa_runner.py       干活的流水线             │
  │     db.py               存账号和数据的 SQLite    │
  └───────────────────────┬─────────────────────────┘
                          │ 通过 ADB 发号施令
                          ▼
  ┌─────────────────────────────────────────────────┐
  │  ④ 执行环境（任意暴露 ADB 的 Android）           │
  │     内置 ReDroid 无头 Android 11 / 外部模拟器     │
  │     / Linux 安卓容器 / 真机                      │
  │     MAA 通过 ADB 图像识别、点按钮、跑任务         │
  └─────────────────────────────────────────────────┘
```

用一句话概括：**你在网页上设定排班 → 系统写好定时任务 → 到点自动唤醒 Android → MAA 通过 ADB 登录干活 → 干完存好数据、休眠 → 给你发条微信。**

各文件职责：

| 文件 | 作用 |
| --- | --- |
| `bin/web_touch.py` | 网页控制台、实时投屏、REST API |
| `bin/maa_runner.py` | 核心流水线：开会话、切号、装配 MAA 任务链 |
| `bin/scheduler_guard.py` | 生成系统 crontab、校验多账号时段冲突 |
| `bin/db.py` | SQLite 存取（账号、用户、公招计数、物资） |
| `bin/notifier.py` | 微信 / 邮件通知 |
| `bin/update_maa.sh` | 更新 MAA 特征库与核心库 |
| `bin/update_arknights.sh` | 更新游戏本体 APK |
| `bin/ark_service_ctl.sh` | 手动控制模拟器与流水线运行 |
| `docker-compose.yml` | 一个编排文件，同时定义无头 Android 容器与管理器容器 |
| `Dockerfile` | 构建管理器镜像（Arch + python / adb / docker / cron） |
| `entrypoint.sh` | 管理器容器入口：起 cron、写基底定时任务、拉起 Web 面板 |

---

## 暴露的接口与安卓连接方式

### 管理器暴露的接口

`ark_web_touch` 使用 `network_mode: host`，默认监听 **8090 端口**（环境变量 `PORT` 可改），即 `http://<宿主机IP>:8090`。它对外提供：

- **Web 控制台**：`web/index.html`、`web/login.html`（面板、实时投屏、账号与排班管理）。
- **HTTP API**（需要登录会话）：

| 类别 | 主要接口 |
| :--- | :--- |
| 认证与用户 | `/api/login`、`/api/logout`、`/api/auth_check`、`/api/register`、`/api/admin/overview`、`/api/admin/invite_code`、`/api/admin/user/delete` |
| 账号与排班 | `/api/accounts`、`/api/accounts/add`、`/api/accounts/update`、`/api/accounts/delete`、`/api/accounts/switch`、`/api/scheduler/timeline` |
| 任务与投屏 | `/api/task/start`、`/api/task/stop`、`/api/task/status`、`/api/maa/run`、`/api/maa/config`、`/api/maa/stages`、`/api/maa/timers`、`/api/emulator/start`、`/api/emulator/stop`、`/api/emulator_status`、`/screencap` |
| 基建与作战 | `/api/infrast_plans`、`/api/infrast_plans/upload`、`/api/infrast_plans/delete`、`/api/infrast_plan_info`、`/api/maa/copilot/*`、`/api/depot_full`、`/api/card_logs` |
| 通知 | `/api/notify/test`、`/api/ui/notifications`、`/api/ui/notifications/ack` |

> 面板默认只绑定到本机所在网络，若需外网访问，推荐用 Cloudflare Tunnel 指向 `localhost:8090`，不要把 8090 直接暴露到公网。

### 操作安卓的通道：ADB

管理器**不依赖特定模拟器 SDK，只通过 ADB 操作 Android**：

- `ADB_BIN`：adb 可执行文件路径，默认使用镜像内置的 `/usr/bin/adb`。
- `ADB_TARGET`：ADB 设备地址，默认 `127.0.0.1:5555`。启动时 `bin/maa_runner.py` 与 `bin/web_touch.py` 会执行 `adb devices`，优先匹配 `ADB_TARGET`，否则自动选取已连接的 `127.0.0.1:5555` 或第一个 `device` 状态设备；未发现设备时会尝试 `adb connect 127.0.0.1:5555`。
- 所有交互都走标准 ADB：`adb shell input / am / pm / dumpsys / screencap`、`adb exec-out screencap`、`adb root`，以及 MAA 的 `asst.connect(ADB_BIN, ADB_TARGET)`。

因此**只要对端 Android 暴露了 ADB，就能接入本系统**，不限于仓库自带的 ReDroid：

| Android 来源 | 接入方式 |
| :--- | :--- |
| 仓库自带 ReDroid（默认） | `docker-compose.yml` 将其 ADB 映射到 `127.0.0.1:5555`，管理器与它在同一 host 网络，无需额外配置 |
| 其他 Linux 安卓容器（如另一台 ReDroid / redroid-x） | 把该容器的 ADB 端口映射到宿主机（例如 `127.0.0.1:5556:5555`），在 `docker-compose.yml` 中将 `ADB_TARGET` 改为 `127.0.0.1:5556`；也可删除仓库里的 `redroid` 服务 |
| 外部模拟器 / 真机（网络 ADB） | 在对应设备开启 `adb tcpip 5555`，设置 `ADB_TARGET=<设备IP>:5555`，并确保管理器容器能访问该地址 |
| USB 连接的设备 | 将 USB 设备挂进管理器容器，`ADB_TARGET` 留空或设为 `emulator-5554` 等 `adb devices` 中的序列号 |

`docker.sock` 挂载**仅用于启停随仓库附带的 `redroid_arknights` 容器**（面板里的启动/休眠模拟器、自动更新时拉起模拟器）。若改用外部 Android，可以不挂 `/var/run/docker.sock` 并删除 `redroid` 服务，但面板中依赖 Docker 的「启动/停止模拟器」按钮将不可用；任务调度、ADB 操作与 MAA 流水线仍正常工作。

---

## 核心能力

### 1. 基建排班（最核心的功能）

直接导入 MAA 格式的排班文件（`.json`），自己决定两件事：

- **每天登入换班几次** —— 文件里有几个班次，就是每天登录几次。
- **每次换班用哪些干员** —— 每个班次里自由指定各房间的干员组合。

**排班文件从哪来？** 不用手写。推荐去 **[明日方舟一图流 · 基建排班生成器](https://ark.yituliu.cn/)** 生成：

1. 打开网站，找到「基建排班」相关工具；
2. 它提供图形化界面，可直接点选干员、安排班次时间，所见即所得；
3. 排好后一键导出成 MAA 格式的 `.json` 文件；
4. 把文件上传到本项目的「基建排班」即可。

当然，也可以直接用 MAA 自带的排班功能导出，或手动按下面的结构编写。

排班文件结构如下，每个 `plan` 是一个班次：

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
    },
    {
      "name": "晚",
      "period": [["16:00", "22:00"]],
      "rooms": { "...": "同上结构" }
    }
  ]
}
```

- `period`：该班次的生效时段。可以写多段，跨午夜的晚班写成 `[["22:00", "23:59"], ["00:00", "10:00"]]`。
- `rooms`：房间键为 `trading`（贸易）`manufacture`（制造）`power`（发电）`dormitory`（宿舍）`control`（中枢）`meeting`（会客）`hire`（人力）`processing`（加工）。

系统按 `period` 判断当前该跑哪个班次，并同步到系统 crontab，到点自动登入执行。仓库里 `config/default_plan.example.json` 是一份三班次示例，可直接改名使用。

> 也可以不写排班表：把基建模式选成 `daily_once`，每天固定一个时间点做一次原生一键轮换。

### 2. 理智作战机制

日常模式下，流水线跑完前面的任务后，会用剩余理智去刷关卡，规则如下：

- **保芯片库存**：系统会维持账号内芯片储备在一个基准数量，不会盲目耗尽。
- **剩余理智刷 1-7**：如果芯片够、且做完任务后还有剩余理智，默认去刷 1-7 关，把理智清空（`fallback_stage` 默认 `1-7`，可改）。

### 3. 作战模式与手动执行

作战有两种模式，在账号策略里切换：

- **日常模式**（`daily_depot_maintain`）：清完日常后按上面的规则刷 1-7。
- **活动模式**（`manual_stage`）：优先刷你指定的活动主关卡（例如 `CW-10`），剩余理智再刷兜底关卡。

**手动执行单个关卡**：面板上可以直接选一个关卡让系统立刻跑一遍，跑完模拟器保持运行，方便在左侧大屏核对结果。

### 4. 自动更新（MAA 与游戏本体）

两个脚本，可以设成每天定时跑：

- `bin/update_maa.sh` —— 拉取 MAA 特征库，并比对 GitHub 最新 Release，有新版就热替换核心库（旧版备份到 `maa/backup/`）。
- `bin/update_arknights.sh` —— 探测官方 CDN 的最新游戏版本号，与模拟器内已装版本比对，不一致就下载并用 `install -r` 无损覆盖安装，**保留登录凭据**，完成后推送通知。

两者都会在需要时自动拉起模拟器、结束后归位休眠。配置方法见[定时任务与自动更新](#5-定时任务与自动更新可选推荐)。

### 5. 班次调度与抢占

每个班次有**统一的 1 小时执行上限**（可用环境变量 `ARK_TASK_MAX_SECONDS` 调整）。时间一到，无论任务是否跑完都会终止，把模拟器让给下一班。

- **班次交接**：假如 15:00 的班次到 16:00 还没跑完，16:00 的新班次会**礼貌地请求旧班次退出**（先发 SIGTERM，给它 90 秒收尾），然后接管执行，而不是简单地放弃。这样即使某一班卡住，也不影响后续班次。
- **被顶号处理**：收到超时/终止信号时，系统会**判定为账号被人顶号**，直接放弃当前任务——不重试、不接续，也**不会发出"任务完成"的简报**（避免误报）。
- **日志留痕**：上述两种情况都会在日志中明确记录，便于事后排查。

### 6. 其他能力

- **账号隔离**：每个账号独立的 `shared_prefs` 存档，登录态互不污染。
- **全局统一切换**：投屏、排班、关卡、物资全部跟随右上角账号下拉框联动。
- **公招限额**：每天按配额消耗招聘许可、拉满 9 小时；配额用尽只收干员刷词条，**禁用加急券**。
- **物资与芯片看板**：同步合成玉、源石、龙门币、固源岩及 14 种职业芯片。
- **通知推送**：任务结束生成 Markdown 报告，支持 WxPusher（微信）与邮件。
- **防时段冲突**：账号时段间隔小于 60 分钟会被拦截，避免多账号抢占同一模拟器。
- **外网访问（可选）**：家里没公网 IP 时，可用 Cloudflare Tunnel 免费穿透，详见[外网访问](#外网访问免费域名--cloudflare-tunnel)。

---

## 部署步骤

### 1. （仅内置 ReDroid 需要）启用内核 binderfs 支持

如果使用仓库自带的 ReDroid 容器，它依赖内核的 `binderfs`。先检查：

```bash
ls -l /dev/binderfs
```

若不存在，手动加载并挂载：

```bash
sudo modprobe binder_linux
sudo mkdir -p /dev/binderfs
sudo mount -t binder binder /dev/binderfs
```

需要开机自动执行的话，把上面三行写进 `/etc/rc.local`。

> 如果你打算接入**已有的外部 Android**（模拟器、其他 Linux 安卓容器或真机），可以跳过这一步，并删除 `docker-compose.yml` 中的 `redroid` 服务。

### 2. 克隆项目并生成配置

把仓库克隆到宿主机上任意固定目录（后面所有路径都相对该目录，无需修改 `docker-compose.yml`）：

```bash
git clone https://github.com/hukaixukai/arknights-server.git
cd arknights-server

cp config/accounts.example.json config/accounts.json
cp config/system_settings.example.json config/system_settings.json
cp config/users.example.json config/users.json
cp config/secrets.example.json config/secrets.json
cp config/default_plan.example.json config/default_plan.json
```

然后按注释填写 `config/*.json`。管理员的密码哈希可以这样生成：

```bash
python3 -c "import hashlib; print(hashlib.sha256('你的密码'.encode()).hexdigest())"
```

把输出填进 `users.json` 的 `password_hash`。`accounts.example.json` 里的 `infrast.plan_file` 指向 `default_plan.json`，即上面复制出的示例三班次排班表，也可以替换成自己导出的排班文件。

`config/secrets.json` 用于集中存放全局敏感项（如 WxPusher 应用 Token、通知里「打开控制台」按钮指向的地址），避免密钥硬编码进源码。也可以改用同名大写环境变量覆盖（`WXPUSHER_APP_TOKEN`、`CONSOLE_URL`），环境变量优先级更高。

> 注意：`config/` 下的真实配置文件（`accounts.json`、`users.json`、`secrets.json` 等）已在 `.gitignore` 中排除，不会被提交。`users.example.json` 里预置了一个随机生成的管理员密码，请按上面的命令换成自己的。

### 3. Docker 部署（默认安装方式，一条命令启动）

仓库用 `docker-compose.yml` 编排两个容器：

| 容器 | 镜像 | 职责 |
| --- | --- | --- |
| `redroid_arknights` | `erstt/redroid:11.0.0_ndk_ChromeOS` | 无头 Android 11，通过 ADB 暴露给管理器（可替换为外部 Android） |
| `ark_web_touch` | `arknights-manager:latest`（由 `Dockerfile` 本地构建） | Web 控制台 + 调度器 + MAA 执行器（Arch 基础镜像，内置 python / adb / docker / cron） |

在项目目录执行：

```bash
docker compose up -d --build
```

首次部署后**手动执行一次 MAA 更新**（拉取 `asst` Python 绑定与特征库；否则当天 04:30 定时更新之前，任务会因缺少 `asst` 失败）：

```bash
docker exec -it ark_web_touch /app/bin/update_maa.sh
```

之后浏览器打开 `http://<小主机IP>:8090` 即可访问。

**为什么是双容器而不是把安卓塞进同一个容器？** Android 容器需要 `privileged` 与 `binderfs` 设备，必须独立运行；管理器容器只通过 ADB 与它通信，必要时才通过 `/var/run/docker.sock` 控制其启停。管理器采用 `network_mode: host` + `pid: host`，以便在同一网络命名空间里 `adb connect 127.0.0.1:5555`，并用 `pid: host` 精准回收残留子进程。

`docker-compose.yml` 的关键挂载（全部使用相对路径，跟着仓库目录走）：

- `./:/app:rw` → 管理器容器的代码与配置目录；
- `./data:/data` 与 `./data:/app/data:rw` → Android 容器的 `/data`、账号存档与运行数据；
- `/dev/binderfs` → 内置 ReDroid 的 binder 依赖（见第 1 步）；
- `/var/run/docker.sock` → 仅用于启停内置 `redroid` 容器；
- GPU 直通 `/dev/dri/*` 默认注释掉，有核显且路径匹配时可取消注释。

> ADB 已内置于管理器镜像（`android-tools`），**无需把宿主机的 adb 映射进容器**。若接入外部 Android，改 `docker-compose.yml` 里的 `ADB_TARGET` 即可，详见[暴露的接口与安卓连接方式](#暴露的接口与安卓连接方式)。

### 4. 目录结构

```
arknights-server/                     # 项目目录（整体挂载为管理器的 /app）
├── bin/                              # 全部 Python 脚本与 shell 工具
├── config/                           # 账号、用户、密钥等配置（真实文件不入库）
│   ├── accounts.json                 #   账号与排班
│   ├── users.json                    #   登录用户与密码哈希
│   ├── secrets.json                  #   全局密钥（WxPusher Token 等）
│   ├── default_plan.json             #   基建排班表
│   └── arknights.db                  #   SQLite 运行时数据库（自动生成）
├── web/                              # 控制台前端页面
├── data/                             # Android 数据与账号存档（自动生成）
├── maa/                              # MAA 核心与特征库（自动下载/更新）
├── docker-compose.yml
├── Dockerfile
└── entrypoint.sh
```

提交到 GitHub 的只有代码、示例配置与编排文件；`config/` 下的真实配置、`maa/` 与 `data/` 下的下载产物和运行数据都被 `.gitignore` 排除。

### 5. 定时任务与自动更新（可选，推荐）

管理器容器启动时（`entrypoint.sh`）会做两件事：写入两条**基底定时任务**（每天 `04:30` 更新 MAA、`04:45` 更新游戏本体），并按各账号的排班时间自动同步业务 crontab。所以**日常无需手动编辑 crontab**，在账号策略里设定好执行时段即可。

基底任务默认已包含自动更新，无需额外配置。如果想改成别的时间，直接编辑 `entrypoint.sh` 里的 `CRON_BASE` 段；也可以进容器手动执行：

```bash
docker exec -it ark_web_touch /app/bin/update_maa.sh                # 更新 MAA 特征库与核心库
docker exec -it ark_web_touch /app/bin/update_arknights.sh          # 检查并更新游戏本体
docker exec -it ark_web_touch /app/bin/update_arknights.sh --force  # 强制重新下载安装包
```

**更新逻辑说明：**

| 脚本 | 更新对象 | 版本判断方式 |
| --- | --- | --- |
| `update_maa.sh` | MaaResource 特征库 + MaaCore 核心库 | 比对 GitHub Release 最新 tag 与本地 `maa/version.txt` |
| `update_arknights.sh` | 明日方舟游戏本体 APK | 解析官方 CDN 包名中的版本号，与 `dumpsys package` 读取的已装版本比对 |

两个脚本都不会影响已保存的登录态：游戏用 `install -r`（覆盖安装 + 保留数据），MAA 只替换核心库并备份旧版。

> 提示：如果服务器访问 GitHub 较慢，可以把 `update_maa.sh` 里的下载地址换成 GitHub 加速镜像（在 URL 前拼 `https://ghfast.top/`），脚本内已用注释标出可替换的位置。

---

## 第一次使用

服务起来后，按这个顺序走一遍，就能从零跑通一个账号：

**1. 登录面板**
浏览器打开 `http://<小主机IP>:8090`，用 `config/users.json` 里设置的管理员账号登录。

**2. 添加账号**
进入「托管账号管理」，点「+ 新增托管账号」，填游戏账号标识（官服填手机号尾号、B服填登录名）与备注名，选择平台（官服 / B服）。
系统**不保存任何游戏账密**：请在左侧投屏里用触屏手动登录该账号一次；之后切换账号由 MAA 通过触屏点击账号列表完成，不读写任何游戏配置文件。

**3. 准备排班文件**
去 [明日方舟一图流](https://ark.yituliu.cn/) 用图形化界面点选干员、排好班次，导出 MAA 格式的 `.json`，再从面板上传到「基建排班」。（也可以直接用 `config/default_plan.example.json` 改名。）文件里几个班次，系统就会每天登入几次。

**4. 设定策略**
在「托管账号策略」里设定：

- 每天的执行时段（例如 `10:00` / `16:00` / `22:00`）——这些时段会决定系统几点自动登号。
- 基建排班文件。
- 作战模式（日常 / 活动）与关卡。
- 公招每日上限、通知渠道等。

保存后，系统会自动把这些时段写进系统 crontab。

**5. 试跑一次**
回到「实时交互投屏」，点一下手动执行「全套日常」，观察模拟器被拉起、账号登录、任务依次执行。跑完可以在「物资与运行看板」看到最新的物资与芯片数据。

**6. 之后就交给它**
确认试跑正常，就不用再管了。系统会在你设定的时段自动唤醒、执行、退出，并把每日简报推送到你的微信 / 邮箱。

> 想单刷某个关卡，可以直接在面板上选关卡立刻执行，跑完模拟器保持运行，方便在大屏核对结果。

---

## 外网访问：免费域名 + Cloudflare Tunnel

家用宽带一般没有公网 IPv4，也不建议在路由器上开端口映射。推荐组合是：**免费二级域名 + Cloudflare 托管解析 + Cloudflare Tunnel 穿透**，全程零成本。

### 获取免费域名

1. 打开 [DNSHE（https://my.dnshe.com/）](https://my.dnshe.com/)，用 GitHub 账号登录；
2. 在控制台领取一个免费二级域名（例如 `xxx.cc.cd`）；
3. 把域名的 NS 记录指向 Cloudflare，交给 Cloudflare 免费托管。

> 如果已有付费域名（阿里云 / 腾讯云 / NameSilo 等），同样可以把 NS 改到 Cloudflare。

### 用 Cloudflare Tunnel 穿透

1. 登录 [Cloudflare Zero Trust](https://one.dash.cloudflare.com/)；
2. 进入 **Networks → Tunnels**，点击 **Create a Tunnel**，起个名字（如 `ark-tunnel`）；
3. 选择 Docker 部署，复制生成的命令，在小主机上后台运行：

   ```bash
   docker run -d --name cloudflare_tunnel --restart=always \
     cloudflare/cloudflared:latest tunnel --no-autoupdate run --token <你的_TOKEN>
   ```

4. 在 **Public Hostname** 标签页添加一条路由：
   - **Subdomain**：`ark`（或任意前缀）
   - **Domain**：选择上一步托管进来的域名
   - **Type**：`HTTP`
   - **URL**：`localhost:8090`
5. 保存。之后手机访问 `https://ark.你的域名` 即可。

这样做的好处：不需要公网 IP，不需要端口映射，HTTPS 证书由 Cloudflare 自动签发，且个人免费额度完全够用。

---

## 常见问题 (FAQ)

### 部署相关

**Q：容器起来了，但 ADB 连不上模拟器（`adb devices` 为空）？**

先确认容器状态，并在管理器容器内测试连接（adb 内置在管理器镜像里，不必装在宿主机）：
```bash
docker ps | grep redroid
docker exec -it ark_web_touch adb connect 127.0.0.1:5555
docker exec -it ark_web_touch adb devices
```
常见原因有三个：
- 内核 `binderfs` 没挂载成功（见[部署步骤](#部署步骤)第 1 步，检查 `ls /dev/binderfs`）；
- `redroid` 容器启动后需要等待 30-60 秒系统才完成开机，用 `docker exec ark_web_touch adb shell getprop sys.boot_completed` 确认返回 `1`；
- 管理器容器的 `ADB_TARGET` 环境变量或 `docker-compose.yml` 端口映射与实际不符。

**Q：`docker compose up` 报错找不到镜像 `arknights-manager:latest`？**

管理器镜像由仓库里的 `Dockerfile` 本地构建，直接用 `--build` 启动即可：

```bash
docker compose up -d --build
```

**Q：需要 GPU 硬件加速吗？没有独显能跑吗？**

不是必需。`docker-compose.yml` 里 GPU 直通（`/dev/dri/*`）默认已注释，ReDroid 直接走软件渲染；若你的宿主机有匹配的核显设备，取消 `devices` 两行注释即可开启硬件加速。

**Q：能不跑仓库自带的 ReDroid，接我已有的模拟器或 Linux 安卓容器吗？**

可以。管理器只通过 **ADB** 操作 Android，不绑定具体模拟器：把外部 Android 的 ADB 端口暴露出来（如 `127.0.0.1:5556` 或 `<设备IP>:5555`），然后在 `docker-compose.yml` 里把 `ADB_TARGET` 改成该地址，并删除 `redroid` 服务即可。注意面板里依赖 Docker 的「启动/停止模拟器」按钮只适用于内置 ReDroid，详见[暴露的接口与安卓连接方式](#暴露的接口与安卓连接方式)。

**Q：两个容器分别是什么？为什么不能合并成一个？**

`redroid_arknights` 是无头 Android（需 `privileged` + `binderfs` 设备），`ark_web_touch` 是 Web 管理器（需挂载 `docker.sock` 去启停内置安卓容器、`pid: host` 去回收残留进程）。两者权限与生命周期不同，分开跑更干净、也便于各自重启。若使用外部 Android，可只保留 `ark_web_touch`。

**Q：为什么任务跑完模拟器就关了？我想一直开着。**

这是刻意设计——平时不占资源。如果确实想常驻，把账号配置里的 `on_complete` 从 `stop_emu` 改成其他值（或不自动停止），但注意会持续占用约 1.8-2.5GB 内存。

### 账号相关

**Q：基建每天换几次班、用哪些干员，能自己定吗？**

可以，这也是本项目最主要的功能。导入 MAA 格式的排班文件即可：文件里每个 `plan` 是一个班次，班次数量决定每天登入换班的次数；每个班次的 `rooms` 里自由指定各房间的干员。系统按 `period` 时间段自动选择对应班次并同步到 crontab，到点自动执行。不写排班表也可以，用 `daily_once` 模式每天固定一个时间点做一次原生轮换。

**Q：排班文件要自己写 JSON 吗？**

不用。[明日方舟一图流](https://ark.yituliu.cn/) 有图形化的基建排班生成器，点选干员、安排时段，导出就是 MAA 格式的 `.json`，直接上传即可。也可以直接用 MAA 自带的排班功能导出。

**Q：多个账号会不会串号？**

不会。每个账号使用独立的 `shared_prefs` 存档（存在 `data/account_profiles/`），登录态物理隔离。这是本项目专门处理的核心问题。首次添加账号时会自动完成登录态导出。

**Q：公招的加急券怎么保证不被乱用？**

代码里对公招任务固定设置了 `expedited: False`，且受 `daily_limit` 控制（默认 4 次/天）。配额用尽后只收干员、刷词条，不再消耗招聘许可。相关逻辑在 `bin/maa_runner.py`。

**Q：新增账号时提示"时段冲突"？**

系统要求不同账号的执行时段间隔至少 60 分钟，避免模拟器同时被多个任务抢占。调整排班时间错开即可。

### 网络相关

**Q：没有公网 IP，能在外面访问面板吗？**

可以，用 Cloudflare Tunnel，见[外网访问](#外网访问免费域名--cloudflare-tunnel)章节。全程免费，不需要端口映射。

**Q：Cloudflare Tunnel 和直接端口映射哪个好？**

强烈建议用 Tunnel。端口映射会把内网服务直接暴露在公网，容易被扫描；Tunnel 是主动向外建立连接，还自带 HTTPS。

### 其他

**Q：这个和直接用桌面版 MAA 有什么区别？**

桌面版 MAA 适合单账号、有人看着用。本项目的价值在多账号 + 无人值守 + 低功耗自托管。只有一台主力电脑、单账号的话，直接用桌面版 MAA 就行。

**Q：会封号吗？**

本项目只是自动化执行日常，不修改游戏数据、不使用外挂。但任何自动化都存在理论风险，请自行评估。建议合理安排任务频率，不要 24 小时不间断运行。

---

## 未来规划

当前架构把调度层和执行层分开了，MAA 只是执行层的一个实现。

后续计划探索**把 Mover 套进这个框架**，用 Mover 替代或配合 MAA 专门处理基建工作（跑单、无人机加速等），以提升基建收益。这目前只是方向，取决于 Mover 的接口成熟度，不一定落地。

---

## 贡献者

- **主要作者**：[hukaixukai](https://github.com/hukaixukai)
- **第二作者**：Gemini
- **第三作者**：DeepSeek

这是一个 **100% Vibe Coding** 项目。整套系统的设计、编码、调试和排障都在云端工作台中与 AI 结对完成——从无头 Android 容器适配、官方 SDK 登录态隔离，到公招限额算法和 Web 控制台交互，均是如此。Gemini 与 DeepSeek 分别在不同阶段参与了架构推演、代码生成与文档打磨。

---

## 许可证

[MIT License](LICENSE)。使用前请自行确认符合《明日方舟》最终用户协议。