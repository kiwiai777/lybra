"""AIPOS-F351: 低风险非代码卡交回合格后由产品自动结案(唯一判定与记录)。

声明 verbs.schema lybra_mark_concluded.auto。推导核派生(step)与写入(board_adapter.mark_concluded_task(auto=True))问同一个 assess;
任何一条不成立或判断不了 = 不自动结案, 照旧由顾问复核。
"""
from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

_WHERE = "verbs.schema.json lybra_mark_concluded.auto"


def declaration() -> dict[str, Any]:
    from tools.aipos_cli.i18n import check_block
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = ((load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get("lybra_mark_concluded") or {}).get("auto")
    keys = ("action_type", "flag", "event_type", "owner_fields", "allowed_risk_levels", "unfinished_words")
    if not isinstance(decl, dict) or any(not decl.get(k) for k in keys):
        raise SchemaLoadError(f"{_WHERE}({' / '.join(keys)} / texts)未声明齐")
    check_block(decl.get("texts"), where=f"{_WHERE}.texts")
    return decl


def text(key: str, /, **values: Any) -> str:
    from tools.aipos_cli.i18n import block_localize

    return block_localize(declaration()["texts"], key, values, where=f"{_WHERE}.texts")


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------

def _card_reason(gov: Path, task_id: str, fm: dict[str, Any]) -> str | None:
    """卡面与项目声明这一侧不能自动结案的原因(不读交回; None = 可以)。"""
    from tools.aipos_cli.autonomy_policy import card_zones, project_authorization_declaration
    from tools.aipos_cli.card_requirements import requirement_ids
    from tools.aipos_cli.gate_policy import gate_is_lean
    from tools.aipos_cli.next_resolver import fast_lane_review
    from tools.aipos_cli.risk_tier import RiskTierError, classify_task_risk, risk_tier_order
    from tools.aipos_cli.validation_root import project_validation_roots

    decl = declaration()
    if not fast_lane_review(gov, task_id, fm):
        return text("not_fast_lane")
    if not gate_is_lean(gov):
        return text("strict")
    if zones := card_zones(fm):
        return text("zones", zones=", ".join(zones))
    if fm.get(str(project_authorization_declaration()["card_zones_field"])) != []:
        return text("zones_unstated")
    owner = [k for k in decl["owner_fields"] if str(fm.get(k) if fm.get(k) is not None else "").strip().lower() not in ("", "false", "no", "none")]
    if owner:
        return text("owner", fields=", ".join(owner))
    level = str(fm.get("risk_level") or "").strip()
    if level and level not in decl["allowed_risk_levels"]:
        return text("risk", reasons=f"risk_level={level}")
    try:
        risk = classify_task_risk(gov, {**fm, "task_id": task_id})
    except RiskTierError as exc:
        return text("risk", reasons=str(exc))
    if risk["effective_tier"] == risk_tier_order()[2] or risk["effective_tier"] != risk["floor_tier"]:
        return text("risk", reasons=", ".join(risk["reasons"]))
    if any(str(entry.get("task_id") or "") == task_id for entry in project_validation_roots(gov)):
        return text("environment")
    if not requirement_ids(fm):
        return text("no_requirements")
    return None


def _return_reason(gov: Path, task_id: str, fm: dict[str, Any], out: dict[str, Any]) -> str | None:
    """交回这一侧不能自动结案的原因; 通过时把依据写进 out。"""
    from tools.aipos_cli import report_reading
    from tools.aipos_cli.artifact_ingest import validate_task_artifact
    from tools.aipos_cli.card_requirements import answers, requirement_ids, unanswered
    from tools.aipos_cli.next_resolver import (
        _read_task_records, advisor_reviews, governance_outputs_recheck, return_outcome_declaration, return_record_outcome, round_floor,
    )

    latest = _read_task_records(gov, task_id).get("latest_return") or {}
    if not latest.get("return_id"):
        return text("no_return")
    if round_floor(gov, task_id) is not None or advisor_reviews(gov, task_id) or fm.get("rework_rounds"):
        return text("reworked")
    done = str(return_outcome_declaration()["default"])
    if return_record_outcome(latest) != done:
        return text("outcome")
    outputs = governance_outputs_recheck(gov, task_id, fm)
    if not outputs["ok"]:
        return text("outputs", code=outputs["code"])
    check = validate_task_artifact(task_id, gov)
    if not check["ok"] or check.get("return_outcome") != done:
        return text("check", code=check["category"])
    reading = report_reading.declaration()
    said = [check["frontmatter"].get(k) for k in reading["status_fields"]]
    if any(v is not None and report_reading.outcome_meaning(v) != done for v in said):
        return text("outcome")  # 报告头另写的状态词不是「完成」的意思
    code = str(reading["notice_code"])
    if any(code not in str(line) for line in check.get("gate_warnings") or []):
        return text("notices")
    ids = requirement_ids(fm)
    report = Path(str(check["path"])).read_text(encoding="utf-8")
    if missing := unanswered(report, ids):
        return text("unanswered", ids=", ".join(missing))
    results = answers(report, ids)
    words = [w.casefold() for w in declaration()["unfinished_words"]]
    if open_ids := [i for i in ids if any(w in results[i].casefold() for w in words)]:
        return text("unfinished", ids=", ".join(open_ids))
    out.update(return_id=str(latest["return_id"]), executor=str(latest.get("canonical_agent_instance") or ""),
               report_path=str(check["path"]), outputs_digest=outputs["bound"]["outputs_digest"], outputs=list(outputs["bound"].get("outputs") or []),
               results=[f"{i}: {results[i][:300]}" for i in ids], requirement_ids=ids)
    return None


def assess(governance_root: Path | str, task_id: str, card_frontmatter: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """{ok, reason, return_id, executor, report_path, outputs_digest, outputs, results, requirement_ids}; ok=False 时 reason = 不自动结案的原因。
    卡面 / 记录 / 声明读不出 = 原异常上抛(fail-closed)。"""
    from tools.aipos_cli.claim_identity import effective_claim_identity
    from tools.aipos_cli.queue_mutation import project_advisor

    gov = Path(governance_root).resolve()
    out: dict[str, Any] = {"ok": False, "reason": None}
    reason = _card_reason(gov, task_id, card_frontmatter) or _return_reason(gov, task_id, card_frontmatter, out)
    if reason is None:
        claimer = str(effective_claim_identity(gov, task_id, card_frontmatter, allow_card_fallback=True)["instance"] or "")
        out["executor"] = out["executor"] or claimer
        if not claimer or actor in (claimer, out["executor"]) or not project_advisor(gov, actor)["ok"]:
            reason = text("actor")
    return {**out, "ok": reason is None, "reason": reason}


def step(governance_root: Path, task_id: str, card_frontmatter: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """推导核快车道复核步问的: 能自动结案 = {command, suggested_action}; 不能 = {waits: 原因一句}。"""
    from tools.aipos_cli.i18n import voice
    from tools.aipos_cli.workspace_config import lybra_command_prefix

    verdict = assess(governance_root, task_id, card_frontmatter, actor=actor)
    if not verdict["ok"]:
        return {"waits": voice(text("waits", reason=verdict["reason"]), where="auto_conclusion")}
    command = (f"{lybra_command_prefix(governance_root)} mark-concluded --task-id {task_id} --actor {shlex.quote(actor)} "
               f"--report-path {shlex.quote(_relative(governance_root, verdict['report_path']))} --outcome pass {declaration()['flag']}")
    return {"command": command, "suggested_action": voice(text("step"), where="auto_conclusion")}


def _relative(governance_root: Path | str, path: str) -> str:
    target, root = Path(path).resolve(), Path(governance_root).resolve()
    return target.relative_to(root).as_posix() if target.is_relative_to(root) else str(target)


# ---------------------------------------------------------------------------
# 记录
# ---------------------------------------------------------------------------

def reopen_command(governance_root: Path | str, task_id: str) -> str:
    from tools.aipos_cli.workspace_config import lybra_command_prefix

    return f"{lybra_command_prefix(governance_root)} queue reopen --task-id {task_id} --actor <advisor> --reason \"...\""


def note(governance_root: Path | str, task_id: str, verdict: dict[str, Any]) -> str:
    return str(text("note", ids=", ".join(verdict["requirement_ids"]), reopen=reopen_command(governance_root, task_id)))


def write_record(governance_root: Path | str, task_id: str, *, actor: str, verdict: dict[str, Any]) -> str:
    """结案前先落的事件记录(record_writer 唯一写口); 返回治理根相对路径。写不进 = 异常上抛, 卡不结案。"""
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.record_writer import build_runtime_id, render_markdown, write_records_atomic
    from tools.schema_constants import RecordType

    at, kind = iso_z(), str(declaration()["event_type"])
    rid = build_runtime_id(kind, task_id, at, actor)
    meta = {"record_type": RecordType.TASK_PROGRESS_EVENT, "event_type": kind, "conclusion_id": rid, "task_id": task_id, "actor": actor,
            "timestamp": at, "executor": verdict["executor"], "reviewed_return_record_ref": verdict["return_id"],
            "report_path": _relative(governance_root, verdict["report_path"]), "outputs_digest": verdict["outputs_digest"],
            "outputs": verdict["outputs"], "results": verdict["results"]}
    body = f"# {text('record_title')}: {task_id}\n\n{note(governance_root, task_id, verdict)}\n"
    written = write_records_atomic(Path(governance_root), [("event", rid, render_markdown(meta, body, list(meta)), task_id)])
    return str(next(iter(written.get("paths") or []), ""))


def concluded_automatically(governance_root: Path | str, task_id: str) -> bool:
    """本卡这一轮是不是产品自动结案的(记录在 = 是; 顾问可直接重开)。"""
    from tools.aipos_cli.next_resolver import in_round, round_floor
    from tools.aipos_cli.record_writer import record_dir, record_files_with_prefix

    gov = Path(governance_root)
    floor = round_floor(gov, task_id)
    files = record_files_with_prefix(record_dir(gov, "events", task_id), str(declaration()["event_type"]))
    return any(in_round(path, floor) for path in files)


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
