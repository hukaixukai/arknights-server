"""日常托管作战计划与实际结算关卡校验。"""


def build_daily_fight_specs(fight_cfg):
    """手动模式只执行指定关卡；日常模式只执行兜底关卡。"""
    fight_cfg = fight_cfg or {}
    if fight_cfg.get("mode", "daily_depot_maintain") == "manual_stage":
        stage = str(fight_cfg.get("manual_stage") or "").strip()
    else:
        stage = ""
    if not stage:
        stage = str(fight_cfg.get("fallback_stage") or "1-7").strip() or "1-7"
    return [{
        "stage": stage,
        "series": fight_cfg.get("series", 0),
        "medicine": 0,
        "stone": 0,
        "expiring_medicine": 999 if fight_cfg.get("use_expiring_medicine", True) else 0,
        "report_to_penguin": False,
    }]


def resolve_stage_plan(stage_plan, is_open):
    valid = [str(stage).strip() for stage in stage_plan if is_open(stage)[0]]
    if not valid:
        raise ValueError(f"所有计划关卡均不可用: {', '.join(stage_plan)}")
    return valid


def extract_stage_code(details):
    stage = details.get("stage") if isinstance(details, dict) else None
    if isinstance(stage, dict):
        return stage.get("stageCode")
    return None


def verify_fight_task_settlements(expected_by_task, verified_tasks):
    expected = {str(task_id) for task_id in (expected_by_task or {})}
    verified = {str(task_id) for task_id in (verified_tasks or set())}
    return expected.issubset(verified)


def verify_fight_stage(expected_stages, actual_stage):
    expected = {str(stage).strip().upper() for stage in (expected_stages or []) if str(stage).strip()}
    return str(actual_stage or "").strip().upper() in expected
