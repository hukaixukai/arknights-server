#!/bin/bash
set -Eeuo pipefail

# 若在宿主机执行且生产容器正在运行，转发至容器内执行
if [ ! -d "/app" ] && command -v docker >/dev/null 2>&1; then
    if docker ps --format '{{.Names}}' | grep -q '^ark_web_touch$'; then
        exec docker exec -i ark_web_touch /app/bin/update_maa.sh "$@"
    fi
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "/app" ]; then
    BASE_DIR="${ARK_BASE_DIR:-/app}"
elif [ -d "/vol1/docker/containers/arknights" ]; then
    BASE_DIR="${ARK_BASE_DIR:-/vol1/docker/containers/arknights}"
elif [ -d "$SCRIPT_DIR/../maa" ]; then
    BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
    BASE_DIR="${ARK_BASE_DIR:-/vol1/docker/containers/arknights}"
fi

MAA_DIR="$BASE_DIR/maa"
LOG_FILE="$MAA_DIR/update.log"
RESOURCE_REPO="${MAA_RESOURCE_REPO:-$MAA_DIR/MaaResource}"
CACHE_DIR="$MAA_DIR/cache"
mkdir -p "$MAA_DIR" "$CACHE_DIR"
git config --global --add safe.directory "*" 2>/dev/null || true

log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$LOG_FILE"
}

get_latest_tag() {
    python3 - <<'PY'
import json
import urllib.request

for base in (
    "https://api.maa.plus/MaaAssistantArknights/api",
    "https://api2.maa.plus/MaaAssistantArknights/api",
):
    try:
        request = urllib.request.Request(
            base + "/version/stable.json",
            headers={"User-Agent": "MaaAssistantArknights"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.load(response)
        version = data.get("version")
        if version:
            print(version)
            break
    except Exception:
        continue
PY
}

ensure_release_archive() {
    local tag="$1"
    local archive="$CACHE_DIR/MAA_${tag}-linux-x86_64.tar.gz"
    if [ ! -s "$archive" ]; then
        log "[+] 下载 MAA 发布包 $tag (首次或新版本，仅下载一次)..."
        if ! curl -L --fail --connect-timeout 10 -m 600 \
            "https://github.com/MaaAssistantArknights/MaaAssistantArknights/releases/download/${tag}/MAA-${tag}-linux-x86_64.tar.gz" \
            -o "$archive.part"; then
            curl -L --fail --connect-timeout 10 -m 600 \
                "https://ghfast.top/https://github.com/MaaAssistantArknights/MaaAssistantArknights/releases/download/${tag}/MAA-${tag}-linux-x86_64.tar.gz" \
                -o "$archive.part"
        fi
        mv "$archive.part" "$archive"
    fi
    printf '%s\n' "$archive"
}

# 托管前资源抢修：只同步官方活动任务，不更新核心和游戏客户端。
if [ "${1:-}" = "--sync-tasks-only" ]; then
    log "=== 托管前官方活动任务同步 ==="
    python3 "$BASE_DIR/bin/maa_resource_manager.py" sync-official-tasks --maa-dir "$MAA_DIR" --timeout 20
    log "[✔] 官方活动任务同步完成"
    exit 0
fi

log "=== 开始执行 MAA 自动更新 ==="

# ----------------- 1. 官方数据资源 -----------------
log "[1/3] 正在检查官方数据资源 (MaaResource)..."
if [ -d "$RESOURCE_REPO/.git" ]; then
    if ! git -C "$RESOURCE_REPO" pull --ff-only 2>&1 | tee -a "$LOG_FILE"; then
        log "[!] MaaResource 拉取失败，保留现有资源继续"
    fi
else
    if ! git clone --depth=1 https://github.com/MaaAssistantArknights/MaaResource.git "$RESOURCE_REPO" 2>&1 | tee -a "$LOG_FILE"; then
        git clone --depth=1 https://ghfast.top/https://github.com/MaaAssistantArknights/MaaResource.git "$RESOURCE_REPO" 2>&1 | tee -a "$LOG_FILE"
    fi
fi
if [ -d "$RESOURCE_REPO/resource" ]; then
    # 与桌面端一致：覆盖同名文件、不删除旧文件，资源包是增量内容。
    cp -r "$RESOURCE_REPO/resource/." "$MAA_DIR/resource/"
    log "[✔] 官方数据资源已增量同步"
fi

# ----------------- 2. 核心版本 -----------------
log "[2/3] 检查核心版本..."
LATEST_TAG="$(get_latest_tag || true)"
if [ -z "$LATEST_TAG" ]; then
    log "[!] 官方版本接口不可用，跳过核心更新"
else
    CURRENT_TAG="$(cat "$MAA_DIR/version.txt" 2>/dev/null | tr -d ' \r\n' || true)"
    if [ "$CURRENT_TAG" != "$LATEST_TAG" ]; then
        log "[+] 发现新核心 ($CURRENT_TAG -> $LATEST_TAG)，备份并更新..."
        mkdir -p "$MAA_DIR/backup"
        cp -f "$MAA_DIR/libMaaCore.so" "$MAA_DIR/backup/libMaaCore.so.bak" 2>/dev/null || true
        ARCHIVE="$(ensure_release_archive "$LATEST_TAG")"
        tar -xzf "$ARCHIVE" -C "$MAA_DIR/"
        printf '%s\n' "$LATEST_TAG" > "$MAA_DIR/version.txt"
        log "[✔] MAA 核心已升级至 $LATEST_TAG"
    else
        log "[✔] MAA 核心已是最新 ($LATEST_TAG)"
    fi
fi

# ----------------- 3. 官方活动任务与在线关卡列表 -----------------
log "[3/3] 同步官方活动任务并刷新在线关卡列表..."
python3 "$BASE_DIR/bin/maa_resource_manager.py" sync-official-tasks --maa-dir "$MAA_DIR" --timeout 30
ARK_BASE_DIR="$BASE_DIR" python3 - <<'PY_ACT' 2>&1 | tee -a "$LOG_FILE" || true
import os
import pathlib
import sys

base = os.environ.get("ARK_BASE_DIR", "")
if not base:
    base = "/app" if os.path.isdir("/app") else str(pathlib.Path(__file__).resolve().parent.parent)
sys.path.insert(0, os.path.join(base, "bin"))
try:
    import maa_config_adapter as m
    ok = m.refresh_stage_activity_cache("Official")
    print("[OK] 在线活动关卡列表已刷新落盘" if ok else "[!] 活动关卡列表刷新失败(保留旧缓存)")
except Exception as exc:
    print(f"[!] 活动关卡列表刷新异常: {exc}")
PY_ACT

log "=== MAA 自动更新检查完成 ==="
