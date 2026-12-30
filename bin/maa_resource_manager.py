#!/usr/bin/env python3
"""MAA 官方任务接口同步、资源完整性检查与任务覆盖合并。"""
import argparse
import json
import os
import pathlib
import re
import tempfile
import urllib.error
import urllib.request

_PLATFORM_DIRS = {
    "Official": "txwy",
    "Bilibili": "txwy",
    "YoStarEN": "YoStarEN",
    "YoStarJP": "YoStarJP",
    "YoStarKR": "YoStarKR",
}
_MAINLINE_RE = re.compile(r"^\d{1,2}-\d{1,2}(?:-NORMAL|-HARD)?$", re.I)
_ANNIHILATION = {
    "Annihilation", "Chernobog@Annihilation", "LungmenOutskirts@Annihilation",
    "LungmenDowntown@Annihilation",
}
OFFICIAL_TASK_API_URLS = (
    "https://api.maa.plus/MaaAssistantArknights/api/resource/tasks.json",
    "https://api2.maa.plus/MaaAssistantArknights/api/resource/tasks.json",
)


def _atomic_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".maa-task-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def sync_official_tasks(maa_dir, timeout=30):
    """按 MAA 桌面端同一接口同步活动任务，写入 cache/resource。"""
    maa_dir = pathlib.Path(maa_dir)
    last_error = None
    last_invalid = None
    for url in OFFICIAL_TASK_API_URLS:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "MaaAssistantArknights"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
            continue

        try:
            data = json.loads(payload.decode("utf-8"))
            if not isinstance(data, dict) or not data:
                raise ValueError(f"官方任务接口返回了空或无效的 JSON 对象: {url}")
        except ValueError as exc:
            last_invalid = exc
            continue
        normalized = (json.dumps(data, ensure_ascii=False, indent=4) + "\n").encode("utf-8")
        _atomic_write(maa_dir / "cache" / "resource" / "tasks.json", normalized)
        _atomic_write(maa_dir / "cache" / "resource" / "tasks" / "tasks.json", normalized)
        return len(data)
    if last_invalid:
        raise last_invalid
    raise last_error or urllib.error.URLError("官方任务接口不可用")


def load_official_tasks(maa_dir):
    """读取最近一次成功同步的官方活动任务；损坏或缺失时返回 None。"""
    maa_dir = pathlib.Path(maa_dir)
    for path in (
        maa_dir / "cache" / "resource" / "tasks" / "tasks.json",
        maa_dir / "cache" / "resource" / "tasks.json",
    ):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data:
            return data
    return None


def merge_task_overrides(official_tasks, local_tasks):
    """合并官方任务与本地通用覆盖；本地同名任务优先，且不修改输入。"""
    if not isinstance(official_tasks, dict) or not isinstance(local_tasks, dict):
        raise TypeError("任务数据必须是 JSON 对象")
    merged = dict(official_tasks)
    merged.update(local_tasks)
    return merged


def write_incremental_tasks(maa_dir, local_tasks):
    """把官方活动任务与本地通用覆盖合并为单一增量资源目录。"""
    maa_dir = pathlib.Path(maa_dir)
    merged = merge_task_overrides(load_official_tasks(maa_dir) or {}, local_tasks)
    payload = (json.dumps(merged, ensure_ascii=False, indent=4) + "\n").encode("utf-8")
    target = maa_dir / "resource_override" / "resource" / "tasks" / "tasks.json"
    _atomic_write(target, payload)
    return target


def _navigation_candidates(maa_dir: pathlib.Path, stage: str, platform: str):
    prefix = stage.split("-", 1)[0]
    filename = f"{prefix}.json"
    resource = maa_dir / "resource"
    platform_dir = _PLATFORM_DIRS.get(platform, "txwy")
    return [
        maa_dir / "resource_override" / "resource" / "tasks" / "Stages" / filename,
        maa_dir / "resource_override" / "resource" / "tasks" / "tasks.json",
        maa_dir / "resource_override" / "resource" / "tasks.json",
        maa_dir / "cache" / "resource" / "tasks" / "tasks.json",
        maa_dir / "cache" / "resource" / "tasks.json",
        resource / "global" / platform_dir / "resource" / "tasks" / "Stages" / filename,
        resource / "tasks" / "Stages" / filename,
        resource / "tasks" / "tasks.json",
        resource / "tasks.json",
    ]


def find_stage_navigation(maa_dir, stage, platform="Official"):
    """返回包含指定关卡导航任务的文件；元数据存在不代表导航可用。"""
    maa_dir = pathlib.Path(maa_dir)
    stage = str(stage or "").strip()
    if not stage:
        return None
    is_generic = _MAINLINE_RE.match(stage) or stage in _ANNIHILATION
    if is_generic:
        candidates = [maa_dir / "resource" / "tasks" / "Stages" / "base.json"]
    else:
        candidates = _navigation_candidates(maa_dir, stage, platform)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            if is_generic:
                return candidate
            entry = data.get(stage)
            if isinstance(entry, dict) and (entry.get("next") or entry.get("sub")):
                return candidate
    return None


def missing_stage_navigations(maa_dir, stages, platform="Official"):
    return [stage for stage in stages if find_stage_navigation(maa_dir, stage, platform) is None]


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync-official-tasks")
    sync.add_argument("--maa-dir", required=True)
    sync.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    if args.command == "sync-official-tasks":
        count = sync_official_tasks(args.maa_dir, timeout=args.timeout)
        print(f"[OK] 已同步 {count} 个官方任务 (cache/resource/tasks/tasks.json)")


if __name__ == "__main__":
    main()
