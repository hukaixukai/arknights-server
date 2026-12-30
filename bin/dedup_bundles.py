#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
明日方舟双服 (官服 / B服) 只读素材 (.ab) 安全去重共享工具

安全原则:
1. 仅在官服与 B 服客户端均未运行时执行，避免运行中触碰文件。
2. 仅处理 files/Bundles/ 下扩展名为 .ab 的静态素材包；绝对不触碰 .idx / .json / Cookies / il2cpp / 登录态。
3. 仅当双方同一相对路径的 .ab 文件都已存在、字节大小相等且 SHA256 完全一致时，才建立硬链接去重。
4. 禁止跨 Android UID 硬链接：官服 u0_a116 与 B 服 u0_a117 的 inode 属主不同，跨 UID 硬链接会导致 B 服更新资源时 EACCES。
5. 发现历史跨 UID 硬链接时，复制为 B 服 UID 的独立文件并原子替换。
"""

import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(os.getenv("ARK_BASE_DIR", "/app"))
DATA_ROOT = BASE_DIR / "data" / "media" / "0" / "Android" / "data"
OFFICIAL_BUNDLES = DATA_ROOT / "com.hypergryph.arknights" / "files" / "Bundles"
BILI_BUNDLES = DATA_ROOT / "com.hypergryph.arknights.bilibili" / "files" / "Bundles"

ADB_BIN = os.getenv("ADB_BIN", "/usr/bin/adb")
ADB_TARGET = os.getenv("ADB_TARGET", "127.0.0.1:5555")
SHARED_GID = 1078  # Android ext_data_rw
SHARED_MODE = 0o664


def is_any_game_running() -> list[str]:
    """通过 ADB 检查官服 / B服进程是否正在运行。若无法检测则保守返回非空列表阻止操作。"""
    running = []
    for pkg in ("com.hypergryph.arknights", "com.hypergryph.arknights.bilibili"):
        try:
            res = subprocess.run(
                [ADB_BIN, "-s", ADB_TARGET, "shell", "pidof", pkg],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res.returncode == 0 and res.stdout.strip():
                running.append(pkg)
        except Exception:
            # 模拟器休眠（容器未起）时两个游戏肯定未运行；若只是 adb 不可达，先查 redroid 是否在跑
            try:
                ps = subprocess.run(
                    ["docker", "ps", "--filter", "name=redroid_arknights", "--filter", "status=running", "--format", "{{.Names}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if "redroid_arknights" in (ps.stdout or ""):
                    return [f"{pkg}(adb-unreachable)"]
            except Exception:
                return [f"{pkg}(check-failed)"]
    return running


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def can_share_inode(official_stat, bili_stat) -> bool:
    """只有同 UID 的素材才允许硬链接，避免另一客户端无法覆盖更新。"""
    return official_stat.st_uid == bili_stat.st_uid


def needs_cross_uid_break(official_stat, bili_stat, bili_uid: int) -> bool:
    return official_stat.st_ino == bili_stat.st_ino and official_stat.st_uid != bili_uid


def break_cross_uid_link(source: Path, target: Path, bili_uid: int) -> None:
    """把历史跨 UID 硬链接复制成 B 服 UID 的独立文件。"""
    if os.geteuid() != 0:
        raise PermissionError("修复跨 UID 硬链接需要 root")
    tmp = target.with_name(f".{target.name}.uidfix.tmp")
    try:
        shutil.copyfile(source, tmp)
        os.chown(tmp, bili_uid, SHARED_GID)
        os.chmod(tmp, SHARED_MODE)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def ensure_shared_perms(path: Path, dry_run: bool = False) -> bool:
    """确保共享 inode 属组为 ext_data_rw (1078) 且权限至少包含 0664，防止跨 UID 读取 0600 失败。"""
    st = path.stat()
    cur_mode = stat.S_IMODE(st.st_mode)
    need_chown = st.st_gid != SHARED_GID
    need_chmod = (cur_mode & 0o644) != 0o644 or (cur_mode & 0o060) != 0o060
    if not need_chown and not need_chmod:
        return False
    if dry_run:
        return True
    if need_chown:
        os.chown(path, st.st_uid, SHARED_GID)
    if need_chmod:
        # 保留原有位并补齐 0664，去掉多余执行位（如 0777 保留兼容或规整为 0664）
        os.chmod(path, SHARED_MODE)
    return True


def dedup_bundles(dry_run: bool = False) -> dict:
    if not OFFICIAL_BUNDLES.is_dir() or not BILI_BUNDLES.is_dir():
        print(f"[i] 双服 Bundles 目录未全部就绪，跳过素材去重 (official={OFFICIAL_BUNDLES.is_dir()}, bili={BILI_BUNDLES.is_dir()})")
        return {"skipped": True, "reason": "dir_missing"}

    # 确认同属同一设备 (同一文件系统才可硬链接)
    if OFFICIAL_BUNDLES.stat().st_dev != BILI_BUNDLES.stat().st_dev:
        print("[!] 双服 Bundles 不在同一文件系统，无法硬链接去重，跳过。")
        return {"skipped": True, "reason": "cross_device"}

    running = is_any_game_running()
    if running:
        print(f"[!] 检测到游戏正在运行或无法安全确认停机状态 ({', '.join(running)})，跳过本次素材去重。")
        return {"skipped": True, "reason": "game_running"}

    stats = {
        "scanned": 0,
        "already_linked": 0,
        "newly_linked": 0,
        "saved_bytes": 0,
        "size_mismatch": 0,
        "hash_mismatch": 0,
        "perm_fixed": 0,
        "cross_uid_skipped": 0,
        "cross_uid_broken": 0,
        "errors": 0,
    }

    for root, _dirs, files in os.walk(BILI_BUNDLES):
        root_path = Path(root)
        rel_dir = root_path.relative_to(BILI_BUNDLES)
        off_dir = OFFICIAL_BUNDLES / rel_dir
        if not off_dir.is_dir():
            continue

        for fname in files:
            # 严格白名单：仅处理 .ab 静态素材包
            if not fname.endswith(".ab"):
                continue

            bili_file = root_path / fname
            off_file = off_dir / fname
            if not off_file.is_file() or bili_file.is_symlink() or off_file.is_symlink():
                continue

            stats["scanned"] += 1
            try:
                st_b = bili_file.stat()
                st_o = off_file.stat()

                # 已经共享同一 inode：历史跨 UID 链接必须打断，否则客户端更新会 EACCES。
                if st_b.st_ino == st_o.st_ino:
                    if needs_cross_uid_break(st_o, st_b, BILI_BUNDLES.stat().st_uid):
                        if dry_run:
                            stats["cross_uid_broken"] += 1
                        else:
                            break_cross_uid_link(off_file, bili_file, BILI_BUNDLES.stat().st_uid)
                            stats["cross_uid_broken"] += 1
                    else:
                        stats["already_linked"] += 1
                    continue

                # 官服与 B 服 UID 永远不同，禁止建立跨 UID 硬链接。
                if not can_share_inode(st_o, st_b):
                    stats["cross_uid_skipped"] += 1
                    continue

                if st_b.st_size != st_o.st_size or st_b.st_size == 0:
                    stats["size_mismatch"] += 1
                    continue

                # 字节大小一致时校验 SHA256，确保 100% 相同再硬链接
                if sha256_file(bili_file) != sha256_file(off_file):
                    stats["hash_mismatch"] += 1
                    continue

                if dry_run:
                    stats["newly_linked"] += 1
                    stats["saved_bytes"] += st_b.st_size
                    continue

                # 先放宽官服源 inode 权限至 0664 + ext_data_rw，再原子替换 B 服侧硬链接
                if ensure_shared_perms(off_file, dry_run=False):
                    stats["perm_fixed"] += 1

                tmp_link = root_path / f".{fname}.dedup.tmp"
                if tmp_link.exists():
                    tmp_link.unlink()
                os.link(off_file, tmp_link)
                os.replace(tmp_link, bili_file)

                stats["newly_linked"] += 1
                stats["saved_bytes"] += st_b.st_size
            except Exception as exc:
                stats["errors"] += 1
                print(f"[!] 去重跳过 {rel_dir / fname}: {exc}", file=sys.stderr)
                try:
                    tmp_link = root_path / f".{fname}.dedup.tmp"
                    if tmp_link.exists():
                        tmp_link.unlink()
                except Exception:
                    pass

    saved_mb = stats["saved_bytes"] / (1024 * 1024)
    mode_tag = "[DRY-RUN] " if dry_run else ""
    print(
        f"[✔] {mode_tag}双服 .ab 素材安全去重完成: "
        f"扫描={stats['scanned']} | 已共享={stats['already_linked']} | "
        f"新去重={stats['newly_linked']} (节省 {saved_mb:.1f} MB) | "
        f"权限修复={stats['perm_fixed']} | 跨UID跳过={stats['cross_uid_skipped']} | 跨UID修复={stats['cross_uid_broken']} | 差异跳过={stats['size_mismatch'] + stats['hash_mismatch']} | "
        f"错误={stats['errors']}"
    )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe Arknights Official/Bilibili .ab asset deduplicator")
    parser.add_argument("--dry-run", action="store_true", help="仅预演统计，不修改任何文件")
    args = parser.parse_args()
    dedup_bundles(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
