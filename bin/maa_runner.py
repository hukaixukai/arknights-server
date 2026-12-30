#!/usr/bin/env python3
import os
import sys
import time
import json
import html
import signal
import shutil
import datetime
import pathlib
import subprocess
import re
import fcntl
import tempfile
import threading
import xml.etree.ElementTree as ET
import notifier
import db
import hypergryph_guard
import maa_resource_manager
from maa_fight_policy import build_daily_fight_specs, extract_stage_code, resolve_stage_plan, verify_fight_stage, verify_fight_task_settlements
from maa_task_overrides import build_task_overrides

# 强制统一时区为北京时间，确保周计划判定、公招 04:00 刷新、基建时间轮换等
# 与游戏日一致 (避免容器默认 UTC 导致选班/周计划错位)
os.environ.setdefault("TZ", "Asia/Shanghai")
try:
    time.tzset()
except Exception:
    pass

def find_adb():
    candidate = shutil.which("adb")
    if candidate:
        return candidate
    local_adb = pathlib.Path.home() / ".local" / "bin" / "adb"
    if local_adb.exists():
        return str(local_adb)
    return "adb"

# 被顶号 / 超时抢占标志。
# 当收到 SIGTERM（通常由 timeout 到点触发，意味着账号被顶号或占用超时），
# 置位该标志，主循环检测到后立即放弃整个任务，不重试、不接续。
_KICKED_OUT = False


def _handle_termination(signum, frame):
    global _KICKED_OUT
    _KICKED_OUT = True
    print(f"\n[!] 收到终止信号 (signal={signum})，判定为账号被顶号或班次超时，准备放弃当前任务...", flush=True)


signal.signal(signal.SIGTERM, _handle_termination)
signal.signal(signal.SIGINT, _handle_termination)

BASE_DIR = pathlib.Path(os.getenv("ARK_BASE_DIR", str(pathlib.Path(__file__).resolve().parent.parent)))
DEFAULT_ADMIN_USER = os.getenv("DEFAULT_ADMIN_USER", "admin")
BIN_DIR = BASE_DIR / "bin"
MAA_DIR = BASE_DIR / "maa"
PYTHON_DIR = MAA_DIR / "Python"
INFRAST_DIR = MAA_DIR / "infrast"
# MAA 资源增量覆盖目录：用于修正上游 MaaResource 与当前游戏 UI 失配的资源。
# 该目录独立于 maa/resource/，每日 update_maa.sh 覆盖基准资源时不会清除它。
MAA_RESOURCE_OVERRIDE_DIR = MAA_DIR / "resource_override"
CONFIG_DIR = BASE_DIR / "config"
ACCOUNTS_FILE = CONFIG_DIR / "accounts.json"
DEPOT_FILE = MAA_DIR / "data" / "DepotData.json"
OPER_BOX_FILE = MAA_DIR / "data" / "OperBoxData.json"
EVENT_6STAR_FILE = pathlib.Path(os.getenv("EVENT_6STAR_FILE", str(BASE_DIR / "data" / "recruit_6star_event.json")))
COMPOSE_FILE = BASE_DIR / "docker-compose.yml"
# 容器由 compose 项目 arknights 创建；在 /app 目录下默认项目名会变成 "app"，
# 导致 docker compose stop/up 静默失效 (模拟器永远停不掉)。显式指定项目名修复。
COMPOSE_PROJECT = os.getenv("COMPOSE_PROJECT_NAME", "arknights")


def compose_cmd(*args):
    """构造带显式项目名的 docker compose 命令。"""
    return ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", str(COMPOSE_FILE)] + list(args)

ADB_BIN = os.getenv("ADB_BIN", find_adb())
def get_live_adb_target():
    fixed_target = os.getenv("ADB_TARGET", "127.0.0.1:5555")
    try:
        out = subprocess.check_output([ADB_BIN, "devices"], text=True)
        devices = [x.split()[0] for x in out.splitlines() if "\tdevice" in x]
        if fixed_target in devices:
            return fixed_target
        if "127.0.0.1:5555" in devices:
            return "127.0.0.1:5555"
        if devices:
            return devices[0]
        subprocess.run([ADB_BIN, "connect", "127.0.0.1:5555"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        out2 = subprocess.check_output([ADB_BIN, "devices"], text=True)
        devices2 = [x.split()[0] for x in out2.splitlines() if "\tdevice" in x]
        if fixed_target in devices2:
            return fixed_target
        if devices2:
            return devices2[0]
    except Exception:
        pass
    return fixed_target
    return fixed_target

ADB_TARGET = get_live_adb_target()

PROFILES_DIR = BASE_DIR / "data" / "account_profiles"
LOCK_FILE_PATH = pathlib.Path("/tmp/ark_runner.lock")
_LOCK_FILE_HANDLE = None

def acquire_runner_lock():
    global _LOCK_FILE_HANDLE
    if _LOCK_FILE_HANDLE is not None:
        return False
    try:
        LOCK_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle = open(LOCK_FILE_PATH, "a+")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_FILE_HANDLE = handle
        _LOCK_FILE_HANDLE.seek(0)
        _LOCK_FILE_HANDLE.truncate()
        _LOCK_FILE_HANDLE.write(f"{os.getpid()}|{time.time()}\n")
        _LOCK_FILE_HANDLE.flush()
        return True
    except (BlockingIOError, IOError):
        return False

def release_runner_lock():
    global _LOCK_FILE_HANDLE
    if _LOCK_FILE_HANDLE:
        try:
            fcntl.flock(_LOCK_FILE_HANDLE, fcntl.LOCK_UN)
            _LOCK_FILE_HANDLE.close()
        except Exception:
            pass
        _LOCK_FILE_HANDLE = None

def get_account_dir(acc_id):
    d = PROFILES_DIR / acc_id
    d.mkdir(parents=True, exist_ok=True)
    return d

def get_account_depot_file(acc_id):
    return get_account_dir(acc_id) / "DepotData.json"

def get_account_oper_box_file(acc_id):
    return get_account_dir(acc_id) / "OperBoxData.json"

def get_account_6star_event_file(acc_id):
    return get_account_dir(acc_id) / "recruit_6star_event.json"

def normalize_switch_key(raw):
    """
    将用户/账号记录中的切换标识归一化为 MAA 可用的匹配串：
    官服取纯数字尾号 (末 4 位)；非数字标识 (如 B 服用户名) 原样返回。
    """
    raw = str(raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 4:
        return digits[-4:]
    return raw

def get_account_switch_key(account):
    """
    计算用于 MAA 触屏账号切换 (StartUp.account_name) 的匹配标识。
    MAA 仅支持切换至设备已登录过的账号，用登录名唯一子串匹配:
      官服: 输入尾号(如 4567) 即可匹配 123****4567
    这里优先用纯数字尾号；账号标识本身非数字 (如 B 服的 用户名) 则原样返回。
    """
    return normalize_switch_key(account.get("account_name", ""))

def get_device_active_account_key(pkg="com.hypergryph.arknights"):
    """
    只读探测设备当前实际登录的账号标识 (不修改任何文件)。
    优先官方 SDK USER_CACHE 的 phone 尾号 (按 lastLoginTime 取最新登录账号)；
    SDK 为空时回退游戏 playerprefs 的 HGSDKV2_USERNAME。读取失败返回 ""。
    """
    try:
        ensure_adb_root()
    except Exception:
        pass

    if "bilibili" in pkg:
        try:
            res_bili = subprocess.run(
                [ADB_BIN, "-s", ADB_TARGET, "shell",
                 f"sqlite3 /data/data/{pkg}/databases/users.db 'SELECT username, uname FROM users ORDER BY last_login DESC LIMIT 1' 2>/dev/null || true"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
            out = (res_bili.stdout or "").strip()
            if out:
                parts = out.split("|")
                uname = parts[0] or (parts[1] if len(parts) > 1 else "")
                digits = re.sub(r"\D", "", uname)
                return digits[-4:] if len(digits) >= 4 else uname
        except Exception:
            pass
        return ""

    try:
        res = subprocess.run(
            [ADB_BIN, "-s", ADB_TARGET, "shell",
             f"cat /data/data/{pkg}/shared_prefs/HypergryphSdkPreferences.xml 2>/dev/null || true"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        xml_content = res.stdout or ""
        m = re.search(r'name="USER_CACHE"[^>]*>(.*?)</string>', xml_content, re.DOTALL)
        if not m:
            m = re.search(r'USER_CACHE.*?>([^<]+)<', xml_content, re.DOTALL)
        if m:
            raw = html.unescape(m.group(1).strip())
            try:
                users = json.loads(raw)
                if isinstance(users, list) and users:
                    valid_users = [u for u in users if isinstance(u, dict) and u.get("phone")]
                    if valid_users:
                        valid_users.sort(key=lambda u: str(u.get("lastLoginTime", "")), reverse=True)
                        phone = valid_users[0].get("phone", "")
                        digits = re.sub(r"\D", "", phone)
                        if digits:
                            return digits[-4:] if len(digits) >= 4 else digits
            except Exception:
                pass
        m_regex = re.search(r'(&quot;|")phone(&quot;|")\s*:\s*(&quot;|")([^&"]+)(&quot;|")', xml_content)
        if m_regex:
            digits = re.sub(r"\D", "", m_regex.group(4))
            if digits:
                return digits[-4:] if len(digits) >= 4 else digits
    except Exception:
        pass

    # 回退：游戏 playerprefs 记录的用户名 (如 138****0000)
    try:
        res2 = subprocess.run(
            [ADB_BIN, "-s", ADB_TARGET, "shell",
             f"cat /data/data/{pkg}/shared_prefs/com.hypergryph.arknights.v2.playerprefs.xml 2>/dev/null || true"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        m2 = re.search(r'HGSDKV2_USERNAME"[^>]*>([^<]+)<', res2.stdout or "")
        if m2:
            digits = re.sub(r"\D", "", m2.group(1))
            return digits[-4:] if len(digits) >= 4 else m2.group(1).strip()
    except Exception:
        pass
    return ""

def load_account_depot(acc_id):
    """读取指定账号最近一次仓库识别缓存 (item_id -> 数量)。"""
    if not acc_id:
        return {}
    try:
        f = get_account_depot_file(acc_id)
        if not f.exists() and DEPOT_FILE.exists():
            f = DEPOT_FILE
        if f.exists():
            d = json.load(open(f, "r", encoding="utf-8"))
            data = d.get("data", d) if isinstance(d, dict) else {}
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}

sys.path.insert(0, str(PYTHON_DIR))

from asst.asst import Asst
from asst.utils import Message, InstanceOptionType

OWNED_6STAR_SET = set()
CURRENT_ACCOUNT_DATA = {}
_NEED_ACCOUNT_SWITCH = False

def load_accounts_file():
    accs = db.list_accounts()
    active_id = db.get_active_account_id()
    return {"active_account_id": active_id, "accounts": accs}

def save_accounts_file(data):
    for a in data.get("accounts", []):
        db.save_account(a)
    active_id = data.get("active_account_id")
    if active_id:
        db.set_active_account_id(active_id)

def get_account_by_id(acc_id=None):
    if acc_id:
        return db.get_account(acc_id)
    active_id = db.get_active_account_id()
    if active_id:
        acc = db.get_account(active_id)
        if acc:
            return acc
    accs = db.list_accounts()
    return accs[0] if accs else None

def list_available_infrast_plans():
    plans = []
    if INFRAST_DIR.exists():
        for p in INFRAST_DIR.glob("*.json"):
            plans.append(p.name)
    return sorted(plans)

def resolve_infrast_file(plan_filename, owner_username=None, account_id=None):
    """按方舟账号维度解析自定义基建排班文件 (每账号一个目录，仅保留一个文件)。"""
    if not plan_filename:
        return ""
    if not plan_filename.endswith(".json"):
        plan_filename += ".json"

    acc_id = account_id or (CURRENT_ACCOUNT_DATA.get("id") if CURRENT_ACCOUNT_DATA else None)
    if acc_id:
        target = INFRAST_DIR / str(acc_id) / plan_filename
        if target.exists():
            return str(target)
        # 兜底：该账号目录内任意 json
        acc_dir = INFRAST_DIR / str(acc_id)
        if acc_dir.exists():
            found = sorted(acc_dir.glob("*.json"))
            if found:
                return str(found[0])
        return str(target)

    # 无账号上下文时的极简兜底
    return str(INFRAST_DIR / plan_filename)

def _crop_avg_rgb(raw, x1, y1, x2, y2):
    """计算 1280x720 raw screencap 矩形区域的平均 RGB (精准抗单点噪点)"""
    if len(raw) < 1280 * 720 * 4 + 12:
        return (0.0, 0.0, 0.0)
    r_sum = g_sum = b_sum = cnt = 0
    for y in range(y1, y2, 2):
        row_base = 12 + y * 1280 * 4
        for x in range(x1, x2, 2):
            off = row_base + x * 4
            r_sum += raw[off]
            g_sum += raw[off + 1]
            b_sum += raw[off + 2]
            cnt += 1
    if cnt == 0:
        return (0.0, 0.0, 0.0)
    return (r_sum / cnt, g_sum / cnt, b_sum / cnt)

def _ensure_detail_panel_difficulty(cur_target, raw, want_raid):
    """
    在右侧关卡详情卡片已展开的状态下，检查当前是【普通】还是【突袭】，
    若与 want_raid 不一致则自动点击 (665, 665) 切换难度按钮！
    特征：
      - 普通难度下，右下角开始按钮 (1060,625..1240,690) 为亮蓝色 (B > 120, B > R + 50)
      - 突袭难度下，右下角开始按钮 (1060,625..1240,690) 为暗红色 (R > 95, R > B + 50)
    """
    r_btn, g_btn, b_btn = _crop_avg_rgb(raw, 1060, 625, 1240, 690)
    cur_is_raid = (r_btn > 90 and r_btn > b_btn + 40)
    cur_is_normal = (b_btn > 110 and b_btn > r_btn + 40)
    if not (cur_is_raid or cur_is_normal):
        return False  # 详情面板尚未展开

    mode_str = "突袭" if want_raid else "普通"
    if want_raid and cur_is_normal:
        print(f"[*] 当前关卡详情处于【普通】模式，正在自动点击 (665, 665) 切换为【突袭】模式...")
        subprocess.run([ADB_BIN, "-s", cur_target, "shell", "input", "tap", "665", "665"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        time.sleep(1.2)
    elif (not want_raid) and cur_is_raid:
        print(f"[*] 当前关卡详情处于【突袭】模式，正在自动点击 (665, 665) 切回【普通】模式...")
        subprocess.run([ADB_BIN, "-s", cur_target, "shell", "input", "tap", "665", "665"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        time.sleep(1.2)
    else:
        print(f"[+] 关卡详情面板已处于【{mode_str}】模式，无需切换。")
    return True

def _auto_enter_stage_on_map(stage_code, is_raid=False):
    """
    智能前置导航与突袭切换（弥补 MAA 单作业模式忽略 is_raid 的底层限制）：
    1. 若当前已在编队选人界面（顶部快捷编队按钮 (866,18..944,64) 呈亮青蓝色）：
       检测右侧开始按钮 (1039,370..1170,642) 是普通橙色 (G > 58) 还是突袭深红色 (G <= 58)：
       - 若与 is_raid 一致：直接留在该界面开打；
       - 若与 is_raid 不一致：自动点左上角返回 (85, 40) 退回关卡详情页 -> 切换突袭/普通 -> 重新点 (1150, 660) 进入编队页！
    2. 若当前在关卡地图页且右侧详情面板已展开（无论普通蓝色按钮还是突袭红色按钮）：
       先自动校准普通/突袭开关 (665, 665)，再点击 (1150, 660) 进入编队页！
    3. 若当前在关卡地图总览页（未展开右侧详情面板）：
       先点击目标关卡坐标展开详情面板 -> 自动校准普通/突袭开关 -> 点击 (1150, 660) 进入编队页！
    """
    try:
        cur_target = get_live_adb_target()
        ex_coords = {
            "YW-EX-1": (260, 205),
            "YW-EX-2": (350, 355),
            "YW-EX-3": (440, 505),
            "YW-EX-4": (560, 290),
            "YW-EX-5": (800, 290),
            "YW-EX-6": (940, 505),
            "YW-EX-7": (1015, 360),
            "YW-EX-8": (1110, 205),
        }

        raw = subprocess.check_output([ADB_BIN, "-s", cur_target, "exec-out", "screencap"], timeout=5)
        if len(raw) < 1280 * 720 * 4 + 12:
            return

        # 状态 A：检查是否已经在【编队选人界面】（快捷编队按钮区域 B > 180, G > 130, R < 90）
        rq, gq, bq = _crop_avg_rgb(raw, 866, 18, 944, 64)
        if bq > 180 and gq > 130 and rq < 95:
            rs, gs, bs = _crop_avg_rgb(raw, 1039, 370, 1170, 642)
            # 编队界面下：普通开始按钮 avg RGB=(158, 78, 43)，突袭开始按钮 avg RGB=(123, 37, 30)
            squad_is_raid = (gs < 58.0)
            if bool(is_raid) == squad_is_raid:
                print(f"[+] 检测到当前已在【{'突袭' if squad_is_raid else '普通'}】编队准备界面，与目标一致，直接启动战斗。")
                return
            else:
                print(f"[*] 检测到当前编队界面为【{'突袭' if squad_is_raid else '普通'}】，但目标为【{'突袭' if is_raid else '普通'}】，自动退回详情页切换难度...")
                subprocess.run([ADB_BIN, "-s", cur_target, "shell", "input", "tap", "85", "40"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                time.sleep(1.5)
                raw = subprocess.check_output([ADB_BIN, "-s", cur_target, "exec-out", "screencap"], timeout=5)

        # 状态 B：检查右侧关卡详情面板是否已展开（兼容蓝色普通按钮或红色突袭按钮）
        if _ensure_detail_panel_difficulty(cur_target, raw, bool(is_raid)):
            print(f"[+] 右侧关卡详情面板已就绪 ({'突袭' if is_raid else '普通'})，自动点击 (1150, 660) 进入编队页...")
            subprocess.run([ADB_BIN, "-s", cur_target, "shell", "input", "tap", "1150", "660"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            time.sleep(2.2)
            return

        # 状态 C：当前在关卡地图总览页（未点开任何关卡详情）
        if stage_code in ex_coords:
            cx, cy = ex_coords[stage_code]
            print(f"[*] 检测到当前在关卡地图总览页，自动点击定位关卡 [{stage_code}] ({cx}, {cy})...")
            subprocess.run([ADB_BIN, "-s", cur_target, "shell", "input", "tap", str(cx), str(cy)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            time.sleep(1.6)
            raw2 = subprocess.check_output([ADB_BIN, "-s", cur_target, "exec-out", "screencap"], timeout=5)
            _ensure_detail_panel_difficulty(cur_target, raw2, bool(is_raid))
            subprocess.run([ADB_BIN, "-s", cur_target, "shell", "input", "tap", "1150", "660"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            time.sleep(2.2)
    except Exception as e:
        print(f"[!] 智能关卡导航与突袭切换异常: {e}")

def resolve_copilot_file(filename, owner_username=None):
    if not filename:
        return None
    p = pathlib.Path(filename)
    if p.is_file():
        return str(p.resolve())

    owner = owner_username or (CURRENT_ACCOUNT_DATA.get("owner_username") if CURRENT_ACCOUNT_DATA else DEFAULT_ADMIN_USER)
    u_dir = BASE_DIR / "data" / "copilot_uploads"
    if (u_dir / owner / filename).is_file():
        return str((u_dir / owner / filename).resolve())
    if (u_dir / filename).is_file():
        return str((u_dir / filename).resolve())

    c_dir = MAA_DIR / "resource" / "copilot"
    if (c_dir / filename).is_file():
        return str((c_dir / filename).resolve())

    # 递归模糊匹配
    clean_name = p.stem.strip()
    for match in c_dir.rglob("*.json"):
        if clean_name in match.stem:
            return str(match.resolve())

    return str(p)

def load_owned_6stars(acc_id=None):
    global OWNED_6STAR_SET
    acc_id = acc_id or CURRENT_ACCOUNT_DATA.get("id")
    oper_file = get_account_oper_box_file(acc_id) if acc_id else OPER_BOX_FILE
    if not oper_file.exists() and OPER_BOX_FILE.exists():
        oper_file = OPER_BOX_FILE
    if oper_file.exists():
        try:
            with open(oper_file, "r", encoding="utf-8") as f:
                d = json.load(f)
            own_list = d.get("own_opers", [])
            OWNED_6STAR_SET = {op["name"] for op in own_list if op.get("own") and op.get("rarity") == 6}
            print(f"[+] 已加载账号专属干员库: 已拥有 6 星干员 {len(OWNED_6STAR_SET)} 位")
        except Exception as e:
            print(f"[!] 加载干员库失败: {e}")

def handle_6star_recruit_event(raw_tags, result_list):
    combos_6star = [r for r in result_list if r.get("level") == 6]
    if not combos_6star and "高级资深干员" not in raw_tags:
        return

    print("\n" + "="*50)
    print("🚨 [ALERT] 检测到高级资深干员 (6星) 公招词条！")
    print(f"[*] 出现标签: {raw_tags}")

    unowned_matches = []
    for c in combos_6star:
        opers = [op.get("name") for op in c.get("opers", [])]
        unowned = [name for name in opers if name not in OWNED_6STAR_SET]
        if unowned:
            unowned_matches.append((c, unowned, opers))

    if unowned_matches:
        best_c, unowned_targets, potential_opers = unowned_matches[0]
        chosen_tags = best_c.get("tags", ["高级资深干员"])
        all_owned = False
        print(f"[+] 策略判定: 锁定未拥有 6 星干员 -> {unowned_targets}")
        print(f"[+] 优选词条组合: {chosen_tags}")
    else:
        first_c = combos_6star[0] if combos_6star else {"tags": ["高级资深干员"], "opers": []}
        chosen_tags = first_c.get("tags", ["高级资深干员"])
        unowned_targets = []
        potential_opers = [op.get("name") for op in first_c.get("opers", [])]
        all_owned = True
        print(f"[+] 策略判定: 当前 6 星已全部拥有 (Nobody cares)，自动选择保底组合 -> {chosen_tags}")

    event_payload = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "account_id": CURRENT_ACCOUNT_DATA.get("id", ""),
        "account_name": CURRENT_ACCOUNT_DATA.get("name", ""),
        "raw_tags": raw_tags,
        "chosen_tags": chosen_tags,
        "potential_opers": potential_opers,
        "unowned_targets": unowned_targets,
        "all_owned": all_owned,
        "notified": False
    }

    # 6 星公招独立落盘保存
    try:
        acc_id = CURRENT_ACCOUNT_DATA.get("id")
        event_file = get_account_6star_event_file(acc_id) if acc_id else EVENT_6STAR_FILE
        event_file.parent.mkdir(parents=True, exist_ok=True)
        with open(event_file, "w", encoding="utf-8") as f:
            json.dump(event_payload, f, ensure_ascii=False, indent=2)
        print(f"[+] 6 星公招事件已按账号隔离落盘: {event_file}")
    except Exception as e:
        print(f"[!] 写入 6 星事件失败: {e}")
    
    # 触发账号通信渠道即时推送
    strat = CURRENT_ACCOUNT_DATA.get("recruit", {}).get("select_6star_strategy", "unowned_first")
    if strat == "notify_user":
        sub = f"【明日方舟高资干员待选】账号: {CURRENT_ACCOUNT_DATA.get('name')}"
        md = f"### ⚠️ 发现【高级资深干员】(六星公招)\n- **账号**: {CURRENT_ACCOUNT_DATA.get('name')}\n- **当前标签**: `{', '.join(raw_tags)}`\n- **策略设定**: 保留并等待人工选择\n\n系统已为您保留公招界面，请尽快打开控制台完成选择确认！"
    else:
        sub = f"【明日方舟六星公招锁定】账号: {CURRENT_ACCOUNT_DATA.get('name')}"
        t_str = ', '.join(chosen_tags)
        p_str = ', '.join(potential_opers)
        md = f"### 🎉 发现并自动优选锁定【高级资深干员】\n- **账号**: {CURRENT_ACCOUNT_DATA.get('name')}\n- **选择标签**: `{t_str}`\n- **潜在六星**: {p_str}\n- **未拥有优先**: {'是' if unowned_targets else '全部已拥有(保底选择)'}\n- **锁定时间**: 9小时满额"
    
    try:
        res = notifier.dispatch_account_notify(CURRENT_ACCOUNT_DATA, sub, md, event_type="on_6star_recruit")
        print(f"[+] 6 星公招推送结果: {res}")
    except Exception as err:
        print(f"[!] 推送异常: {err}")
    print("="*50 + "\n")

def normalize_depot_items(data_json):
    """
    将 MAA 仓库扫描结果归一化为 {item_id_str: count_int} 映射表
    兼容量化支持 MAA v6 的 {"item": [{"id":..., "count":...}]} 官方结构与扁平字典
    """
    items_map = {}
    if not isinstance(data_json, dict):
        return items_map

    # 1. MAA v6 官方标准 item 列表格式
    if "item" in data_json and isinstance(data_json["item"], list):
        for it in data_json["item"]:
            if isinstance(it, dict) and "id" in it and "count" in it:
                items_map[str(it["id"])] = int(it["count"])

    # 2. 扁平键值对格式
    for k, v in data_json.items():
        if k != "item" and (isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit())):
            items_map[str(k)] = int(v)

    return items_map

def update_account_inventory(data_json):
    target_ids = {"4003": "合成玉", "4002": "至纯源石", "4001": "龙门币", "30012": "固源岩"}
    chip_ids = {
        "32001": "芯片助剂",
        "3211": "先锋芯片", "3212": "先锋芯片组", "3213": "先锋双芯片",
        "3221": "近卫芯片", "3222": "近卫芯片组", "3223": "近卫双芯片",
        "3231": "重装芯片", "3232": "重装芯片组", "3233": "重装双芯片",
        "3241": "狙击芯片", "3242": "狙击芯片组", "3243": "狙击双芯片",
        "3251": "术师芯片", "3252": "术师芯片组", "3253": "术师双芯片",
        "3261": "医疗芯片", "3262": "医疗芯片组", "3263": "医疗双芯片",
        "3271": "辅助芯片", "3272": "辅助芯片组", "3273": "辅助双芯片",
        "3281": "特种芯片", "3282": "特种芯片组", "3283": "特种双芯片"
    }

    acc_id = CURRENT_ACCOUNT_DATA.get("id")
    if not acc_id:
        return

    items_map = normalize_depot_items(data_json)
    acc = db.get_account(acc_id) or {}
    inv = acc.get("inventory", {})

    # 1. 更新基础货币
    for item_id, name in target_ids.items():
        if item_id in items_map:
            inv[name] = items_map[item_id]

    inv.pop("源石碎片", None)

    # 2. 独立更新账号级芯片储备字典 (支持中文名称与数字ID双重索引)
    chips_dict = {}
    for cid, cname in chip_ids.items():
        if cid in items_map:
            cnt = int(items_map[cid])
            chips_dict[cname] = cnt
            chips_dict[cid] = cnt

    inv["chips"] = chips_dict
    inv["last_updated"] = time.strftime("%Y-%m-%d %H:%M:%S")

    # 3. 原子性写入 SQLite 对应账号行，防止全表回写竞态覆盖
    db.update_account_inventory_and_chips(acc_id, inv, chips_dict)
    print(f"[✔] 已同步账号 [{acc.get('name')}] 的全量货币与芯片数据至 SQLite 数据库 (已收录芯片 {len(chips_dict)} 种)")

CURRENT_RECRUIT_CONFIRMED = 0
CURRENT_ASST_INSTANCE = None
EXPECTED_FIGHT_STAGES = []
ACTUAL_FIGHT_STAGES = set()
FIGHT_TASK_STAGES = {}
VERIFIED_FIGHT_TASKS = set()
FAILED_TASKCHAINS = set()
# 账号切换失败计数：MAA 的 AccountSwitchTask 失败后会重跑整条 StartUp，
# 每次都会重启客户端。若不设上限，遇到 UI 失配会无限重启直至 OOM。
ACCOUNT_SWITCH_FAILURES = 0
ACCOUNT_SWITCH_FAILURE_LIMIT = 3

@Asst.CallBackType
def log_callback(msg, details, arg):
    global CURRENT_RECRUIT_CONFIRMED, FAILED_TASKCHAINS, CURRENT_ASST_INSTANCE, ACCOUNT_SWITCH_FAILURES
    global EXPECTED_FIGHT_STAGES, ACTUAL_FIGHT_STAGES, FIGHT_TASK_STAGES, VERIFIED_FIGHT_TASKS
    m = Message(msg)
    try:
        d = json.loads(details.decode('utf-8'))
    except Exception:
        d = details.decode('utf-8', errors='ignore')
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{now}] [{m.name}] {d}")

    # 作战结算验收：配置 DS-6 却刷到 1-7 属于失败，立即停止后续任务链。
    if isinstance(d, dict) and d.get("taskchain") == "Fight" and d.get("what") == "StageDrops":
        actual_stage = extract_stage_code(d.get("details", {}))
        task_id = d.get("taskid")
        expected_stages = FIGHT_TASK_STAGES.get(task_id, EXPECTED_FIGHT_STAGES)
        if actual_stage:
            ACTUAL_FIGHT_STAGES.add(actual_stage)
            if expected_stages and not verify_fight_stage(expected_stages, actual_stage):
                message = f"作战关卡校验失败：预期 {', '.join(expected_stages)}，实际结算 {actual_stage}。已强制停止任务链。"
                print(f"[!] {message}", flush=True)
                FAILED_TASKCHAINS.add("StageMismatch")
                if CURRENT_ASST_INSTANCE:
                    try:
                        CURRENT_ASST_INSTANCE.stop()
                    except Exception:
                        pass
                try:
                    notifier.dispatch_account_notify(CURRENT_ACCOUNT_DATA or {}, "【明日方舟托管中止】刷错关卡", message, event_type="on_error")
                except Exception:
                    pass
            elif task_id is not None:
                VERIFIED_FIGHT_TASKS.add(task_id)

    # 捕获任务链失败 (若关键唤醒 StartUp 失败，立即中止后续空转)
    if m.name == "TaskChainError" and isinstance(d, dict):
        tc = d.get("taskchain")
        if tc:
            FAILED_TASKCHAINS.add(tc)
            if tc == "StartUp":
                print(f"[!] 关键任务 [StartUp] 唤醒失败，紧急中止后续任务链，避免无效空转！")
                if CURRENT_ASST_INSTANCE:
                    try:
                        CURRENT_ASST_INSTANCE.stop()
                    except Exception:
                        pass

    # 账号切换硬护栏：AccountSwitchTask 反复失败会不断重启客户端直至 OOM。
    # 达到阈值即强制 stop，交由上层按失败处理，绝不无限重试。
    if m.name == "SubTaskError" and isinstance(d, dict) and d.get("subtask") == "AccountSwitchTask":
        ACCOUNT_SWITCH_FAILURES += 1
        print(f"[!] 账号切换失败 ({ACCOUNT_SWITCH_FAILURES}/{ACCOUNT_SWITCH_FAILURE_LIMIT})")
        if ACCOUNT_SWITCH_FAILURES >= ACCOUNT_SWITCH_FAILURE_LIMIT:
            print("[!] 账号切换连续失败达上限，强制中止任务链，防止无限重启客户端导致 OOM！")
            if CURRENT_ASST_INSTANCE:
                try:
                    CURRENT_ASST_INSTANCE.stop()
                except Exception:
                    pass

    # 战斗与加载画面死循环熔断防护：
    # 1. LoadingIcon: 登录唤醒阶段若卡在 LoadingIcon，MAA 默认会无限重试 (exec_times > 2500)
    #    导致任务空转直至 50 分钟超时强杀。若连续触发 40 次 (~40 秒)，强制停止 MAA 并强杀方舟进程防死锁。
    # 2. PrtsStillLoading: 战斗载入阶段若卡在黑色加载页 (如客户端崩溃回桌面黑屏或死锁)
    #    MAA 默认会等 70 次 (~3.5分钟) 并在 ExceededLimit 后无限空转。若达到 15 次且主进程丢失，或达到 25 次/ExceededLimit，立即熔断！
    # 注意：普通任务 (如 InfrastOperListTabMoodDoubleClick, StartUp 等) 的 ExceededLimit 是达到设定的 max_times
    # 的正常控制流通知，切勿误判为死锁强杀，否则多房间基建换班会被腰斩。
    if isinstance(d, dict):
        det = d.get("details", {})
        task_name = d.get("task") or (det.get("task") if isinstance(det, dict) else None)
        what_str = d.get("what", "")

        if m.name in ("SubTaskStart", "SubTaskCompleted"):
            exec_times = det.get("exec_times", 0) if isinstance(det, dict) else 0
            if task_name == "LoadingIcon" and exec_times >= 40:
                print(f"[!] 检测到游戏在 [LoadingIcon] 加载画面陷入死循环 (已重试 {exec_times} 次)，触发防卡死熔断！")
                FAILED_TASKCHAINS.add("StartUp")
                pkg = "com.hypergryph.arknights.bilibili" if (CURRENT_ACCOUNT_DATA and CURRENT_ACCOUNT_DATA.get("platform") == "Bilibili") else "com.hypergryph.arknights"
                subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "force-stop", pkg],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if CURRENT_ASST_INSTANCE:
                    try:
                        CURRENT_ASST_INSTANCE.stop()
                    except Exception:
                        pass

            elif task_name == "PrtsStillLoading":
                if exec_times >= 15:
                    pkg = "com.hypergryph.arknights.bilibili" if (CURRENT_ACCOUNT_DATA and CURRENT_ACCOUNT_DATA.get("platform") == "Bilibili") else "com.hypergryph.arknights"
                    mains_alive = count_arknights_mains(pkg)
                    if mains_alive == 0 or exec_times >= 25:
                        print(f"[!] 检测到战斗加载 [PrtsStillLoading] 异常 (重试 {exec_times} 次, 主进程存活={mains_alive})，触发防卡死熔断！")
                        FAILED_TASKCHAINS.add("Fight")
                        if CURRENT_ASST_INSTANCE:
                            try:
                                CURRENT_ASST_INSTANCE.stop()
                            except Exception:
                                pass

        if what_str == "ExceededLimit":
            if task_name == "PrtsStillLoading":
                print(f"[!] 战斗加载 [PrtsStillLoading] 达到 ExceededLimit 上限，强制中止任务链避免无限空转！")
                FAILED_TASKCHAINS.add("Fight")
                if CURRENT_ASST_INSTANCE:
                    try:
                        CURRENT_ASST_INSTANCE.stop()
                    except Exception:
                        pass

    # 捕获公招开槽确认并统计今日已消耗数量
    if isinstance(d, dict) and d.get("taskchain") == "Recruit":
        if m.name == "SubTaskCompleted" and d.get("details", {}).get("task") == "RecruitConfirm":
            CURRENT_RECRUIT_CONFIRMED += 1
            print(f"[+] 记录到有效公招确认 (本次累计消耗: {CURRENT_RECRUIT_CONFIRMED} 张)")
        elif m.name == "TaskChainCompleted":
            if CURRENT_ACCOUNT_DATA and CURRENT_RECRUIT_CONFIRMED > 0:
                acc_id = CURRENT_ACCOUNT_DATA.get("id")
                updated_stats = db.update_account_recruit_progress(acc_id, CURRENT_RECRUIT_CONFIRMED)
                print(f"[✔] 公招阶段结束：本次消耗 {CURRENT_RECRUIT_CONFIRMED} 张公招券，今日已累计消耗 {updated_stats.get('today_count', 0)} / {updated_stats.get('daily_limit', 4)} 张。")

    # 捕获仓库扫描结果并自动落盘更新 DepotData.json 及对应账号库存
    if isinstance(d, dict) and d.get("what") == "DepotInfo":
        det = d.get("details", {})
        if det.get("done") and "data" in det:
            try:
                raw_data = det["data"]
                data_json = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
                
                # 账号隔离存储与公共兼容存储
                acc_id = CURRENT_ACCOUNT_DATA.get("id")
                acc_depot_file = get_account_depot_file(acc_id) if acc_id else DEPOT_FILE
                with open(acc_depot_file, "w", encoding="utf-8") as out:
                    json.dump({"done": True, "data": data_json}, out, ensure_ascii=False, indent=2)
                with open(DEPOT_FILE, "w", encoding="utf-8") as out:
                    json.dump({"done": True, "data": data_json}, out, ensure_ascii=False, indent=2)

                print(f"[✔] 仓库数据已落盘隔离归档: {acc_depot_file.name}")
                update_account_inventory(data_json)
            except Exception as e:
                print(f"[!] 保存仓库数据异常: {e}")

    # 捕获公招结果并触发 6 星决策
    if isinstance(d, dict) and d.get("what") == "RecruitResult":
        det = d.get("details", {})
        raw_tags = det.get("tags", [])
        result_list = det.get("result", [])
        if "高级资深干员" in raw_tags or any(r.get("level") == 6 for r in result_list):
            handle_6star_recruit_event(raw_tags, result_list)

def calculate_plan_index(infrast_path):
    """
    自定义基建排班的「时间轮换」选班 (对齐 MAA 桌面版 InfrastSettingsUserControlModel)。

    背景: MAA 协议文档明确指出 period 字段 Core 不处理，需由集成层按时间自行选择 plan_index。
    MAA 官方规则 (PlanSelect == -1 时间轮换):
      - 取「任一 period 覆盖当前时间」的第一个方案；
      - 无任何方案匹配则回退方案 0。

    边界处理: MAA 的 now 是带毫秒的 TimeOnly，闭区间仅在恰好 :00.000 命中上一个方案；
    我们的定时器在 10:00/16:00/22:00 精确触发，且选班发生在启动守护之后 (仍处于整点分钟)，
    因此采用「左闭右开 [start, end)」以在整点正确交接下一班；对 23:59/24:00 收尾端点保持闭区间，
    以覆盖当天最后时段 (与文件习惯写法一致)。
    """
    try:
        with open(infrast_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        plans = data.get("plans", [])
        if not plans:
            return 0

        now_str = time.strftime("%H:%M")
        for idx, plan in enumerate(plans):
            for period in plan.get("period", []):
                if len(period) == 2:
                    start, end = str(period[0]), str(period[1])
                    if start <= end:
                        # 左闭右开；收尾端点 23:59/24:00 视为闭区间
                        hit = (start <= now_str <= end) if end in ("23:59", "24:00") else (start <= now_str < end)
                        if hit:
                            print(f"[+] 自定义基建时间轮换: 当前 {now_str} 命中方案 [{plan.get('name', idx)}] (index={idx})")
                            return idx
                    else:
                        # 跨午夜 (start > end): now >= start 或 now < end
                        if now_str >= start or now_str < end:
                            print(f"[+] 自定义基建时间轮换(跨午夜): 当前 {now_str} 命中方案 [{plan.get('name', idx)}] (index={idx})")
                            return idx

        # 无任何方案覆盖当前时间 -> 与 MAA 一致，回退方案 0
        print(f"[!] 自定义基建: 当前 {now_str} 未命中任何方案的时间段，按 MAA 规则回退方案 0。")
        return 0
    except Exception as e:
        print(f"[!] 排班表时间匹配异常: {e}")
        return 0



def kill_rogue_browsers():
    # 注意: 不要把 com.google.android.webview 放进清理名单——它是系统 WebView 提供者，
    # force-stop 会连带打断所有依赖内嵌网页的应用，且会额外制造一批 binder 死亡事件。
    try:
        browsers = [
            "com.android.chrome",
            "com.android.browser",
            "org.chromium.webview_shell",
        ]
        for b in browsers:
            subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "force-stop", b], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

# ps 输出里绝不该被当成"方舟残留"的探测类进程名
_PS_PROBE_NAMES = {"ps", "sh", "ash", "bash", "grep", "pkill", "kill", "toybox", "toolbox"}

def _list_pkg_pids(pkg, deep=False):
    """
    只读列出当前仍存活的方舟相关进程 PID（一次 adb 调用）。
      - NAME 命中包名: 主进程 / :GP7Service 等命名进程
      - deep 时再用 ARGS 命中: 名字被截断成 sm-thread-http1 的 Unity 残留子进程
    """
    pids = []
    try:
        res = subprocess.run(
            [ADB_BIN, "-s", ADB_TARGET, "shell", "ps", "-A", "-o", "PID,NAME,ARGS"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=8)
    except Exception:
        return pids
    for line in res.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        name = parts[1]
        args = parts[2] if len(parts) > 2 else ""
        if name in _PS_PROBE_NAMES:
            continue
        if pkg in name or (deep and pkg in args):
            pids.append(int(parts[0]))
    return pids


def force_kill_arknights(pkg="com.hypergryph.arknights", deep=False):
    """
    彻底清理明日方舟全部相关进程 (主进程 + GP7Service/GP7Worker 等 Unity 子进程)。
    Android 的 am force-stop 常常无法回收 Unity 多进程，残留进程各占约 1GB，
    多次运行后会触发内核 OOM killer，导致下一次启动直接黑屏闪退。

    退出顺序刻意设计为「先 force-stop，再只清理真正存活的残留」：
      1. am force-stop 由 AMS 统一回收，是应用唯一会走正常 death-notify 的路径；
         紧跟其后立刻 kill -9 只是把同一批进程死亡事件重复上报给内核
         (binder_linux: undelivered transaction ..., process died.)，并无收益。
      2. 等 1 秒让 AMS 回收完成，只对仍然存活的 PID 补刀。
      3. 补刀一律传数字 PID，不再用 `pkill -9 -f <包名>`：后者按完整命令行匹配，
         执行它的 sh 自身命令行含包名会被自己杀掉 (返回 137)，且会误伤无关进程。
    """
    # 1. 常规 force-stop
    try:
        subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "force-stop", pkg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass

    # 1.5 给 AMS 一点时间完成进程组回收
    time.sleep(1.0)

    # 2. 只清理 force-stop 之后仍然存活的残留
    pids = _list_pkg_pids(pkg, deep=deep)
    if not pids:
        return 0

    # kill -9 需要 root (redroid 重启后会丢失 root)；确认有残留后再提权，减少 adbd 重启
    try:
        ensure_adb_root()
    except Exception:
        pass

    killed = 0
    for pid in pids:
        try:
            subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "kill", "-9", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            killed += 1
        except Exception:
            pass

    if killed:
        print(f"[+] 已强制清理明日方舟残留进程 {killed} 个 (防 OOM 黑屏)。")
    return killed

def _iter_arknights_procs(pkg="com.hypergryph.arknights"):
    """
    只读列出方舟相关【真实存活】进程，返回 [(pid, ppid, name, comm)]。
    过滤僵尸/死亡态进程 (STAT 为 Z/X)，避免 SIGSEGV 后未回收的僵尸进程被误判为运行中。
    通过 /proc/<pid>/comm 取真实线程名 (shell 权限即可读)：
      - 官服主进程 comm 以 '.arknights' 结尾 (如 gryph.arknights)
      - B服主进程 comm 以 '.bilibili' 结尾 (如 nights.bilibili)
      - Unity 残留子进程 comm 形如 'sm-thread-http1/2'
    """
    procs = []
    try:
        shell_cmd = (
            f"ps -A -o PID,PPID,S,NAME | grep -E '{pkg}|com.hypergryph.arknights|com.hypergryph.arknights.bilibili|com.bilibili.arknights' | "
            "while read pid ppid st name; do "
            "case \"$st\" in Z*|X*) continue ;; esac; "
            "comm=$(cat /proc/$pid/comm 2>/dev/null); "
            "echo \"$pid $ppid $name $comm\"; done"
        )
        res = subprocess.run(
            [ADB_BIN, "-s", ADB_TARGET, "shell", shell_cmd],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                comm = parts[3] if len(parts) >= 4 else ""
                procs.append((int(parts[0]), int(parts[1]), parts[2], comm))
    except Exception:
        pass
    return procs


def _is_png_pure_black(raw: bytes) -> bool:
    """无第三方依赖检测截屏 PNG 是否为纯黑屏 (max RGB <= 12)。正常游戏画面均 >15KB 会直接秒返 False。"""
    import struct, zlib
    if not raw or len(raw) < 64 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    if len(raw) > 15000:
        return False
    pos = 8
    w = h = bd = ct = 0
    idat = bytearray()
    while pos + 8 <= len(raw):
        ln, ctype = struct.unpack(">I4s", raw[pos:pos + 8])
        chunk = raw[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if ctype == b"IHDR" and len(chunk) >= 10:
            w, h, bd, ct = struct.unpack(">IIBB", chunk[:10])
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if not w or not h or bd != 8 or ct not in (2, 6):
        return False
    bpp = 3 if ct == 2 else 4
    stride = w * bpp
    try:
        dec = zlib.decompress(bytes(idat))
    except Exception:
        return False
    if len(dec) < h * (stride + 1):
        return False
    prev = bytearray(stride)
    off = 0
    step = bpp * 16
    for _y in range(h):
        ftype = dec[off]
        off += 1
        row = bytearray(dec[off:off + stride])
        off += stride
        if ftype == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p_val = a + b - c
                pa, pb, pc = abs(p_val - a), abs(p_val - b), abs(p_val - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        for i in range(0, stride, step):
            if row[i] > 12 or row[i + 1] > 12 or row[i + 2] > 12:
                return False
        prev = row
    return True


def is_screen_black() -> bool:
    """抓取当前屏幕并判断是否为纯黑屏 (崩溃/ANR/EGL 死锁典型特征)。异常时保守返回 False。"""
    try:
        target = get_live_adb_target()
        res = subprocess.run(
            [ADB_BIN, "-s", target, "exec-out", "screencap", "-p"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8,
        )
        if res.returncode == 0 and res.stdout:
            return _is_png_pure_black(res.stdout)
    except Exception:
        pass
    return False


def get_focus_state(pkg: str):
    """返回 (is_pkg_focused, has_anr_dialog)。"""
    try:
        target = get_live_adb_target()
        disp_out = subprocess.check_output(
            [ADB_BIN, "-s", target, "shell", "dumpsys", "window", "displays"],
            text=True, timeout=5,
        )
        focus_lines = [line for line in disp_out.splitlines() if "mCurrentFocus" in line]
        has_anr = any("Application Not Responding" in line for line in focus_lines)
        is_focused = (not has_anr) and any(f"{pkg}/" in line for line in focus_lines)
        return is_focused, has_anr
    except Exception:
        return False, False

def _is_main_proc(comm):
    """主进程判定：comm 以 '.arknights' 或 '.bilibili' 结尾。"""
    return comm.endswith(".arknights") or comm.endswith(".bilibili")

def _classify_arknights_procs(procs, pkg="com.hypergryph.arknights"):
    """
    将方舟「裸名进程」分类 (带 ':' 后缀的 :GP7Service/:GP7Worker/:pushcore 一律不动):
      - mains:  主进程 (comm 以 '.arknights'/'.bilibili' 结尾)，正常恰好 1 个
      - leaked: PPID==1 的 Unity 残留子进程 (comm 非主进程，如 sm-thread-http*)，可安全清理
    主进程即便因 zygote 重启变为 PPID==1 也一律保留，手动态永不被误杀。
    """
    bare_names = (pkg, "com.hypergryph.arknights", "com.hypergryph.arknights.bilibili", "com.bilibili.arknights")
    mains, leaked = [], []
    for pid, ppid, name, comm in procs:
        if name not in bare_names:
            continue
        if _is_main_proc(comm):
            mains.append((pid, ppid, name, comm))
        elif ppid == 1:
            leaked.append((pid, ppid, name, comm))
    return mains, leaked

def reap_orphan_arknights(pkg="com.hypergryph.arknights"):
    """
    精准回收「残留子进程/重复主进程」(绝不干扰正在运行的实例)：
      1) 清理 PPID==1 的 Unity 残留子进程 (comm 非主进程)；
      2) 重复主进程 (comm 以 '.arknights' 结尾) 叠加时，保留最新，清旧及其子进程。
    主进程本身永不被作为孤儿清理。
    """
    procs = _iter_arknights_procs(pkg)
    if not procs:
        return 0
    mains, leaked = _classify_arknights_procs(procs, pkg)
    # 单主进程正常活跃运行时，绝不触碰任何子进程与线程 (杜绝启动加载与运行期误杀黑屏)
    if len(mains) == 1:
        return 0
    if not leaked and len(mains) == 0:
        return 0
    # kill 需要 root (redroid 重启后会丢失 root，导致 kill 静默失败)
    try:
        ensure_adb_root()
    except Exception:
        pass
    killed = 0

    def _kill(pid):
        nonlocal killed
        try:
            subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "kill", "-9", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            killed += 1
        except Exception:
            pass

    # 1) 仅当主进程已彻底不存在时 (len(mains)==0)，残留孤儿才被安全回收
    if len(mains) == 0:
        for pid, _ppid, _name, _comm in leaked:
            _kill(pid)

    # 2) 重复主进程治理
    if len(mains) > 1:
        mains.sort(key=lambda x: x[0])
        keep_pid = mains[-1][0]
        stale_pids = {m[0] for m in mains[:-1]}
        print(f"[!] 检测到重复方舟主进程 {len(mains)} 个 (保留最新 PID={keep_pid})，已清理旧副本及其子进程。", flush=True)
        for pid, _ppid, _name, _comm in mains[:-1]:
            _kill(pid)
        for pid, ppid, _name, _comm in procs:
            if ppid in stale_pids and not _is_main_proc(_comm):
                _kill(pid)

    if killed:
        print(f"[+] 已回收孤儿游戏残留/重复主进程 {killed} 个 (防 OOM 黑屏)。")
    return killed

def count_arknights_mains(pkg="com.hypergryph.arknights"):
    """返回真正的主进程数量 (comm 以 '.arknights' 结尾)。正常为 0 或 1。"""
    procs = _iter_arknights_procs(pkg)
    return len(_classify_arknights_procs(procs, pkg)[0])

def _minutes_until_next_schedule(horizon_minutes=60):
    """
    检查全服所有账号的定时班次 (maa_timers) 中，是否存在未来 horizon_minutes
    分钟内将要触发的任务。返回 (has_upcoming, nearest_minutes)。
    用于智能退出策略：临近有任务 -> 保留模拟器；长时间无任务 -> 关闭模拟器省电。
    """
    try:
        now = datetime.datetime.now()
        now_min = now.hour * 60 + now.minute
        nearest = 10 ** 9
        for rec in db.list_all_maa_timers():
            t_list = (rec.get("timers") or {}).get("List", [])
            for item in t_list:
                if not item.get("IsEnabled"):
                    continue
                h = int(item.get("Hour", 0))
                m = int(item.get("Minute", 0))
                slot = h * 60 + m
                delta = (slot - now_min) % 1440
                if 0 <= delta <= horizon_minutes:
                    if delta < nearest:
                        nearest = delta
        if nearest < 10 ** 9:
            return True, nearest
        return False, None
    except Exception as e:
        print(f"[!] 智能退出策略：查询未来班次异常，默认保留模拟器: {e}")
        # 异常时保守处理：保留模拟器，避免误关导致下一班无法启动
        return True, None


def execute_exit_action(on_complete):
    kill_rogue_browsers()
    is_bili = (CURRENT_ACCOUNT_DATA and CURRENT_ACCOUNT_DATA.get("platform") == "Bilibili")
    pkg = "com.hypergryph.arknights.bilibili" if is_bili else "com.hypergryph.arknights"
    opp_pkg = "com.hypergryph.arknights" if is_bili else "com.hypergryph.arknights.bilibili"

    # 说明: 本系统已改为 MAA 原生触屏账号切换，不再读写/归档任何游戏配置文件。

    # 智能退出策略：auto 模式下按「未来 1 小时内是否有班次」决定关游戏还是关模拟器
    effective_action = on_complete
    if on_complete == "auto":
        has_upcoming, nearest = _minutes_until_next_schedule(60)
        if has_upcoming:
            effective_action = "close_game"
            print(f"[+] 智能退出策略：{('约 ' + str(nearest) + ' 分钟后') if nearest is not None else '近期'}还有排班任务，仅关闭游戏并保留模拟器待命。")
        else:
            effective_action = "stop_emu"
            print("[+] 智能退出策略：未来 1 小时内无任何排班任务，执行模拟器休眠（保持容器运行保护硬件）。")

    print(f"\n[*] 任务完成，正在执行退出动作: [{effective_action}] (原始策略={on_complete})...")
    if effective_action == "stop_emu":
        print("[+] 正在关闭明日方舟客户端 (含全部 Unity 子进程)...")
        force_kill_arknights(pkg, deep=True)
        force_kill_arknights(opp_pkg, deep=True)
        print("[+] 正在休眠安卓模拟器 (熄屏降频释放 GPU，保持 Docker 容器运行以保护硬件)...")
        keyevent_press(223)
        print("[✔] 模拟器已休眠待命，GPU 渲染与显存已释放，容器保持运行！")
    elif effective_action == "close_game":
        print("[+] 正在关闭明日方舟客户端并保持模拟器运行...")
        force_kill_arknights(pkg, deep=True)
        force_kill_arknights(opp_pkg, deep=True)
        print("[✔] 客户端已退出，模拟器保持待命状态。")
    elif effective_action == "keep_running":
        print("[+] 保持当前前台与模拟器运行状态不变。")


RUNNING_TASK_FILE = CONFIG_DIR / "running_task.json"

def mark_running_task(account, is_running=True):
    try:
        db.set_running_task({
            "running": is_running,
            "account_id": account.get("id", "") if is_running else "",
            "account_name": account.get("name", "") if is_running else "",
            "owner_username": account.get("owner_username", DEFAULT_ADMIN_USER) if is_running else "",
            "timestamp": int(time.time())
        })
    except Exception:
        pass



# 右上角通知：仅当托管失败时记录，成功托管不产生通知
_TASK_SUCCEEDED = False


def _emit_ui_failure_notice(account, log_start_pos=0, task_type="daily"):
    """从本轮 cron.log 提取失败原因并写入右上角通知表。"""
    try:
        cron_log = BASE_DIR / "cron.log"
        lines = []
        if cron_log.exists():
            size = cron_log.stat().st_size
            start = log_start_pos if 0 <= log_start_pos <= size else max(0, size - 8192)
            with open(cron_log, "rb") as f:
                f.seek(start)
                chunk = f.read().decode("utf-8", errors="ignore")
            for line in chunk.splitlines():
                if line.startswith(("[!]", "[✗]", "[✘]")):
                    t = line.strip()
                    if ("日志超限已裁剪" in t or "右上角失败通知写入异常" in t
                            or "交接 MAA 前检测到" in t or "未存活或黑屏" in t):
                        continue
                    lines.append(t[:220])
        detail = "\n".join(lines[-3:]) if lines else "托管任务未成功完成，请查看运行日志。"
        acc = account or {}
        title = "【托管失败】%s · %s" % (acc.get("name", "未知账号"), task_type)
        db.add_ui_notification(
            acc.get("id", ""),
            acc.get("name", ""),
            acc.get("owner_username", DEFAULT_ADMIN_USER),
            title,
            detail,
        )
        print("[+] 已写入右上角托管失败通知", flush=True)
    except Exception as e:
        print(f"[!] 右上角失败通知写入异常: {e}", flush=True)


def ensure_adb_root():
    try:
        res = subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "whoami"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        if res.stdout.strip() == "root":
            return
    except Exception:
        pass
    try:
        subprocess.run([ADB_BIN, "-s", ADB_TARGET, "root"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        for _ in range(10):
            time.sleep(1)
            try:
                subprocess.run([ADB_BIN, "connect", ADB_TARGET], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                chk = subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "whoami"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
                if chk.stdout.strip() == "root":
                    break
            except Exception:
                pass
    except Exception:
        pass

def dump_ui_xml():
    try:
        res = subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "uiautomator", "dump", "/sdcard/window_dump.xml"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if res.returncode == 0:
            out = subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "cat", "/sdcard/window_dump.xml"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, text=True)
            return out.stdout
    except Exception:
        pass
    return ""

def find_node_bounds(xml_str, resource_id=None, text=None, exact=False):
    if not xml_str:
        return None
    try:
        root = ET.fromstring(xml_str)
        for node in root.iter("node"):
            matched = True
            if resource_id and resource_id not in node.attrib.get("resource-id", ""):
                matched = False
            node_txt = node.attrib.get("text", "")
            if text:
                if exact:
                    if node_txt != text:
                        matched = False
                else:
                    if text not in node_txt:
                        matched = False
            if matched:
                b = node.attrib.get("bounds")
                if b:
                    nums = re.findall(r"\d+", b)
                    if len(nums) == 4:
                        x1, y1, x2, y2 = map(int, nums)
                        return (x1 + x2) // 2, (y1 + y2) // 2
    except Exception:
        pass
    return None

def tap_screen(x, y):
    subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "input", "tap", str(x), str(y)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def keyevent_press(code):
    subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "input", "keyevent", str(code)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def ensure_screen_awake():
    """强力唤醒屏幕、解锁并拉起前台，确保 SurfaceFlinger 处于活动渲染状态，同时隐藏系统错误与ANR弹窗"""
    target = get_live_adb_target()
    try:
        subprocess.run([ADB_BIN, "-s", target, "shell", "input", "keyevent", "224"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        subprocess.run([ADB_BIN, "-s", target, "shell", "wm", "dismiss-keyguard"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        subprocess.run([ADB_BIN, "-s", target, "shell", "svc", "power", "stayon", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        subprocess.run([ADB_BIN, "-s", target, "shell", "settings", "put", "global", "hide_error_dialogs", "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass

def check_screencap_healthy(timeout=6):
    """
    通过实际截取画面探测 SurfaceFlinger 与 ADB screencap 管道是否健康。
    若 SurfaceFlinger 死锁，screencap 会挂死或超时。
    """
    target = get_live_adb_target()
    try:
        proc = subprocess.run(
            [ADB_BIN, "-s", target, "exec-out", "screencap", "-p"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout
        )
        if proc.returncode == 0 and len(proc.stdout) > 100:
            return True
    except Exception:
        pass
    return False

def recover_emulator():
    """重启模拟器容器并等待 ADB、屏幕与渲染管道就绪"""
    print("[*] 正在执行安卓模拟器容器自愈重启...")
    try:
        subprocess.run(["docker", "restart", "redroid_arknights"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40)
    except Exception:
        subprocess.run(compose_cmd("restart", "redroid"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40)
    time.sleep(8)
    for _ in range(6):
        subprocess.run([ADB_BIN, "connect", ADB_TARGET], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        ensure_screen_awake()
        if check_screencap_healthy(timeout=5):
            print("[+] 模拟器自愈重启成功，截屏管道恢复正常。")
            return True
        time.sleep(2)
    return False
def reset_android_audio_services():
    """
    检查并自愈 Android 宿主音频服务。
    跨日/长时间运行后，audioserver/android.hardware.audio.service 可能出现死锁或管道破损，
    导致游戏在 FMODAudioDevice 初始化时收到 SIGSEGV (signal 11) 闪退。
    重置这些无状态音频守护进程可瞬间恢复音频管道健康。
    """
    try:
        cur_target = get_live_adb_target()
        out = subprocess.run([ADB_BIN, "-s", cur_target, "shell", "pidof", "audioserver", "mediaserver", "android.hardware.audio.service"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5).stdout.strip()
        if out:
            pids = out.split()
            subprocess.run([ADB_BIN, "-s", cur_target, "shell", "kill", "-9"] + pids,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            time.sleep(1)
    except Exception:
        pass

def input_text_safe(text):
    clean_text = str(text)
    subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "input", "text", clean_text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def get_device_rx_bytes():
    try:
        out = subprocess.check_output([ADB_BIN, "-s", ADB_TARGET, "shell", "cat", "/proc/net/dev"], text=True, timeout=5)
        for line in out.splitlines():
            if "eth0:" in line:
                parts = line.split("eth0:")[1].split()
                return int(parts[0])
    except Exception:
        pass
    return 0

def guard_game_startup(pkg, platform):
    """
    启动守护探针：
    1. 区分“连接假死”（0 流量停滞）与“真下载热更”（流量持续增加，即使 500MB 也动态守护放行）。
    2. 自动检测并点击更新确认弹窗。
    3. 若真卡死无流量超过 60 秒，自动强杀重启重试。
    """
    # 启动前先强力唤醒模拟器并解锁屏幕，保持屏幕常亮
    ensure_screen_awake()
    print(f"[*] 启动游戏守护探针: 正在预唤醒客户端 [{pkg}] 并探测更新状态...")
    # 启动前彻底清理残留进程，避免历史孤儿进程叠加导致 OOM 黑屏
    force_kill_arknights(pkg)
    time.sleep(2)
    subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "start", "-n", f"{pkg}/com.u8.sdk.U8UnityContext"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    
    last_rx = get_device_rx_bytes()
    stall_sec = 0
    black_sec = 0
    total_dl_bytes = 0
    restarts = 0
    max_restarts = 3

    def _restart_client(reason: str) -> bool:
        nonlocal restarts, stall_sec, black_sec, start_time, last_rx
        if restarts >= max_restarts:
            print(f"[!] {reason}，且已达到最大重启次数 ({max_restarts})，交由后续流程处理。")
            return False
        restarts += 1
        print(f"[!] 警告: {reason}！正在执行深度清理并重启客户端 (第 {restarts}/{max_restarts} 次)...")
        force_kill_arknights(pkg, deep=True)
        reset_android_audio_services()
        time.sleep(2)
        ensure_screen_awake()
        subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "start", "-n", f"{pkg}/com.u8.sdk.U8UnityContext"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stall_sec = 0
        black_sec = 0
        start_time = time.time()
        last_rx = get_device_rx_bytes()
        return True

    start_time = time.time()
    while time.time() - start_time < 900:  # 最长宽限 15 分钟
        time.sleep(5)
        elapsed = time.time() - start_time

        # 1. 检测弹窗：自动确认热更下载对话框或公告
        xml = dump_ui_xml()
        if xml:
            confirm_pos = find_node_bounds(xml, text="确认") or find_node_bounds(xml, text="确定")
            if confirm_pos and ("更新" in xml or "下载" in xml or "资源" in xml or "新版本" in xml):
                print(f"[+] 检测到热更/资源确认弹窗，自动点击确认 ({confirm_pos[0]}, {confirm_pos[1]})...")
                tap_screen(confirm_pos[0], confirm_pos[1])
                time.sleep(2)
                continue

            if find_node_bounds(xml, text="活动公告") or find_node_bounds(xml, text="系统公告"):
                print("[+] 检测到游戏公告，自动关闭...")
                tap_screen(940, 104)
                time.sleep(2)

        # 2. 检查网络流量变化
        curr_rx = get_device_rx_bytes()
        diff = max(0, curr_rx - last_rx)
        last_rx = curr_rx

        if diff > 100 * 1024:  # 5 秒内流量超过 100KB，说明正在活跃下载更新包
            stall_sec = 0
            black_sec = 0
            total_dl_bytes += diff
            speed_kb = diff / 5.0 / 1024.0
            print(f"[+] 检测到游戏正在下载热更新数据... (已传输: {total_dl_bytes / 1024 / 1024:.1f} MB, 速率: {speed_kb:.1f} KB/s)")
            continue
        else:
            stall_sec += 5

        # 3. 进程存活、ANR 与纯黑屏强检（根治 sm-thread-http2 SIGSEGV/ANR 假就绪竞态）
        mains = count_arknights_mains(pkg)
        is_pkg_focused, has_anr = get_focus_state(pkg)

        if elapsed >= 15 and (mains == 0 or has_anr):
            reason = "检测到 ANR 无响应弹窗" if has_anr else f"客户端主进程 [{pkg}] 启动后闪退/死亡"
            if _restart_client(reason):
                continue
            break

        screen_black = is_screen_black() if elapsed >= 15 else False
        if screen_black:
            black_sec += 5
        else:
            black_sec = 0

        if black_sec >= 25 and total_dl_bytes == 0:
            if _restart_client(f"客户端启动后持续纯黑屏 {black_sec} 秒且无流量 (疑似 SIGSEGV/EGL 死锁)"):
                continue
            break

        # 4. 检查是否真正平稳就绪：主进程存活 + 前台聚焦无 ANR + 画面非纯黑 + 网络流量平稳
        if mains >= 1 and is_pkg_focused and not screen_black and elapsed >= 25:
            if stall_sec >= 15 and total_dl_bytes > 0:
                print(f"[✔] 热更下载与解包完成 (共下载 {total_dl_bytes / 1024 / 1024:.1f} MB)，客户端已平稳就绪！")
                return True
            elif stall_sec >= 15 and total_dl_bytes == 0:
                print("[+] 客户端启动平稳就绪 (主进程存活且画面正常渲染)，无需热更下载，交接给 MAA 任务链。")
                return True

        # 5. 兜底假死处理：若持续 60 秒 0 字节下载且仍未就绪，重启恢复
        if stall_sec >= 60 and total_dl_bytes == 0:
            if _restart_client("客户端启动 60 秒未就绪且无网络数据流动 (疑似 CDN 握手假死或音频栈死锁)"):
                continue
            break

    return True

def switch_game_profile(account_or_id, explicit_switch_key=None):
    """
    【MAA 原生触屏账号切换】— 不再读写/注入任何游戏配置文件，也无需账密。

    原理: 设备上可存在多个已登录账号(游戏账号管理列表)。MAA 的 StartUp 任务
    支持通过 account_name (登录名唯一子串，官服填尾号) 触屏点击切换到目标账号。
    因此这里不再做本地存档注入，仅做一次「账号上下文校验/提示」：
      - 目标账号有可用的切换标识(尾号) -> 交由 MAA StartUp.account_name 触屏切换；
      - 无标识则沿用设备当前已登录账号 (首次需用户手动触屏登录一次)。

    explicit_switch_key: 用户在网页端 StartUpTask 内显式填写的「切换账号尾号」，
    优先级高于账号记录自带的 account_name 标识。
    """
    if not account_or_id:
        return False
    if isinstance(account_or_id, dict):
        account = account_or_id
    else:
        account = get_account_by_id(account_or_id) or {"id": account_or_id, "name": account_or_id}

    global _NEED_ACCOUNT_SWITCH
    acc_name = account.get("name", "未命名账号")
    key = normalize_switch_key(explicit_switch_key) or get_account_switch_key(account)
    if not key:
        _NEED_ACCOUNT_SWITCH = False
        print(f"[!] 账号 [{acc_name}] 未设置切换标识(尾号)，将沿用设备当前已登录账号；如需切换请在网页端补充账号标识。")
        return True

    # 只读探测设备当前登录账号，决定是否需要触屏切换。
    # 关键：仅在「明确探测到不同账号」时才请求 MAA 触屏切换；
    # 探测不到 (''，会话不可读/未登录) 时一律不切换 —— 否则 MAA 的
    # AccountSwitchTask 会反复重启客户端寻找账号管理界面，产生大量孤儿进程直至 OOM。
    # 读应用私有 prefs 需要 adb root，先确保提权再探测。
    try:
        ensure_adb_root()
    except Exception:
        pass
    is_bili = (account.get("platform") == "Bilibili")
    target_pkg = "com.hypergryph.arknights.bilibili" if is_bili else "com.hypergryph.arknights"
    cur_key = get_device_active_account_key(pkg=target_pkg)
    if not cur_key:
        _NEED_ACCOUNT_SWITCH = False
        print(f"[!] 无法读取设备当前登录账号 (可能未登录/会话已失效)，本次不触发触屏切换，"
              f"将直接以设备现状运行；如需切换请先在网页端手动触屏登录目标账号 [{acc_name}]。")
    elif cur_key == key:
        _NEED_ACCOUNT_SWITCH = False
        print(f"[+] 设备当前已登录目标账号 [{acc_name}] (尾号 {key})，无需切换。")
    else:
        _NEED_ACCOUNT_SWITCH = True
        print(f"[+] 检测到设备当前账号(尾号 {cur_key}) 与目标账号 [{acc_name}] (尾号 {key}) 不同，"
              f"将由 MAA StartUp 触屏切换已登录账号。")
    # 触屏切换交由 MAA StartUp 完成，这里恒返回 True（切换失败由 MAA 任务链反馈）
    return True

def _maa_resource_override_tasks():
    """返回登录 ROI、B服语音弹窗与启动等待的增量任务覆盖。"""
    return build_task_overrides()


def ensure_maa_resource_override():
    """
    合并官方活动任务与本地通用覆盖，返回单一增量资源目录。

    MAA 的 Asst.load(path, incremental_path) 只接受一个增量资源根，因此先把官方
    cache/resource/tasks 与本地覆盖合并到 resource_override，保持官方任务优先、
    本地通用覆盖修复界面差异的加载顺序。
    """
    try:
        official_tasks = maa_resource_manager.load_official_tasks(MAA_DIR)
        target = maa_resource_manager.write_incremental_tasks(MAA_DIR, _maa_resource_override_tasks())
        if official_tasks:
            print(f"[+] 已合并 {len(official_tasks)} 个官方活动任务与本地通用覆盖: {target}")
        else:
            print(f"[!] 官方活动任务缓存不可用，本次仅加载本地通用覆盖: {target}")
        return MAA_RESOURCE_OVERRIDE_DIR
    except Exception as e:
        print(f"[!] 写入 MAA 增量资源失败 ({e})，将使用上游原始资源。")
        return None


# 托管日志硬上限：超过就只保留最新的 64MB（删掉最旧的部分）
MAX_LOG_BYTES = 64 * 1024 * 1024


def trim_log_tail(log_path, max_bytes=MAX_LOG_BYTES):
    """
    日志超过上限时原地裁剪，只保留最新 max_bytes 字节。

    刻意用「原地覆盖 + truncate」而不是 mv 换文件：cron.log 由 `>> cron.log`
    的 shell 持有 O_APPEND 句柄，替换 inode 会让后续写入落到已 unlink 的旧
    inode 上，日志会凭空丢失。原地截断可以保持 inode 不变。
    """
    try:
        size = log_path.stat().st_size
        if size <= max_bytes:
            return 0
        tmp = log_path.with_name(log_path.name + ".trim")
        with open(log_path, "rb") as src, open(tmp, "wb") as dst:
            src.seek(size - max_bytes)
            src.readline()  # 丢掉可能被截断的半行
            shutil.copyfileobj(src, dst, 1024 * 1024)
        with open(tmp, "rb") as src, open(log_path, "r+b") as dst:
            dst.seek(0)
            dst.truncate()
            shutil.copyfileobj(src, dst, 1024 * 1024)
        try:
            tmp.unlink()
        except Exception:
            pass
        return size - max_bytes
    except Exception:
        return 0


def enforce_log_limits():
    """每轮任务开始前统一执行日志上限（asst.log / asst.bak.log / cron.log）。"""
    trimmed = []
    for p in (MAA_DIR / "debug" / "asst.log",
              MAA_DIR / "debug" / "asst.bak.log",
              BASE_DIR / "cron.log"):
        cut = trim_log_tail(p)
        if cut:
            trimmed.append((p.name, cut))
    for name, cut in trimmed:
        print(f"[*] 日志超限已裁剪: {name} 删除最旧 {cut / 1024 / 1024:.1f} MB (保留最新 64 MB)")
    return trimmed


def rotate_asst_log():
    """
    每轮任务开始前把 MAA 日志轮转一次 (asst.log -> asst.bak.log)。

    MaaCore 自带 64MB 上限轮转，触发点不可控——可能正好落在任务执行中途。
    一旦中途轮转，网页只读 asst.log，「运行批次」就从轮转点开始，前面的
    StartUp/Recruit/Infrast/Fight 全部丢失，也不会出现"本轮全部完成"总结，
    看起来就像任务没结束。改为每轮固定轮转后，asst.log 恒等于当前这一轮。
    """
    try:
        log_path = MAA_DIR / "debug" / "asst.log"
        if not log_path.exists() or log_path.stat().st_size == 0:
            return False
        bak = log_path.with_name("asst.bak.log")
        try:
            if bak.exists():
                bak.unlink()
        except Exception:
            pass
        log_path.rename(bak)
        return True
    except Exception:
        return False


def preflight_fight_resources(account, task_type, extra_args=None):
    """在启动游戏前验证作战关卡导航资源，缺失时尝试同步一次发布包任务。"""
    extra_args = extra_args or {}
    if task_type == "daily":
        stages = []
        record = db.get_maa_config(account.get("id"))
        queue = record.get("config", {}).get("TaskQueue", []) if isinstance(record, dict) else []
        for item in queue:
            if not isinstance(item, dict) or item.get("$type") != "FightTask" or not item.get("IsEnable", True):
                continue
            plan = item.get("StagePlan", [])
            if isinstance(plan, str):
                plan = [s.strip() for s in plan.split(",") if s.strip()]
            if not plan:
                plan = [item.get("Stage", "1-7")]
            stages.extend(str(stage).strip() for stage in plan if str(stage).strip())
        if not stages:
            stages = [item["stage"] for item in build_daily_fight_specs(account.get("fight", {}))]
        if account.get("fight", {}).get("annihilation_monday", True) and datetime.datetime.now().weekday() == 0:
            stages.insert(0, "Annihilation")
    elif task_type == "fight":
        stages = [str(extra_args.get("stage") or account.get("fight", {}).get("manual_stage") or "1-7")]
    else:
        return True
    platform = account.get("platform", "Official")
    try:
        task_count = maa_resource_manager.sync_official_tasks(MAA_DIR, timeout=20)
        print(f"[+] 官方活动任务已同步: {task_count} 个", flush=True)
    except Exception as e:
        print(f"[!] 官方活动任务同步失败，将使用现有缓存: {e}", flush=True)
    missing = maa_resource_manager.missing_stage_navigations(MAA_DIR, stages, platform)
    if missing:
        message = f"账号 [{account.get('name', account.get('id'))}] 无法执行作战：{', '.join(missing)} 缺少 MAA 导航任务。已停止任务，未刷兜底关卡。"
        print(f"[!] {message}", flush=True)
        try:
            notifier.dispatch_account_notify(account, "【明日方舟托管中止】作战资源缺失", message, event_type="on_error")
        except Exception:
            pass
        return False
    print(f"[✔] 作战资源预检通过: {', '.join(stages)}", flush=True)
    return True


def run_task(task_type="daily", extra_args=None):
    global CURRENT_ACCOUNT_DATA
    if extra_args is None:
        extra_args = {}

    target_acc_id = extra_args.get("account_id")
    account = get_account_by_id(target_acc_id)
    if not account:
        print(f"[!] 错误: 未找到目标账号 ID: {target_acc_id}，任务中止！")
        return False

    # 1. 获取全局排他锁，防止任何并发执行导致抢占模拟器或串号
    if not acquire_runner_lock():
        print(f"[!] 警告: 检测到另一任务实例正在执行，为保护托管状态防止冲突，本次任务安全退出。")
        return False

    global _TASK_SUCCEEDED
    _TASK_SUCCEEDED = False
    _run_log_start = 0
    try:
        _run_log_start = (BASE_DIR / "cron.log").stat().st_size
    except Exception:
        pass

    CURRENT_ACCOUNT_DATA = account
    global CURRENT_RECRUIT_CONFIRMED, FAILED_TASKCHAINS, CURRENT_ASST_INSTANCE, ACCOUNT_SWITCH_FAILURES
    global EXPECTED_FIGHT_STAGES, ACTUAL_FIGHT_STAGES, FIGHT_TASK_STAGES, VERIFIED_FIGHT_TASKS
    CURRENT_RECRUIT_CONFIRMED = 0
    FAILED_TASKCHAINS = set()
    EXPECTED_FIGHT_STAGES = []
    ACTUAL_FIGHT_STAGES = set()
    FIGHT_TASK_STAGES = {}
    VERIFIED_FIGHT_TASKS = set()
    ACCOUNT_SWITCH_FAILURES = 0
    mark_running_task(account, True)

    # 日志隔离：让 asst.log 只包含当前这一轮，避免 MaaCore 中途 64MB 轮转
    # 导致网页只看到半截日志（表现为"任务没有结束"）
    if rotate_asst_log():
        print("[*] 已轮转上一轮 MAA 日志 (asst.log -> asst.bak.log)")

    # 日志上限：asst.log / asst.bak.log / cron.log 超过 64MB 即删除最旧部分
    enforce_log_limits()

    try:
        if not preflight_fight_resources(account, task_type, extra_args):
            return False
        # 鹰角官方服 / Bilibili服状态前置自检 (维护停服跳过 / 强制大更先行)
        platform = account.get("platform", "Official")
        guard = hypergryph_guard.preflight_check(ADB_BIN, ADB_TARGET, platform=platform)
        if guard.get("is_maintenance"):
            print(f"[!] {guard['reason']}，安全跳过本次挂机任务！")
            try:
                notifier.dispatch_account_notify(account, "【明日方舟托管跳过】官方维护中", f"### 游戏服务器停服维护中\n- **原因**: {guard['reason']}\n- **状态**: 自动跳过当前挂机时段，待开服后恢复执行", event_type="on_daily_summary")
            except Exception:
                pass
            _TASK_SUCCEEDED = True
            return True
        if guard.get("need_update"):
            print(f"[!] {guard['reason']}，正在先触发大版本覆盖升级...")
            plat_flag = "--bilibili" if platform == "Bilibili" else "--official"
            upd_res = subprocess.run(["bash", str(BIN_DIR / "update_arknights.sh"), plat_flag])
            if upd_res.returncode != 0:
                guard_after = hypergryph_guard.preflight_check(ADB_BIN, ADB_TARGET, platform=platform)
                if guard_after.get("need_update"):
                    print(f"[✘] 大版本自动升级失败 (rc={upd_res.returncode})，客户端仍落后 ({guard_after['reason']})，中止本次任务避免旧版空转！")
                    return False

        # 任务启动前：必须确保全局 ADB 连通、模拟器彻底唤醒并常亮
        ensure_screen_awake()
        # 启动前处理：双平台互斥强杀
        is_bili = (account.get("platform") == "Bilibili")
        _pkg_pre = "com.hypergryph.arknights.bilibili" if is_bili else "com.hypergryph.arknights"
        _opp_pkg = "com.hypergryph.arknights" if is_bili else "com.hypergryph.arknights.bilibili"

        # 彻底强杀对立平台进程，释放 GPU 与显存，保障双平台互斥独占
        try:
            force_kill_arknights(_opp_pkg, deep=True)
            force_kill_arknights("com.bilibili.arknights", deep=True)
        except Exception:
            pass

        if task_type == "copilot":
            cur_target = get_live_adb_target()
            res = subprocess.run([ADB_BIN, "-s", cur_target, "shell", "pidof", _pkg_pre],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3)
            if res.stdout.strip():
                print(f"[*] Copilot 自动作战：检测到游戏已在运行中 (PID={res.stdout.strip()})，保留现场不强杀！")
            else:
                try:
                    force_kill_arknights(_pkg_pre)
                except Exception:
                    pass
        else:
            try:
                force_kill_arknights(_pkg_pre)
            except Exception:
                pass

        # 该账号是否具备 MAA 桌面版协议 TaskQueue (提前读取，供账号切换判定使用)
        custom_task_queue = None
        maa_cfg_record = db.get_maa_config(account.get("id"))
        if maa_cfg_record and isinstance(maa_cfg_record.get("config"), dict):
            q = maa_cfg_record["config"].get("TaskQueue")
            if isinstance(q, list) and len(q) > 0:
                custom_task_queue = q

        # 用户在网页端 StartUpTask 内显式填写的「切换账号尾号」(优先于账号记录标识)
        explicit_switch_key = ""
        if custom_task_queue:
            for _t in custom_task_queue:
                if _t.get("$type") == "StartUpTask":
                    explicit_switch_key = str(_t.get("AccountName", "") or "").strip()
                    break

        # 账号切换采用 MAA 原生触屏方式 (StartUp.account_name)，不读写任何配置文件
        switch_game_profile(account, explicit_switch_key=explicit_switch_key)
        acc_name = account.get("name", "默认账号")
        print(f"[*] 启动任务: {task_type} · 目标账号: [{acc_name}] (ID: {account.get('id')})")

        # 启动下载守护与前置假死看门狗
        pkg = "com.hypergryph.arknights.bilibili" if is_bili else "com.hypergryph.arknights"
        cur_target = get_live_adb_target()
        res_pid = subprocess.run([ADB_BIN, "-s", cur_target, "shell", "pidof", pkg],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3)
        if task_type == "copilot" and res_pid.stdout.strip():
            print("[+] Copilot 自动作战：游戏已在运行，跳过冷启动与更新探测看门狗。")
        else:
            guard_game_startup(pkg, account.get("platform", "Official"))

        load_owned_6stars(account.get("id"))
    
        print(f"[*] 正在初始化 MAA 官方核心引擎: {MAA_DIR}")
        resource_override = ensure_maa_resource_override()
        if resource_override:
            print(f"[+] 已启用 MAA 官方活动任务与通用覆盖: {resource_override}")
            Asst.load(path=MAA_DIR, incremental_path=resource_override)
        else:
            Asst.load(path=MAA_DIR)
        asst = Asst(callback=log_callback)
        CURRENT_ASST_INSTANCE = asst
    
        asst.set_instance_option(InstanceOptionType.touch_type, "adb")
    
        # 连接前置唤醒与截屏管道健康体检 (防止 SurfaceFlinger 假死导致 asst.connect 挂死)
        ensure_screen_awake()
        if not check_screencap_healthy(timeout=6):
            print("[!] 截屏探测超时或异常 (疑似 SurfaceFlinger 死锁)，正在自动重启模拟器容器自愈...")
            recover_emulator()

        print(f"[*] 正在连接 ADB ({ADB_TARGET})...")
        if not asst.connect(ADB_BIN, ADB_TARGET):
            print("[*] ADB 连接失败 (可能容器无响应或假死)，尝试重启模拟器容器自愈...")
            recover_emulator()
            if not asst.connect(ADB_BIN, ADB_TARGET):
                print("[!] 模拟器唤醒后依然无法连接，任务中止")
                return False

        ensure_screen_awake()
        print(f"[+] ADB 连接就绪 (已唤醒屏幕与解锁)，配置任务队列: {task_type}")

        # 校准时区为北京时间 (redroid 默认 GMT，会导致游戏内时间错位 8 小时)
        try:
            tz = subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "getprop", "persist.sys.timezone"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5).stdout.strip()
            if tz != "Asia/Shanghai":
                subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "setprop", "persist.sys.timezone", "Asia/Shanghai"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "setprop", "ro.boot.timezone", "Asia/Shanghai"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                print("[+] 已将模拟器时区校准为 Asia/Shanghai。")
        except Exception:
            pass

        # 检查该账号是否具备 MAA 桌面版协议 TaskQueue (上面已提前读取)
        if task_type in ("daily", "maa_queue") and custom_task_queue:
            print(f"[+] 正在装配 MAA 桌面版 TaskQueue 任务队列 (共 {len(custom_task_queue)} 项)...")
            platform = account.get("platform", "Official")
            for t_item in custom_task_queue:
                if not t_item.get("IsEnable", True):
                    continue
                t_type = t_item.get("$type", "")

                if t_type == "StartUpTask":
                    # 【MAA 原生触屏账号切换】不读写任何游戏配置文件、无需账密。
                    # 通过 account_name 传入目标账号尾号/标识，MAA 在设备已登录账号
                    # 列表中触屏点击切换 (MAA 官方支持的 StartUp.account_name 能力)。
                    client_type = platform
                    if t_item.get("ClientType") and t_item.get("ClientType") != platform:
                        print(f"[+] 账号 [{account.get('name')}] 属于 {platform} 平台，自动校正 StartUpTask.ClientType: {t_item.get('ClientType')} -> {platform}")
                    su_params = {
                        "client_type": client_type,
                        "start_game_enabled": bool(t_item.get("StartGame", True))
                    }
                    switch_key = get_account_switch_key(account)
                    # 优先用户显式配置的 AccountName，其次用账号自身标识尾号
                    explicit = str(t_item.get("AccountName", "")).strip()
                    account_switch_name = normalize_switch_key(explicit) or switch_key
                    # 仅当设备当前不是目标账号时才触屏切换；已在目标账号则跳过切换，
                    # 避免 MAA AccountSwitchTask 反复找不到账号管理界面而失败。
                    if account_switch_name and _NEED_ACCOUNT_SWITCH:
                        su_params["account_name"] = account_switch_name
                        print(f"[+] StartUp 触屏切换目标账号: {account_switch_name}")
                    elif account_switch_name:
                        print(f"[+] 设备已在目标账号 [{account_switch_name}]，跳过触屏切换。")
                    asst.append_task("StartUp", su_params)

                elif t_type == "RecruitTask":
                    daily_limit = int(t_item.get("MaxTimes", 4))
                    acc_id = account.get("id")
                    cur_r_stats = db.update_account_recruit_progress(acc_id, 0)
                    today_count = int(cur_r_stats.get("today_count", 0)) if cur_r_stats else 0
                    remaining_quota = max(0, daily_limit - today_count)
                    run_allowance = min(4, remaining_quota)

                    # 官方默认：自动选择 3/4/5★ 干员，时长拉满；仅 6★ 由用户决定是否自动确认
                    select_stars = [3, 4, 5]
                    confirm_stars = [3, 4, 5]
                    if t_item.get("Level6Choose", False):
                        confirm_stars.append(6)

                    r_params = {
                        "refresh": bool(t_item.get("ForceRefresh", True)),
                        "select": select_stars,
                        "confirm": confirm_stars if run_allowance > 0 else [],
                        "times": run_allowance if run_allowance > 0 else 0,
                        "set_time": True,
                        "level3_use_time": 540,
                        "level4_use_time": 540,
                        "extra_tags_mode": 0,
                        "skip_robot": True,
                        "expedite": False
                    }
                    asst.append_task("Recruit", r_params)

                elif t_type == "AnnihilationTask":
                    # 刷剿灭本质是特化的理智作战 (周计划门控)
                    ws = t_item.get("WeeklySchedule", {})
                    day_keys = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
                    cur_day = day_keys[datetime.datetime.now().weekday()]
                    if not ws.get(cur_day, False):
                        print(f"[+] 任务 [刷剿灭] 周计划判定：今日 ({cur_day}) 不执行剿灭，安全跳过。")
                        continue
                    stage = str(t_item.get("Stage", "Annihilation")).strip() or "Annihilation"
                    if stage == "Annihilation":
                        # 防御性：先打当期剿灭；若当期不可用 (MAA 找不到剿灭入口即直接结束)，再由常驻龙门市区兜底
                        print(f"[+] 装配剿灭任务: 当期剿灭 (不可用时回退常驻龙门市区 LungmenDowntown)")
                        asst.append_task("Fight", {
                            "stage": "Annihilation",
                            "series": -1, "medicine": 0, "stone": 0,
                            "expiring_medicine": 0, "report_to_penguin": False
                        })
                        asst.append_task("Fight", {
                            "stage": "LungmenDowntown@Annihilation",
                            "series": -1, "medicine": 0, "stone": 0,
                            "expiring_medicine": 0, "report_to_penguin": False
                        })
                    else:
                        print(f"[+] 装配剿灭任务: 指定常驻关卡 {stage}")
                        asst.append_task("Fight", {
                            "stage": stage,
                            "series": -1, "medicine": 0, "stone": 0,
                            "expiring_medicine": 0, "report_to_penguin": False
                        })

                elif t_type == "InfrastTask":
                    mode_str = str(t_item.get("Mode", "Default"))
                    drones_target = t_item.get("UsesOfDrones", "PureGold")
                    dorm_threshold = float(t_item.get("DormThreshold", 50)) / 100.0

                    # 设施列表排序与开关解析
                    default_facilities = ["Mfg", "Trade", "Control", "Power", "Reception", "Office", "Dorm", "Processing", "Training"]
                    room_list = t_item.get("RoomList", [])
                    if room_list and isinstance(room_list, list):
                        facility_targets = [r["Room"] for r in room_list if r.get("IsEnabled", True) and r.get("Room") in default_facilities]
                    else:
                        facility_targets = ["Mfg", "Trade", "Control", "Power", "Reception", "Office", "Dorm", "Processing"]

                    if mode_str == "Rotation":
                        # 队列轮换：跳过控制中枢/发电站/宿舍/办公室
                        asst.append_task("Infrast", {
                            "facility": facility_targets,
                            "mode": 20000,
                            "drones": drones_target,
                            "threshold": dorm_threshold,
                            "dorm_notstationed_enabled": False
                        })
                    elif mode_str == "Custom":
                        # 自定义：读取用户导入的排班文件 (账号维度)
                        fname = str(t_item.get("Filename", "")).strip()
                        plan_file = resolve_infrast_file(fname, account_id=account.get("id"))
                        if not plan_file or not os.path.exists(plan_file):
                            print(f"[!] 自定义基建模式未找到排班文件 (Filename={fname or '空'})，自动回退为常规模式执行。")
                            asst.append_task("Infrast", {
                                "facility": facility_targets,
                                "mode": 0,
                                "drones": drones_target,
                                "threshold": dorm_threshold,
                                "replenish": bool(t_item.get("OriginiumShardAutoReplenishment", False)),
                                "dorm_notstationed_enabled": bool(t_item.get("DormFilterNotStationed", True)),
                                "dorm_trust_enabled": bool(t_item.get("DormTrustEnabled", True)),
                                "reception_message_board": bool(t_item.get("ReceptionMessageBoard", True)),
                                "reception_clue_exchange": bool(t_item.get("ReceptionClueExchange", True)),
                                "reception_send_clue": bool(t_item.get("SendClue", True))
                            })
                        else:
                            plan_idx = calculate_plan_index(plan_file)
                            asst.append_task("Infrast", {
                                "facility": facility_targets,
                                "mode": 10000,
                                "filename": plan_file,
                                "plan_index": plan_idx,
                                "drones": drones_target,
                                "threshold": dorm_threshold,
                                "replenish": bool(t_item.get("OriginiumShardAutoReplenishment", False)),
                                "dorm_notstationed_enabled": bool(t_item.get("DormFilterNotStationed", True)),
                                "dorm_trust_enabled": bool(t_item.get("DormTrustEnabled", True)),
                                "reception_message_board": bool(t_item.get("ReceptionMessageBoard", True)),
                                "reception_clue_exchange": bool(t_item.get("ReceptionClueExchange", True)),
                                "reception_send_clue": bool(t_item.get("SendClue", True))
                            })
                    else:
                        # 常规模式 (算法自动最优换班)
                        asst.append_task("Infrast", {
                            "facility": facility_targets,
                            "mode": 0,
                            "drones": drones_target,
                            "threshold": dorm_threshold,
                            "replenish": bool(t_item.get("OriginiumShardAutoReplenishment", False)),
                            "dorm_notstationed_enabled": bool(t_item.get("DormFilterNotStationed", True)),
                            "dorm_trust_enabled": bool(t_item.get("DormTrustEnabled", True)),
                            "reception_message_board": bool(t_item.get("ReceptionMessageBoard", True)),
                            "reception_clue_exchange": bool(t_item.get("ReceptionClueExchange", True)),
                            "reception_send_clue": bool(t_item.get("SendClue", True))
                        })

                elif t_type == "FightTask":
                    # 检查周计划
                    if t_item.get("UseWeeklySchedule"):
                        ws = t_item.get("WeeklySchedule", {})
                        day_keys = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
                        cur_day = day_keys[datetime.datetime.now().weekday()]
                        if not ws.get(cur_day, True):
                            print(f"[+] 任务 [{t_item.get('Name', '理智作战')}] 周计划判定：今日 ({cur_day}) 不在计划内，安全跳过。")
                            continue

                    stage_plan = t_item.get("StagePlan", [])
                    if isinstance(stage_plan, str):
                        stage_plan = [s.strip() for s in stage_plan.split(",") if s.strip()]
                    if not stage_plan:
                        stage_plan = [t_item.get("Stage", "1-7")]

                    # 关卡可用性校验与过期活动安全保底
                    valid_stages = []
                    fallback_stage = "1-7"
                    try:
                        import maa_config_adapter as _mca
                        for stg in stage_plan:
                            is_open, open_reason = _mca.is_stage_open_today(stg, client_type=account.get("platform", "Official"))
                            if not is_open:
                                print(f"[!] 理智作战: 关卡 [{stg}] {open_reason}，无法安排作战！", flush=True)
                            else:
                                valid_stages.append(stg)
                    except Exception as _e:
                        print(f"[!] 理智作战: 关卡状态预检异常: {_e}，维持原关卡列表", flush=True)
                        valid_stages = list(stage_plan)

                    if not valid_stages:
                        print(f"[!] 理智作战: 原计划关卡 ({', '.join(stage_plan)}) 今日均无法进入，触发安全保底机制：自动回退至日常兜底关卡 [{fallback_stage}]。", flush=True)
                        valid_stages = [fallback_stage]

                    for stg in valid_stages:
                        f_params = {
                            "stage": stg,
                            "series": int(t_item.get("Series", 0)),
                            "medicine": int(t_item.get("MedicineCount", 0)) if t_item.get("UseMedicine") else 0,
                            "stone": int(t_item.get("StoneCount", 0)) if t_item.get("UseStone") else 0,
                            "expiring_medicine": 999 if t_item.get("UseExpiringMedicine", True) else 0,
                            "report_to_penguin": False
                        }
                        fight_task_id = asst.append_task("Fight", f_params)
                        FIGHT_TASK_STAGES[fight_task_id] = [stg]

                elif t_type == "DepotMaintainTask":
                    # 活动期间跳过库存保持检查 (优先理智刷活动)
                    if t_item.get("SkipDuringActivity", True):
                        try:
                            import maa_config_adapter as _mca
                            _is_act, _act_name = _mca.is_any_activity_active(account.get("platform", "Official"))
                            if _is_act:
                                print(f"[+] 库存保持: 检测到当期正在开放活动 [{_act_name}]，已按配置自动跳过库存保持，全力保留理智刷取活动关卡！")
                                continue
                        except Exception as _e:
                            pass
                    if t_item.get("UpdateDepot", True):
                        asst.append_task("Depot")
                    # 依据最近一次仓库识别缓存，仅对「实际缺口」安排作战 (对齐 MAA 库存保持语义)：
                    #   need = 目标库存 - 当前持有；need<=0 直接跳过；need>0 只刷「缺口数量」而非绝对目标。
                    # 避免把已达标的计划也全部空刷一遍。
                    depot_cache = load_account_depot(account.get("id"))
                    only_first = bool(t_item.get("OnlyFirstInsufficientPlan", True))
                    planned = 0
                    for p in t_item.get("PlanList", []):
                        if not (p.get("Stage") and p.get("DropId")):
                            continue
                        target = int(p.get("DropCount", 0) or 0)
                        have = int(depot_cache.get(str(p["DropId"]), 0) or 0)
                        need = target - have
                        if need <= 0:
                            print(f"[+] 库存保持: 材料 {p['DropId']} 已有 {have} >= 目标 {target}，跳过 {p['Stage']}。")
                            continue

                        # 校验关卡今日是否开放 (PR 芯片 / 资源本周轮换 / 活动有效性)
                        try:
                            import maa_config_adapter as _mca
                            is_open, open_reason = _mca.is_stage_open_today(p["Stage"], client_type=account.get("platform", "Official"))
                            if not is_open:
                                print(f"[+] 库存保持: 材料 {p['DropId']} 缺口 {need} (目标 {target} / 现有 {have})，但关卡 {p['Stage']} {open_reason}，跳过并顺延检查后续缺口计划。")
                                continue
                        except Exception as _e:
                            print(f"[!] 库存保持: 校验关卡 {p['Stage']} 开放日异常: {_e}，仍尝试继续")

                        asst.append_task("Fight", {
                            "stage": p["Stage"],
                            "series": 0,
                            "medicine": int(p.get("MedicineCount", 0)) if p.get("UseMedicine") else 0,
                            "stone": int(p.get("StoneCount", 0)) if p.get("UseStone") else 0,
                            "drops": {str(p["DropId"]): need},
                            "report_to_penguin": False
                        })
                        print(f"[+] 库存保持: 材料 {p['DropId']} 缺口 {need} (目标 {target} / 现有 {have})，安排刷取 {p['Stage']}。")
                        planned += 1
                        if only_first:
                            print("[+] 库存保持: 仅补足首个缺口计划 (OnlyFirstInsufficientPlan)，其余交由下次运行。")
                            break
                    if planned == 0:
                        print("[+] 库存保持: 所有目标材料均已达标或今日对应关卡未开放，本次无需安排供应链刷取。")

                elif t_type == "MallTask":
                    first_raw = t_item.get("FirstList") or t_item.get("BuyFirst", ["赤金", "招聘许可", "龙门币"])
                    black_raw = t_item.get("BlackList") or t_item.get("Blacklist", ["碳", "家具", "加急许可"])
                    if isinstance(first_raw, str):
                        buy_first = [x.strip() for x in re.split(r"[:：;,；]+", first_raw) if x.strip()]
                    else:
                        buy_first = first_raw
                    if isinstance(black_raw, str):
                        blacklist = [x.strip() for x in re.split(r"[:：;,；]+", black_raw) if x.strip()]
                    else:
                        blacklist = black_raw

                    asst.append_task("Mall", {
                        "shopping": bool(t_item.get("Shopping", True)),
                        "buy_first": buy_first,
                        "blacklist": blacklist,
                        "reserve_max_credit": bool(t_item.get("ReserveMaxCredit", True)),
                        "only_buy_discount": bool(t_item.get("OnlyBuyDiscount", False)),
                        "force_shopping_if_credit_full": bool(t_item.get("ShoppingIgnoreBlackListWhenFull", False)),
                        "visit_friends": bool(t_item.get("VisitFriends", True)),
                        "credit_fight": bool(t_item.get("CreditFight", False)),
                        "formation_index": int(t_item.get("CreditFightFormation", 0))
                    })

                elif t_type == "AwardTask":
                    asst.append_task("Award", {
                        "award": bool(t_item.get("Award", True)),
                        "mail": bool(t_item.get("Mail", True)),
                        "recruit": bool(t_item.get("FreeGacha", True)),
                        "orundum": bool(t_item.get("Orundum", True)),
                        "mining": bool(t_item.get("Mining", True)),
                        "specialaccess": bool(t_item.get("SpecialAccess", True))
                    })

                elif t_type == "UserDataUpdateTask":
                    if t_item.get("UpdateDepot", True):
                        asst.append_task("Depot")
                    if t_item.get("UpdateOperBox", True):
                        asst.append_task("OperBox")

        elif task_type == "daily":
            infrast_cfg = account.get("infrast", {})
            fight_cfg = account.get("fight", {})
            daily_fight_specs = build_daily_fight_specs(fight_cfg)
            EXPECTED_FIGHT_STAGES = [item["stage"] for item in daily_fight_specs]
            if fight_cfg.get("annihilation_monday", True) and datetime.datetime.now().weekday() == 0:
                EXPECTED_FIGHT_STAGES.insert(0, "Annihilation")
            recruit_cfg = account.get("recruit", {})
            mall_cfg = account.get("mall", {})
            award_cfg = account.get("award", {})
    
            infrast_file = resolve_infrast_file(infrast_cfg.get("plan_file", ""), account_id=account.get("id"))
            plan_idx = calculate_plan_index(infrast_file)
            print(f"[+] 基建排班表: {infrast_file}, 启用班次: {plan_idx}")
    
            # 1. 开始唤醒 (与指定账号平台对齐)
            platform = account.get("platform", "Official")
            t1 = asst.append_task("StartUp", {
                "client_type": platform,
                "start_game_enabled": True
            })
    
            # 2. 自动公招 (支持日限额、04:00 重置、刷新优先与严禁加急券)
            recruit_cfg = account.get("recruit", {})
            recruit_enabled = recruit_cfg.get("enabled", True)
            daily_limit = int(recruit_cfg.get("daily_limit", 4))
            acc_id = account.get("id")

            cur_r_stats = db.update_account_recruit_progress(acc_id, 0)
            today_count = int(cur_r_stats.get("today_count", 0)) if cur_r_stats else 0
            remaining_quota = max(0, daily_limit - today_count)
            run_allowance = min(4, remaining_quota)

            print(f"[+] 公招限额计算: 每日上限={daily_limit}次, 今日已用={today_count}次, 本次允许开新槽={run_allowance}次")

            strat = recruit_cfg.get("select_6star_strategy", "notify_user")
            confirm_list = [3, 4, 5] if strat == "notify_user" else [3, 4, 5, 6]

            if recruit_enabled and run_allowance > 0:
                t2 = asst.append_task("Recruit", {
                    "refresh": True,
                    "select": [4, 5, 6],
                    "confirm": confirm_list,
                    "times": run_allowance,
                    "set_time": True,
                    "level3_use_time": 540,
                    "level4_use_time": 540,
                    "expedited": False
                })
            else:
                print("[+] 今日公招配额已达上限，本次仅收取已完成干员与刷新词条，绝不开新槽。")
                t2 = asst.append_task("Recruit", {
                    "refresh": True,
                    "select": [4, 5, 6],
                    "confirm": [],
                    "times": 0,
                    "expedited": False
                })
    
            # 3. 基建换班 (支持自定义排班表模式 VS 原生一键轮换懒癌模式)
            infrast_mode_type = infrast_cfg.get("mode", "custom_plan")
            drones_target = infrast_cfg.get("drones", "Money")
            dorm_threshold = infrast_cfg.get("threshold", 50)
    
            if infrast_mode_type in ("daily_once", "auto_rotation"):
                print(f"[+] 基建换班模式: 【一天一登 / 原生一键轮换模式】 (无需外部排班表)")
                t3 = asst.append_task("Infrast", {
                    "facility": ["Mfg", "Trade", "Control", "Power", "Reception", "Office", "Dorm", "Processing"],
                    "mode": 0,
                    "drones": drones_target,
                    "threshold": dorm_threshold,
                    "dorm_not_stationed_enabled": False
                })
            else:
                print(f"[+] 基建换班模式: 【自定义排班表】 ({infrast_file}, 启用班次: {plan_idx})")
                t3 = asst.append_task("Infrast", {
                    "facility": ["Mfg", "Trade", "Control", "Power", "Reception", "Office", "Dorm", "Processing"],
                    "mode": 10000,
                    "filename": infrast_file,
                    "plan_index": plan_idx,
                    "drones": drones_target,
                    "threshold": dorm_threshold,
                    "dorm_not_stationed_enabled": infrast_cfg.get("dorm_not_stationed_enabled", False),
                    "dorm_trust_enabled": infrast_cfg.get("dorm_trust_enabled", True),
                    "fiammetta_recovery_enabled": True
                })
    
            # 4. 刷剿灭 (周计划仅周一运行)
            is_monday = (datetime.datetime.now().weekday() == 0)
            annihilation_task = None
            if fight_cfg.get("annihilation_monday", True) and is_monday:
                print("[+] 检测到今天是周一，排入每周剿灭清理任务...")
                annihilation_task = asst.append_task("Fight", {
                    "stage": "Annihilation",
                    "series": -1,
                    "medicine": 0,
                    "stone": 0,
                    "report_to_penguin": False
                })
                FIGHT_TASK_STAGES[annihilation_task] = ["Annihilation"]
    
            # 5 & 6. 理智作战 (手动模式只执行指定关卡，不再静默追加兜底关卡)
            fight_tasks = []
            for f_params in daily_fight_specs:
                fid = asst.append_task("Fight", f_params)
                FIGHT_TASK_STAGES[fid] = [f_params["stage"]]
                fight_tasks.append((f_params["stage"], fid))
    
            # 7. 信用收支
            t7 = asst.append_task("Mall", {
                "shopping": mall_cfg.get("enabled", True),
                "buy_first": mall_cfg.get("buy_first", ["赤金", "招聘许可", "龙门币"]),
                "blacklist": mall_cfg.get("blacklist", ["碳", "家具", "加急许可"]),
                "reserve_max_credit": mall_cfg.get("reserve_max_credit", True)
            })
    
            # 8. 领取奖励
            t8 = asst.append_task("Award", {
                "award": award_cfg.get("enabled", True),
                "mail": award_cfg.get("mail", True),
                "free_gacha": award_cfg.get("free_gacha", True),
                "orundum": award_cfg.get("orundum", True),
                "mining": award_cfg.get("mining", True),
                "special_access": award_cfg.get("special_access", True)
            })
    
            # 9. 仓库数据全量扫描更新
            t9 = asst.append_task("Depot")
    
            print(f"[+] 规范化任务链已装配: StartUp={t1}, Recruit={t2}, Infrast={t3}, 剿灭(周一)={annihilation_task}, 战斗={fight_tasks}, 信用={t7}, 奖励={t8}, 仓库={t9}")
    
        elif task_type == "startup":
            asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
    
        elif task_type == "recruit":
            asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
            strat = account.get("recruit", {}).get("select_6star_strategy", "notify_user")
            confirm_list = [3, 4, 5] if strat == "notify_user" else [3, 4, 5, 6]
            asst.append_task("Recruit", {
                "refresh": True, "select": [4, 5, 6], "confirm": confirm_list, "times": 4,
                "set_time": True, "level3_use_time": 540, "level4_use_time": 540, "expedited": False
            })
    
        elif task_type == "infrast":
            infrast_file = resolve_infrast_file(account.get("infrast", {}).get("plan_file", ""), account_id=account.get("id"))
            plan_idx = calculate_plan_index(infrast_file)
            asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
            asst.append_task("Infrast", {
                "facility": ["Mfg", "Trade", "Control", "Power", "Reception", "Office", "Dorm", "Processing"],
                "mode": 10000,
                "filename": infrast_file, "plan_index": plan_idx, "drones": "Money", "threshold": 50,
                "dorm_not_stationed_enabled": False
            })
    
        elif task_type == "fight":
            stg = extra_args.get("stage", account.get("fight", {}).get("manual_stage", "1-7"))
            EXPECTED_FIGHT_STAGES = [str(stg)]
            asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
            fight_task_id = asst.append_task("Fight", {"stage": stg, "series": 0, "medicine": 0, "stone": 0, "expiring_medicine": 999, "report_to_penguin": False})
            FIGHT_TASK_STAGES[fight_task_id] = [str(stg)]
    
        elif task_type in ("award", "mall", "mall_award"):
            asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
            mall_cfg = account.get("mall", {})
            asst.append_task("Mall", {
                "shopping": True,
                "buy_first": mall_cfg.get("buy_first", ["赤金", "招聘许可", "龙门币"]),
                "blacklist": mall_cfg.get("blacklist", ["碳", "家具", "加急许可"]),
                "reserve_max_credit": mall_cfg.get("reserve_max_credit", True)
            })
            award_cfg = account.get("award", {})
            asst.append_task("Award", {
                "award": True, "mail": award_cfg.get("mail", True),
                "free_gacha": award_cfg.get("free_gacha", True),
                "orundum": award_cfg.get("orundum", True),
                "mining": award_cfg.get("mining", True),
                "special_access": award_cfg.get("special_access", True)
            })
    
        elif task_type == "depot":
            asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
            asst.append_task("Depot")

        elif task_type == "copilot":
            # 自动战斗参数全部来自运行时入参，不落库 (1:1 对齐 MAA 行为)
            use_list = bool(extra_args.get("use_copilot_list", False))
            formation_on = bool(extra_args.get("formation", True))
            formation_idx = int(extra_args.get("formation_index", 0) or 0)
            support_usage = int(extra_args.get("support_unit_usage", 0))
            add_tr = bool(extra_args.get("add_trust", False))
            ignore_req = bool(extra_args.get("ignore_requirements", False))
            user_add = extra_args.get("user_additional") or []
            loop_times = int(extra_args.get("loop_times", 1) or 1)
            use_pot = bool(extra_args.get("use_sanity_potion", False))

            cur_target = get_live_adb_target()
            res_live = subprocess.run([ADB_BIN, "-s", cur_target, "shell", "pidof", pkg],
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=3)
            if not res_live.stdout.strip():
                print("[*] Copilot: 未检测到游戏前台进程，装配 StartUp 唤醒进入游戏大厅...")
                asst.append_task("StartUp", {"client_type": account.get("platform", "Official"), "start_game_enabled": True})
            else:
                print("[+] Copilot: 检测到游戏已在前台运行，直接交接执行 Copilot 自动作战，跳过 StartUp 重新登录！")

            copilot_params = {
                "formation": formation_on,
                "support_unit_usage": support_usage,
                "add_trust": add_tr,
                "ignore_requirements": ignore_req,
                "loop_times": loop_times,
                "use_sanity_potion": use_pot
            }
            if formation_on and formation_idx > 0:
                copilot_params["formation_index"] = formation_idx
            if formation_on and isinstance(user_add, list) and user_add:
                copilot_params["user_additional"] = [
                    {"name": op.get("Name") or op.get("name"), "skill": int(op.get("Skill") or op.get("skill", 1))}
                    for op in user_add if (op.get("Name") or op.get("name"))
                ]

            # 统一解析作业列表：无论单作业还是多作业，都归一化为作业序列进行高度可靠的串联执行！
            raw_jobs = []
            if use_list:
                raw_list = extra_args.get("copilot_list") or []
                for item in raw_list:
                    fn = item.get("filename") or ""
                    resolved = resolve_copilot_file(fn, account.get("owner_username"))
                    if resolved and os.path.exists(resolved):
                        raw_jobs.append({
                            "filename": resolved,
                            "is_raid": bool(item.get("is_raid", False))
                        })
                    else:
                        print(f"[!] 多作业模式跳过缺失文件: {fn}")
            else:
                cop_file = extra_args.get("copilot_file") or extra_args.get("stage") or ""
                resolved = resolve_copilot_file(cop_file, account.get("owner_username"))
                if resolved and os.path.exists(resolved):
                    raw_jobs.append({
                        "filename": resolved,
                        "is_raid": bool(extra_args.get("is_raid", False))
                    })

            if not raw_jobs:
                print("[!] 错误: 未找到可执行的有效作业文件，任务中止。")
                return False

            print(f"[+] Copilot 自动战斗队列已组装完毕 (共 {len(raw_jobs)} 项作战任务)")

            # 启动多作业/单作业执行看门狗逻辑：
            # 如果只有 1 个作业，直接按原生方式交给当前 asst；
            # 如果有多个作业（如同一关卡的普通 + 突袭），我们按序列依次执行每个关卡并完成自动进关、难度切换和全流程！
            first_job = raw_jobs[0]
            copilot_params["filename"] = first_job["filename"]
            if first_job["is_raid"]:
                copilot_params["is_raid"] = True
                print(f"[+] [第 1/{len(raw_jobs)} 关] 已启用【突袭模式】: {first_job['filename']}")
            else:
                print(f"[+] [第 1/{len(raw_jobs)} 关] 已启用【普通模式】: {first_job['filename']}")

            def _prepare_and_nav_job(job_info):
                try:
                    with open(job_info["filename"], "r", encoding="utf-8") as _jf:
                        _cdata = json.load(_jf)
                    _sname = str(_cdata.get("stage_name", "")).strip()
                    if _sname:
                        _nav_code = _sname
                        _ov_path = MAA_DIR / "resource" / "Arknights-Tile-Pos" / "overview.json"
                        if _ov_path.exists():
                            try:
                                with open(_ov_path, "r", encoding="utf-8") as _ovf:
                                    _ov_data = json.load(_ovf)
                                for _k, _v in _ov_data.items():
                                    if _v.get("stageId") == _sname and _v.get("code"):
                                        _nav_code = _v.get("code")
                                        break
                            except Exception:
                                pass
                        print(f"[+] 识别到关卡代号: {_sname} (地图显示: {_nav_code})，正在智能定位与校准难度...")
                        _auto_enter_stage_on_map(_nav_code, job_info["is_raid"])
                except Exception as _e:
                    print(f"[!] 关卡前置导航异常: {_e}")

            _prepare_and_nav_job(first_job)
            asst.append_task("Copilot", copilot_params)
    
        else:
            print(f"[!] 未知任务类型: {task_type}")
            return False
    
        if task_type in ("daily", "depot"):
            # 点击屏幕中心激活并获取顶层游戏窗口焦点
            target = get_live_adb_target()
            subprocess.run([ADB_BIN, "-s", target, "shell", "input", "tap", "640", "360"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1)
    
        ensure_screen_awake()
        # 交接给 MAA 前做一次轻量存活/黑屏兜底，防止首启探针结束与 StartUp 之间 1 秒内闪退
        if count_arknights_mains(pkg) == 0 or is_screen_black():
            print(f"[!] 交接 MAA 前检测到 [{pkg}] 未存活或黑屏，立即执行清理并重拉客户端...", flush=True)
            force_kill_arknights(pkg, deep=True)
            reset_android_audio_services()
            time.sleep(2)
            ensure_screen_awake()
        subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "start", "-n", f"{pkg}/com.u8.sdk.U8UnityContext"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
        print("[*] 开始启动 MAA 任务链...")
        asst.start()

        # 后台进程守护线程：重复主进程治理 + 客户端崩溃/ANR/持续纯黑屏自愈 + 屏幕常亮巡检看门狗
        _reap_stop = threading.Event()
        def _reaper_loop():
            _dead_ticks = 0
            _black_ticks = 0
            _recoveries = 0
            _max_recoveries = 3
            _last_rx_reap = get_device_rx_bytes()

            def _recover_client(reason: str):
                nonlocal _recoveries, _dead_ticks, _black_ticks
                if _recoveries >= _max_recoveries:
                    print(f"[!] 看门狗: {reason}，且已达到最大自动自愈次数 ({_max_recoveries})，触发防卡死熔断！", flush=True)
                    FAILED_TASKCHAINS.add("AppCrashed")
                    if CURRENT_ASST_INSTANCE:
                        try:
                            CURRENT_ASST_INSTANCE.stop()
                        except Exception:
                            pass
                    return
                _recoveries += 1
                print(f"[!] 看门狗检测到异常 ({reason})，执行深度清理+音频自愈并重新拉起 [{pkg}] (第 {_recoveries}/{_max_recoveries} 次)...", flush=True)
                force_kill_arknights(pkg, deep=True)
                reset_android_audio_services()
                subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "settings", "put", "global", "hide_error_dialogs", "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                ensure_screen_awake()
                subprocess.run([ADB_BIN, "-s", ADB_TARGET, "shell", "am", "start", "-n", f"{pkg}/com.u8.sdk.U8UnityContext"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _dead_ticks = 0
                _black_ticks = 0

            while not _reap_stop.wait(15):
                try:
                    # 1. 确保屏幕始终处于唤醒常亮状态 (防止外部 web 断开等干扰导致暗屏)
                    target = get_live_adb_target()
                    p_state = subprocess.run([ADB_BIN, "-s", target, "shell", "dumpsys", "power"],
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5).stdout
                    if "Display Power: state=OFF" in p_state or "mWakefulness=Asleep" in p_state:
                        print("[!] 看门狗检测到任务运行期间屏幕处于熄屏休眠状态，紧急重新唤醒点亮！", flush=True)
                        ensure_screen_awake()
                except Exception:
                    pass

                # 2. 重复主进程治理 + 主进程存活/ANR/持续纯黑屏监控
                try:
                    curr_rx_reap = get_device_rx_bytes()
                    rx_diff = max(0, curr_rx_reap - _last_rx_reap)
                    _last_rx_reap = curr_rx_reap

                    mains = count_arknights_mains(pkg)
                    _is_focused, has_anr = get_focus_state(pkg)

                    if mains > 1:
                        print(f"[!] 检测到重复方舟主进程 {mains} 个 (疑似重复启动)，执行主进程治理以防 OOM。", flush=True)
                        reap_orphan_arknights(pkg)
                        _dead_ticks = 0
                    elif mains == 0:
                        _dead_ticks += 1
                        if _dead_ticks >= 1:
                            _recover_client(f"客户端主进程 [{pkg}] 脱落/闪退")
                    elif has_anr:
                        _recover_client(f"客户端 [{pkg}] 触发 ANR 无响应弹窗")
                    else:
                        _dead_ticks = 0
                        # 无显著热更下载流量时检测是否陷入持续纯黑屏 (连续 3 次 = 45 秒，绝不误杀正常转场黑屏)
                        if rx_diff <= 100 * 1024 and is_screen_black():
                            _black_ticks += 1
                            if _black_ticks >= 3:
                                _recover_client(f"客户端 [{pkg}] 连续 {_black_ticks * 15} 秒纯黑屏无响应")
                        else:
                            _black_ticks = 0
                except Exception:
                    pass
        _reaper = threading.Thread(target=_reaper_loop, daemon=True)
        _reaper.start()

        while asst.running():
            if _KICKED_OUT:
                print("[!] 检测到被顶号或超时信号，正在中止 MAA 任务链...")
                try:
                    asst.stop()
                except Exception:
                    pass
                break
            time.sleep(2)

        # 多作业串行执行：若用户勾选了多个作业(如普通+突袭)，在第一个通关退回地图后，自动装配并执行后续关卡！
        if task_type == "copilot" and not _KICKED_OUT and len(raw_jobs) > 1:
            for job_idx in range(1, len(raw_jobs)):
                if _KICKED_OUT:
                    break
                next_job = raw_jobs[job_idx]
                print(f"\n{'='*55}\n[*] 正在启动多任务队列 [第 {job_idx+1}/{len(raw_jobs)} 项]: {next_job['filename']} (突袭={next_job['is_raid']})\n{'='*55}")
                time.sleep(4)  # 等待结算画面退出回到地图/详情面板
                _prepare_and_nav_job(next_job)

                # 构建新的 asst 实例无缝执行下一个作业
                next_params = dict(copilot_params)
                next_params["filename"] = next_job["filename"]
                if next_job["is_raid"]:
                    next_params["is_raid"] = True
                else:
                    next_params.pop("is_raid", None)

                asst_next = Asst(callback=log_callback)
                CURRENT_ASST_INSTANCE = asst_next
                asst_next.set_instance_option(InstanceOptionType.touch_type, "adb")
                asst_next.connect(ADB_BIN, ADB_TARGET)
                asst_next.append_task("Copilot", next_params)
                asst_next.start()

                while asst_next.running():
                    if _KICKED_OUT:
                        try: asst_next.stop()
                        except Exception: pass
                        break
                    time.sleep(2)
                print(f"[✔] [第 {job_idx+1}/{len(raw_jobs)} 项] 作战任务执行完毕！")

        _reap_stop.set()
    
        if _KICKED_OUT:
            print("[✗] 本次班次判定为【被顶号 / 超时】，任务放弃（未完成，不作完成简报）。")
            # 按退出策略收尾：默认关闭客户端与模拟器，避免占用下一班次资源
            on_complete_action = account.get("on_complete", "close_game")
            if on_complete_action == "stop_emu":
                execute_exit_action(on_complete_action)
            return False
    
        settlement_ok = verify_fight_task_settlements(FIGHT_TASK_STAGES, VERIFIED_FIGHT_TASKS)
        if not settlement_ok:
            FAILED_TASKCHAINS.add("FightEvidence")
        is_failed = bool(FAILED_TASKCHAINS) or not settlement_ok
        if is_failed:
            print(f"[✗] MAA 任务链结束，但验收失败: {', '.join(FAILED_TASKCHAINS)}", flush=True)
        else:
            print("[✔] MAA 任务链执行完毕！")
    
        # 可选同步外部审计日志软/硬链接
        audit_log_dst = os.getenv("AUDIT_LOG_DST")
        if audit_log_dst:
            try:
                src = MAA_DIR / "debug" / "asst.log"
                dst = pathlib.Path(audit_log_dst)
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.exists():
                        os.link(src, dst)
            except Exception:
                pass
    
        # 全套日常完成时分发简报
        if task_type == "daily":
            try:
                inv = account.get("inventory", {})
                is_failed = bool(FAILED_TASKCHAINS)
                status_word = "部分失败" if is_failed else "执行完成"
                sub = f"【明日方舟托管简报】{account.get('name')} 日常流水线{status_word}"
                failed_detail = f"\n- **失败任务**: {', '.join(FAILED_TASKCHAINS)}" if is_failed else ""
                md = f"### 明日方舟每日托管{status_word}\n- **账号**: {account.get('name')} ({account.get('platform', 'Official')})\n- **完成时间**: {time.strftime('%Y-%m-%d %H:%M:%S')}{failed_detail}\n- **合成玉**: {inv.get('合成玉', '--')}\n- **至纯源石**: {inv.get('至纯源石', '--')}\n- **龙门币**: {inv.get('龙门币', '--')}\n- **固源岩**: {inv.get('固源岩', '--')}\n- **退出策略**: {account.get('on_complete', 'stop_emu')}"
                notifier.dispatch_account_notify(account, sub, md, event_type="on_daily_summary")
            except Exception as e:
                print(f"[!] 托管简报分发异常: {e}")
            on_complete_action = account.get("on_complete", "close_game")
            execute_exit_action(on_complete_action)
        else:
            print(f"[+] 单阶段任务 [{task_type}] 执行完毕！保持模拟器待命，便于在网页大屏即时检查。")
    
        _TASK_SUCCEEDED = not is_failed
        return not is_failed
    finally:
        if not _TASK_SUCCEEDED:
            _emit_ui_failure_notice(CURRENT_ACCOUNT_DATA or account, _run_log_start, task_type)
        mark_running_task(CURRENT_ACCOUNT_DATA, False)
        release_runner_lock()
    return False

if __name__ == "__main__":
    t_type = sys.argv[1] if len(sys.argv) > 1 else "daily"
    extra = {}
    if len(sys.argv) > 2:
        extra["account_id"] = sys.argv[2]
    if len(sys.argv) > 3:
        arg3 = sys.argv[3]
        if arg3.startswith("{") and arg3.endswith("}"):
            try:
                extra.update(json.loads(arg3))
            except Exception:
                extra["stage"] = arg3
        else:
            extra["stage"] = arg3
            extra["copilot_file"] = arg3

    success = run_task(t_type, extra)
    sys.exit(0 if success else 1)
