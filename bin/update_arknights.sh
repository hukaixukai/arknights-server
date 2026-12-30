#!/bin/bash
set -o pipefail

# 若在宿主机执行且生产容器正在运行，转发至容器内执行
if [ ! -d "/app" ] && command -v docker >/dev/null 2>&1; then
    if docker ps --format '{{.Names}}' | grep -q '^ark_web_touch$'; then
        exec docker exec -i ark_web_touch /app/bin/update_arknights.sh "$@"
    fi
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "/app" ]; then
    BASE_DIR="${ARK_BASE_DIR:-/app}"
elif [ -d "/vol1/docker/containers/arknights" ]; then
    BASE_DIR="${ARK_BASE_DIR:-/vol1/docker/containers/arknights}"
elif [ -d "$SCRIPT_DIR/../bin" ]; then
    BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
else
    BASE_DIR="${ARK_BASE_DIR:-/vol1/docker/containers/arknights}"
fi
BIN_DIR="$BASE_DIR/bin"
COMPOSE_FILE="$BASE_DIR/docker-compose.yml"
ADB="$(command -v adb 2>/dev/null || echo /usr/bin/adb)"
DEVICE="${ADB_TARGET:-127.0.0.1:5555}"

# 使用完整现代浏览器 UA，避免被 B 站等 CDN WAF 按裸 "Mozilla/5.0" 误杀返回 403
BROWSER_UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
MIN_APK_BYTES=$((500 * 1024 * 1024))  # 500 MB 合理下限，防止 HTML 错误页或截断包混入

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
}

send_wxpusher_alert() {
    local summary="$1"
    local content="$2"
    python3 - "$BASE_DIR" "$summary" "$content" << 'PYEOF'
import json, os, sys, urllib.request
from pathlib import Path

base_dir, summary, content = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
spt = (os.getenv("WXPUSHER_SPT") or "").strip()
console_url = (os.getenv("CONSOLE_URL") or "").strip()
sec_file = base_dir / "config" / "secrets.json"
if sec_file.exists():
    try:
        sec = json.loads(sec_file.read_text(encoding="utf-8"))
        if not spt:
            for k in ("wxpusher_spt", "wxpusher_app_token"):
                v = (sec.get(k) or "").strip()
                if v.startswith("SPT_"):
                    spt = v
                    break
        if not console_url:
            console_url = (sec.get("console_url") or "").strip()
    except Exception:
        pass

if not spt:
    print("[!] 未配置 WxPusher SPT，跳过告警推送", file=sys.stderr)
    sys.exit(0)

payload = {
    "spt": spt,
    "summary": summary[:90],
    "content": content,
    "contentType": 3,
}
if console_url:
    payload["url"] = console_url

try:
    req = urllib.request.Request(
        "https://wxpusher.zjiecode.com/api/send/message/simple-push",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        if res.get("code") == 1000:
            print(f"[+] WxPusher 告警推送成功: {summary}")
        else:
            print(f"[!] WxPusher 告警返回异常: {res}", file=sys.stderr)
except Exception as exc:
    print(f"[!] WxPusher 告警推送失败: {exc}", file=sys.stderr)
PYEOF
}

get_pkg_version_name() {
    "$ADB" -s "$DEVICE" shell dumpsys package "$1" 2>/dev/null \
        | grep -i "versionName" | head -n 1 | awk -F'=' '{print $2}' | tr -d ' \r\n' || true
}

get_pkg_version_code() {
    "$ADB" -s "$DEVICE" shell dumpsys package "$1" 2>/dev/null \
        | grep -oE 'versionCode=[0-9]+' | head -n 1 | awk -F'=' '{print $2}' | tr -d ' \r\n' || true
}

verify_apk_file() {
    local apk_path="$1"
    local expected_size="${2:-0}"
    python3 - "$apk_path" "$expected_size" "$MIN_APK_BYTES" << 'PYEOF'
import os, sys, zipfile

path = sys.argv[1]
expected_size = int(sys.argv[2] or 0)
min_bytes = int(sys.argv[3])

if not os.path.isfile(path):
    print(f"文件不存在: {path}", file=sys.stderr)
    sys.exit(1)

size = os.path.getsize(path)
if size < min_bytes:
    print(f"文件过小 ({size} B < {min_bytes} B)，疑似错误页或下载截断", file=sys.stderr)
    sys.exit(1)

if expected_size > 0 and size != expected_size:
    print(f"文件大小与官方元数据不符 (实测 {size} B != 预期 {expected_size} B)", file=sys.stderr)
    sys.exit(1)

with open(path, "rb") as f:
    magic = f.read(4)
if magic != b"PK\x03\x04":
    print(f"文件头非 ZIP/APK 魔数 (got {magic!r})，拒绝安装", file=sys.stderr)
    sys.exit(1)

try:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "AndroidManifest.xml" not in names:
            print("APK 压缩包缺少 AndroidManifest.xml，拒绝安装", file=sys.stderr)
            sys.exit(1)
except Exception as exc:
    print(f"APK ZIP 结构损坏: {exc}", file=sys.stderr)
    sys.exit(1)

print(f"OK size={size}")
PYEOF
}

cleanup_bad_partial() {
    local part_path="$1"
    if [ ! -f "$part_path" ]; then
        return 0
    fi
    # 若残片非 ZIP 魔数 (例如 403/502 HTML 页面)，必须立刻清除，防止续传污染
    local ok
    ok=$(python3 - "$part_path" << 'PYEOF'
import sys
try:
    with open(sys.argv[1], "rb") as f:
        print("1" if f.read(4) == b"PK\x03\x04" else "0")
except Exception:
    print("0")
PYEOF
)
    if [ "$ok" != "1" ]; then
        log "[!] 清理损坏/非 APK 残片: $(basename "$part_path") ($(wc -c < "$part_path" 2>/dev/null || echo 0) bytes)"
        rm -f "$part_path" "${part_path}.aria2"
    fi
}

download_and_verify_apk() {
    local label="$1"
    local target_path="$2"
    local expected_size="$3"
    local referer="$4"
    shift 4
    local urls=("$@")

    local part_path="${target_path}.part"
    local part_dir part_name
    part_dir="$(dirname "$part_path")"
    part_name="$(basename "$part_path")"

    # 若正式文件已存在且校验完整，直接复用
    if [ -f "$target_path" ]; then
        if verify_apk_file "$target_path" "$expected_size" >/dev/null 2>&1; then
            log "[+] 本地已有完整校验通过的 ${label} APK，直接复用: $(ls -lh "$target_path" | awk '{print $5}')"
            return 0
        else
            log "[!] 检测到本地 ${label} APK 损坏或不完整，清理重下: $(basename "$target_path")"
            rm -f "$target_path"
        fi
    fi

    cleanup_bad_partial "$part_path"

    local idx=0
    for url in "${urls[@]}"; do
        [ -z "$url" ] && continue
        idx=$((idx + 1))
        log "[*] [${label}] 尝试下载源 #${idx}: $url"

        local dl_ok=false
        if command -v aria2c >/dev/null 2>&1; then
            local aria_args=(-x 16 -s 16 -k 1M -c --allow-overwrite=true --auto-file-renaming=false --max-tries=3 --retry-wait=3 --connect-timeout=15 --timeout=30 --header="User-Agent: $BROWSER_UA")
            [ -n "$referer" ] && aria_args+=(--header="Referer: $referer")
            if aria2c "${aria_args[@]}" --dir="$part_dir" -o "$part_name" "$url"; then
                dl_ok=true
            else
                log "[!] [${label}] aria2c 下载失败，清理异常残片后降级 curl -fSL 重试..."
                cleanup_bad_partial "$part_path"
            fi
        fi

        if [ "$dl_ok" != true ]; then
            local curl_args=(-fSL -C - --retry 3 --retry-delay 3 --connect-timeout 15 -A "$BROWSER_UA")
            [ -n "$referer" ] && curl_args+=(-e "$referer")
            if curl "${curl_args[@]}" "$url" -o "$part_path"; then
                dl_ok=true
            else
                log "[!] [${label}] curl 下载源 #${idx} 失败"
                cleanup_bad_partial "$part_path"
            fi
        fi

        if [ "$dl_ok" = true ]; then
            local verify_out
            if verify_out=$(verify_apk_file "$part_path" "$expected_size" 2>&1); then
                mv -f "$part_path" "$target_path"
                rm -f "${part_path}.aria2"
                log "[+] [${label}] 下载并校验通过 ($verify_out, $(ls -lh "$target_path" | awk '{print $5}'))"
                return 0
            else
                log "[!] [${label}] 下载源 #${idx} 文件校验失败: $verify_out，删除坏包并尝试下一源..."
                rm -f "$part_path" "${part_path}.aria2"
            fi
        fi
    done

    rm -f "$part_path" "${part_path}.aria2"
    log "[✘] [${label}] 所有下载源均失败或未通过完整性校验！"
    return 1
}

install_and_verify_apk() {
    local label="$1"
    local pkg="$2"
    local apk_path="$3"
    local target_ver="$4"
    local target_code="${5:-0}"

    log "[*] 执行 ${label} 覆盖安装: $(basename "$apk_path")..."
    local install_out
    if ! install_out=$("$ADB" -s "$DEVICE" install -r -d "$apk_path" 2>&1); then
        log "[✘] ${label} 覆盖安装失败: $install_out"
        return 1
    fi
    echo "$install_out"

    local new_ver new_code
    new_ver=$(get_pkg_version_name "$pkg")
    new_code=$(get_pkg_version_code "$pkg")
    log "[+] ${label} 安装后回检: versionName=${new_ver:-未知}, versionCode=${new_code:-未知}"

    if [ -n "$target_ver" ] && [ "$new_ver" != "$target_ver" ]; then
        if [ -n "$target_code" ] && [ "$target_code" -gt 0 ] 2>/dev/null && [ -n "$new_code" ] && [ "$new_code" -ge "$target_code" ] 2>/dev/null; then
            log "[✔] ${label} 覆盖安装回检通过 (versionCode=${new_code} >= ${target_code})"
            return 0
        fi
        log "[✘] ${label} 安装后版本回检不匹配 (实际 ${new_ver:-未知} != 目标 ${target_ver})！"
        return 1
    fi

    if [ -z "$new_ver" ]; then
        log "[✘] ${label} 安装后未能读取到已安装版本！"
        return 1
    fi

    log "[✔] ${label} 覆盖安装并回检成功！(${new_ver} / code=${new_code:-?})"
    return 0
}

log "=== 开始检查明日方舟多平台大版本更新 ==="

CHECK_OFFICIAL=true
CHECK_BILI=true
FORCE_UPDATE=false
SKIP_DEDUP=false

for arg in "$@"; do
    case "$arg" in
        --official) CHECK_BILI=false ;;
        --bilibili) CHECK_OFFICIAL=false ;;
        --force) FORCE_UPDATE=true ;;
        --skip-dedup) SKIP_DEDUP=true ;;
    esac
done

WAS_STOPPED=false
OVERALL_FAILED=0
FAIL_MESSAGES=()

ensure_emu_running() {
    if ! docker ps --filter "name=redroid_arknights" --filter "status=running" | grep -q redroid_arknights; then
        log "[*] 检测到模拟器处于休眠状态，正在按需启动以检查游戏版本..."
        WAS_STOPPED=true
        docker compose -p arknights -f "$COMPOSE_FILE" up -d redroid
        local max_retry=30
        local count=0
        while [ $count -lt $max_retry ]; do
            if "$ADB" connect "$DEVICE" >/dev/null 2>&1; then
                local boot_status
                boot_status=$("$ADB" -s "$DEVICE" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')
                if [ "$boot_status" = "1" ]; then
                    log "[+] 模拟器已就绪，ADB 正常连通"
                    break
                fi
            fi
            sleep 2
            count=$((count + 1))
        done
    else
        "$ADB" connect "$DEVICE" >/dev/null 2>&1 || true
    fi
}

ensure_emu_cleanup() {
    if [ "$WAS_STOPPED" = true ]; then
        log "[*] 检查/更新任务结束，将模拟器重新归位休眠以释放 4GB+ 内存与 GPU..."
        docker compose -p arknights -f "$COMPOSE_FILE" stop redroid >/dev/null 2>&1 || true
        "$ADB" disconnect "$DEVICE" >/dev/null 2>&1 || true
        log "[✔] 模拟器已安全休眠。"
    fi
}

trap ensure_emu_cleanup EXIT

ensure_emu_running

# ----------------- 1. 官方服 (HyperGryph) 检查与更新 -----------------
if [ "$CHECK_OFFICIAL" = true ]; then
    log "[+] 正在检查【官方服】客户端版本..."
    CURRENT_OFFICIAL_VER=$(get_pkg_version_name com.hypergryph.arknights)
    CURRENT_OFFICIAL_CODE=$(get_pkg_version_code com.hypergryph.arknights)
    log "[+] 官方服当前安装版本: ${CURRENT_OFFICIAL_VER:-未安装} (code=${CURRENT_OFFICIAL_CODE:-?})"

    OFFICIAL_CONF_VER=$(curl -s -m 10 -A "$BROWSER_UA" https://ak-conf.hypergryph.com/config/prod/official/Android/version 2>/dev/null \
        | python3 -c 'import sys,json
try: print(json.load(sys.stdin).get("clientVersion",""))
except Exception: print("")' 2>/dev/null | tr -d ' \r\n' || true)
    [ -n "$OFFICIAL_CONF_VER" ] && log "[+] 鹰角官方配置接口版本: $OFFICIAL_CONF_VER"

    URL1=$(curl -sL -r 0-0 -A "$BROWSER_UA" -w "%{url_effective}\n" -o /dev/null -m 15 https://ak.hypergryph.com/downloads/android_lastest 2>/dev/null | tr -d ' \r\n' || true)
    URL2=$(curl -sL -r 0-0 -A "$BROWSER_UA" -w "%{url_effective}\n" -o /dev/null -m 15 https://launcher.hypergryph.com/game/latest/GzD1CpaWgmSq1wew/1/1 2>/dev/null | tr -d ' \r\n' || true)

    OFFICIAL_URLS=()
    [[ "$URL1" == *".apk"* ]] && OFFICIAL_URLS+=("$URL1")
    [[ "$URL2" == *".apk"* && "$URL2" != "$URL1" ]] && OFFICIAL_URLS+=("$URL2")
    [ ${#OFFICIAL_URLS[@]} -eq 0 ] && OFFICIAL_URLS+=("https://ak.hypergryph.com/downloads/android_lastest")

    APK_NAME=$(basename "${OFFICIAL_URLS[0]}" | awk -F'?' '{print $1}')
    [[ "$APK_NAME" != *.apk ]] && APK_NAME="arknights-hg-${OFFICIAL_CONF_VER:-latest}.apk"
    log "[+] 官方 CDN 最新包名: $APK_NAME (候选源 ${#OFFICIAL_URLS[@]} 个)"

    NEED_OFFICIAL_UPDATE=false
    OFFICIAL_TARGET_VER="$OFFICIAL_CONF_VER"

    if [[ "$APK_NAME" =~ arknights-hg-([0-9]+)\.apk ]]; then
        CDN_RAW_VER="${BASH_REMATCH[1]}"
        OFFICIAL_TARGET_VER="${CDN_RAW_VER:0:1}.${CDN_RAW_VER:1:1}.${CDN_RAW_VER:2}"
        log "[+] 官方 CDN 最新版本为: $OFFICIAL_TARGET_VER"
    fi

    if [ "$FORCE_UPDATE" = true ]; then
        NEED_OFFICIAL_UPDATE=true
        log "[*] 官方服强制更新模式启用"
    elif [ -z "$CURRENT_OFFICIAL_VER" ]; then
        NEED_OFFICIAL_UPDATE=true
        log "[!] 检测到官方服未安装，准备下载安装..."
    elif [ -n "$OFFICIAL_TARGET_VER" ] && [ "$CURRENT_OFFICIAL_VER" != "$OFFICIAL_TARGET_VER" ]; then
        NEED_OFFICIAL_UPDATE=true
        log "[!] 检测到官方服版本落后 ($CURRENT_OFFICIAL_VER -> $OFFICIAL_TARGET_VER)，需要执行大更覆盖安装！"
    else
        log "[✔] 官方服客户端已是最新版本 ($CURRENT_OFFICIAL_VER)，无需重复安装。"
    fi

    if [ "$NEED_OFFICIAL_UPDATE" = true ]; then
        APK_PATH="$BASE_DIR/$APK_NAME"
        if download_and_verify_apk "官方服" "$APK_PATH" 0 "" "${OFFICIAL_URLS[@]}"; then
            if install_and_verify_apk "官方服" "com.hypergryph.arknights" "$APK_PATH" "$OFFICIAL_TARGET_VER" 0; then
                find "$BASE_DIR" -maxdepth 1 -name "arknights-hg-*.apk" ! -name "$(basename "$APK_PATH")" -delete 2>/dev/null || true
                rm -f "$BASE_DIR/arknights.apk" 2>/dev/null || true
            else
                OVERALL_FAILED=1
                FAIL_MESSAGES+=("官方服 (${CURRENT_OFFICIAL_VER:-未安装} -> ${OFFICIAL_TARGET_VER:-未知}): APK 安装或版本回检失败")
            fi
        else
            OVERALL_FAILED=1
            FAIL_MESSAGES+=("官方服 (${CURRENT_OFFICIAL_VER:-未安装} -> ${OFFICIAL_TARGET_VER:-未知}): APK 下载或完整性校验失败")
        fi
    fi
fi

# ----------------- 2. Bilibili 服检查与更新 -----------------
if [ "$CHECK_BILI" = true ]; then
    log "[+] 正在检查【Bilibili 服】客户端版本..."
    CURRENT_BILI_VER=$(get_pkg_version_name com.hypergryph.arknights.bilibili)
    CURRENT_BILI_CODE=$(get_pkg_version_code com.hypergryph.arknights.bilibili)
    log "[+] Bilibili 服当前安装版本: ${CURRENT_BILI_VER:-未安装} (code=${CURRENT_BILI_CODE:-?})"

    BILI_CONF_VER=$(curl -s -m 10 -A "$BROWSER_UA" https://ak-conf.hypergryph.com/config/prod/b/Android/version 2>/dev/null \
        | python3 -c 'import sys,json
try: print(json.load(sys.stdin).get("clientVersion",""))
except Exception: print("")' 2>/dev/null | tr -d ' \r\n' || true)
    [ -n "$BILI_CONF_VER" ] && log "[+] 鹰角 B 服配置接口版本: $BILI_CONF_VER"

    BILI_META=$(curl -sL -m 12 -A "$BROWSER_UA" "https://line1-h5-pc-api.biligame.com/game/detail/gameinfo?game_base_id=101772" 2>/dev/null \
        | python3 -c '
import sys, json, re
try:
    d = json.load(sys.stdin).get("data") or {}
except Exception:
    d = {}
l2 = (d.get("android_download_link2") or "").strip()
l1 = (d.get("android_download_link") or "").strip()
size = int(d.get("android_pkg_size") or 0)
ver_code = int(d.get("android_pkg_ver") or 0)
ver_name = ""
for u in (l2, l1):
    m = re.search(r"mrfz_([0-9]+\.[0-9]+\.[0-9]+)_", u)
    if m:
        ver_name = m.group(1)
        break
print(f"{ver_name}\t{ver_code}\t{size}\t{l2}\t{l1}")
' 2>/dev/null || true)

    IFS=$'\t' read -r BILI_TARGET_VER BILI_TARGET_CODE BILI_EXPECTED_SIZE BILI_URL2 BILI_URL1 <<< "$BILI_META"
    [ -z "$BILI_TARGET_VER" ] && BILI_TARGET_VER="$BILI_CONF_VER"
    BILI_TARGET_CODE="${BILI_TARGET_CODE:-0}"
    BILI_EXPECTED_SIZE="${BILI_EXPECTED_SIZE:-0}"

    BILI_URLS=()
    [ -n "$BILI_URL2" ] && BILI_URLS+=("$BILI_URL2")
    [ -n "$BILI_URL1" ] && [ "$BILI_URL1" != "$BILI_URL2" ] && BILI_URLS+=("$BILI_URL1")

    if [ ${#BILI_URLS[@]} -gt 0 ]; then
        log "[+] Bilibili 官方 CDN 候选链 ${#BILI_URLS[@]} 条 | 版本=${BILI_TARGET_VER:-未知} | code=${BILI_TARGET_CODE} | 预期大小=${BILI_EXPECTED_SIZE} B"

        NEED_BILI_UPDATE=false
        if [ "$FORCE_UPDATE" = true ]; then
            NEED_BILI_UPDATE=true
            log "[*] Bilibili 服强制更新模式启用"
        elif [ -z "$CURRENT_BILI_VER" ]; then
            NEED_BILI_UPDATE=true
            log "[!] 检测到 Bilibili 服未安装，准备下载安装..."
        elif [ -n "$BILI_TARGET_VER" ] && [ "$CURRENT_BILI_VER" != "$BILI_TARGET_VER" ]; then
            NEED_BILI_UPDATE=true
            log "[!] 检测到 Bilibili 服版本落后 ($CURRENT_BILI_VER -> $BILI_TARGET_VER)，需要执行大更覆盖安装！"
        elif [ "$BILI_TARGET_CODE" -gt 0 ] 2>/dev/null && [ -n "$CURRENT_BILI_CODE" ] && [ "$CURRENT_BILI_CODE" -lt "$BILI_TARGET_CODE" ] 2>/dev/null; then
            NEED_BILI_UPDATE=true
            log "[!] 检测到 Bilibili 服 versionCode 落后 ($CURRENT_BILI_CODE -> $BILI_TARGET_CODE)，需要执行大更覆盖安装！"
        else
            log "[✔] Bilibili 服客户端已是最新版本 ($CURRENT_BILI_VER / code=${CURRENT_BILI_CODE:-?})，无需重复安装。"
        fi

        if [ "$NEED_BILI_UPDATE" = true ]; then
            BILI_APK_NAME="arknights-bilibili-${BILI_TARGET_VER:-latest}.apk"
            BILI_APK_PATH="$BASE_DIR/$BILI_APK_NAME"
            if download_and_verify_apk "Bilibili服" "$BILI_APK_PATH" "$BILI_EXPECTED_SIZE" "https://www.biligame.com/detail/?id=101772" "${BILI_URLS[@]}"; then
                if install_and_verify_apk "Bilibili服" "com.hypergryph.arknights.bilibili" "$BILI_APK_PATH" "$BILI_TARGET_VER" "$BILI_TARGET_CODE"; then
                    find "$BASE_DIR" -maxdepth 1 -name "arknights-bilibili-*.apk" ! -name "$(basename "$BILI_APK_PATH")" -delete 2>/dev/null || true
                else
                    OVERALL_FAILED=1
                    FAIL_MESSAGES+=("Bilibili服 (${CURRENT_BILI_VER:-未安装} -> ${BILI_TARGET_VER:-未知}): APK 安装或版本回检失败")
                fi
            else
                OVERALL_FAILED=1
                FAIL_MESSAGES+=("Bilibili服 (${CURRENT_BILI_VER:-未安装} -> ${BILI_TARGET_VER:-未知}): APK 双源下载或完整性校验失败")
            fi
        fi
    else
        log "[✘] 未能从 Bilibili 官方 API 解析到下载直链！"
        if [ -n "$BILI_CONF_VER" ] && [ "$CURRENT_BILI_VER" != "$BILI_CONF_VER" ]; then
            OVERALL_FAILED=1
            FAIL_MESSAGES+=("Bilibili服 (${CURRENT_BILI_VER:-未安装} -> ${BILI_CONF_VER}): 未解析到官方下载直链")
        fi
    fi
fi

# ----------------- 3. 双服只读 .ab 素材安全去重共享 -----------------
if [ "$SKIP_DEDUP" != true ] && [ -f "$BIN_DIR/dedup_bundles.py" ]; then
    log "[+] 执行双服只读 .ab 素材安全去重与权限巡检..."
    python3 "$BIN_DIR/dedup_bundles.py" || log "[!] 素材去重执行异常（不影响客户端更新结果）"
fi

# ----------------- 4. 失败告警（正常静默） -----------------
if [ "$OVERALL_FAILED" -ne 0 ]; then
    ALERT_BODY="### ⚠️ 明日方舟大版本更新异常\n- **时间**: $(date '+%Y-%m-%d %H:%M:%S')\n"
    for msg in "${FAIL_MESSAGES[@]}"; do
        ALERT_BODY="${ALERT_BODY}- ${msg}\n"
    done
    ALERT_BODY="${ALERT_BODY}\n请查看 Debian \`/vol1/docker/containers/arknights/update_apk.log\` 或 \`cron.log\`。"
    send_wxpusher_alert "⚠️ 明日方舟客户端更新失败" "$(printf '%b' "$ALERT_BODY")"
    log "[✘] === 明日方舟版本检查结束（存在失败项） ==="
    exit 1
fi

log "=== 明日方舟版本检查全部完毕 ==="
exit 0
