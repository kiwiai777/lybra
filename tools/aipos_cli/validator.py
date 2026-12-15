from __future__ import annotations

from collections import Counter
import re
import sys
from pathlib import Path
from typing import Any

from tools.aipos_cli.agent_profiles import (



    actor_match_details,
    actor_matches_task,
    actor_matches_task_actor,
    availability_warning_for_actor,
    resolve_instance_id,
    specific_instance_match_details,
)
from tools.aipos_cli.authority_scanner import build_authority_report
from tools.aipos_cli.records import check_task_record_refs, find_records_for_task
from tools.aipos_cli.task_complexity import validate_task_complexity
from tools.schema_constants import RecordType, Verdict
from tools.schema_loader import SchemaLoadError

VERDICT_PRIORITY = {
    Verdict.PASS: 0,
    Verdict.WARN: 1,
    Verdict.NEEDS_OWNER: 2,
    Verdict.BLOCK: 3,
}

REQUIRED_FIELDS = [
    "task_id",
    "title",
    "assigned_to",
    "context_bundle",
    "task_mode",
    "priority",
    "status",
    "created_by",
    "needs_owner",
    "output_target",
    "artifact_policy",
]

_EXTERNAL_TAG_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def _is_missing(value: Any) -> bool:
    return value in (None, "")


def _add(reason_list: list[str], message: str) -> None:
    if message not in reason_list:
        reason_list.append(message)


def _valid_runtime_id(value: Any, prefix: str, task_id: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if not value.startswith(f"{prefix}_"):
        return False
    task_text = str(task_id or "")
    return f"{prefix}_{task_text}_" in value


def _validate_external_intake_metadata(metadata: dict[str, Any], warnings: list[str]) -> None:
    for field in ("source_tag", "client_tag"):
        value = metadata.get(field)
        if _is_missing(value):
            continue
        if not isinstance(value, str) or not _EXTERNAL_TAG_PATTERN.fullmatch(value):
            _add(warnings, f"Invalid {field} format")

    external_ref = metadata.get("external_ref")
    if _is_missing(external_ref):
        return
    if not isinstance(external_ref, str):
        _add(warnings, "Invalid external_ref format")
        return
    if len(external_ref) > 256 or any(ord(char) < 32 for char in external_ref):
        _add(warnings, "Invalid external_ref format")


def _derive_verdict(
    blocking_reasons: list[str],
    warnings: list[str],
    needs_owner_reasons: list[str],
) -> str:
    if blocking_reasons:
        return Verdict.BLOCK
    if needs_owner_reasons:
        return Verdict.NEEDS_OWNER
    if warnings:
        return Verdict.WARN
    return Verdict.PASS


def _normalize_record_ref_check(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "field": check.get("reference"),
        "record_type": check.get("record_type"),
        "record_id": check.get("record_id"),
        "status": check.get("status"),
        "severity": check.get("level"),
        "message": check.get("message"),
        "matches": check.get("matches", []),
    }


def _task_records_summary(task: dict[str, Any]) -> dict[str, Any]:
    sessions = list(task.get("record_links", {}).get("sessions", []))
    claims = list(task.get("record_links", {}).get("claims", []))
    returns = list(task.get("record_links", {}).get("returns", []))
    audit_dispatches = list(task.get("record_links", {}).get("audit_dispatches", []))
    audit_verdicts = list(task.get("record_links", {}).get("audit_verdicts", []))
    checks = list(task.get("record_ref_checks", []))
    return {
        "session_records": len(sessions),
        "claim_logs": len(claims),
        "return_records": len(returns),
        "audit_dispatch_records": len(audit_dispatches),
        "audit_verdict_records": len(audit_verdicts),
        "has_record_issues": any(check.get("status") in {"missing", "conflict"} for check in checks),
    }


def build_records_summary(records: dict[str, Any], tasks: list[dict[str, Any]]) -> dict[str, Any]:
    duplicate_session_ids = sum(
        1 for items in records.get("session_index", {}).values() if len(items) > 1
    )
    duplicate_claim_ids = sum(1 for items in records.get("claim_index", {}).values() if len(items) > 1)
    task_ids_with_records = (
        set(records.get("task_sessions", {}).keys())
        | set(records.get("task_publishes", {}).keys())
        | set(records.get("task_claims", {}).keys())
        | set(records.get("task_returns", {}).keys())
        | set(records.get("task_audit_dispatches", {}).keys())
        | set(records.get("task_audit_verdicts", {}).keys())
    )
    task_ids_with_record_issues = {
        str(task.get("task_id"))
        for task in tasks
        if task.get("task_id") and task.get("records", {}).get("has_record_issues")
    }
    task_ids_with_record_issues.update(
        str(record.get("task_id"))
        for record in [*records.get("sessions", []), *records.get("claims", [])]
        if record.get("task_id")
        and (record.get("parse_errors") or record.get("warnings"))
    )
    return {
        "sessions_total": len(records.get("sessions", [])),
        "publishes_total": len(records.get("publishes", [])),
        "claims_total": len(records.get("claims", [])),
        "returns_total": len(records.get("returns", [])),
        "audit_dispatches_total": len(records.get("audit_dispatches", [])),
        "audit_verdicts_total": len(records.get("audit_verdicts", [])),
        "parse_errors_total": len(records.get("parse_errors", [])),
        "warnings_total": len(records.get("warnings", [])),
        "tasks_with_records": len(task_ids_with_records),
        "tasks_with_record_issues": len(task_ids_with_record_issues),
        "records_root_exists": bool(records.get("records_root_exists")),
        "session_task_count": len(records.get("task_sessions", {})),
        "publish_task_count": len(records.get("task_publishes", {})),
        "claim_task_count": len(records.get("task_claims", {})),
        "return_task_count": len(records.get("task_returns", {})),
        "audit_dispatch_task_count": len(records.get("task_audit_dispatches", {})),
        "audit_verdict_task_count": len(records.get("task_audit_verdicts", {})),
        "duplicate_session_ids": duplicate_session_ids,
        "duplicate_claim_ids": duplicate_claim_ids,
        "task_id_mismatch_count": sum(
            1 for warning in records.get("warnings", []) if "task_id mismatch" in str(warning)
        ),
    }


def build_records_diagnostics(records: dict[str, Any], tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []

    for task in tasks:
        for check in task.get("record_ref_checks", []):
            if check.get("status") not in {"missing", "conflict"}:
                continue
            diagnostics.append(
                {
                    "severity": check.get("level"),
                    "kind": "missing_record" if check.get("status") == "missing" else "record_reference_conflict",
                    "task_id": task.get("task_id"),
                    "field": check.get("reference"),
                    "record_type": check.get("record_type"),
                    "record_id": check.get("record_id"),
                    "path": task.get("path"),
                    "message": check.get("message"),
                }
            )

    for record_type, items in (
        ("session", records.get("sessions", [])),
        (RecordType.PUBLISH, records.get("publishes", [])),
        (RecordType.CLAIM, records.get("claims", [])),
    ):
        for record in items:
            record_id = record.get("record_id")
            for message in record.get("parse_errors", []):
                diagnostics.append(
                    {
                        "severity": "warn",
                        "kind": "parse_error",
                        "task_id": record.get("task_id"),
                        "field": None,
                        "record_type": record_type,
                        "record_id": record_id,
                        "path": record.get("path"),
                        "message": message,
                    }
                )
            for message in record.get("warnings", []):
                lowered = str(message).lower()
                severity = "needs_owner" if "task_id mismatch" in lowered else "warn"
                kind = "task_id_mismatch" if "task_id mismatch" in lowered else "record_warning"
                diagnostics.append(
                    {
                        "severity": severity,
                        "kind": kind,
                        "task_id": record.get("task_id"),
                        "field": None,
                        "record_type": record_type,
                        "record_id": record_id,
                        "path": record.get("path"),
                        "message": message,
                    }
                )

    for record_type, index_name in (("session", "session_index"), ("claim", "claim_index")):
        for record_id, matches in records.get(index_name, {}).items():
            if len(matches) <= 1:
                continue
            diagnostics.append(
                {
                    "severity": "needs_owner",
                    "kind": "duplicate_record_id",
                    "task_id": None,
                    "field": None,
                    "record_type": record_type,
                    "record_id": record_id,
                    "path": None,
                    "message": f"Duplicate {record_type}_id found: {record_id}",
                    "related_tasks": sorted({str(item.get('task_id')) for item in matches if item.get('task_id')}),
                    "matches": [
                        {
                            "path": item.get("path"),
                            "task_id": item.get("task_id"),
                            "record_id": item.get("record_id"),
                        }
                        for item in matches
                    ],
                }
            )

    diagnostics.sort(
        key=lambda item: (
            {"info": 0, "warn": 1, "needs_owner": 2}.get(str(item.get("severity")), 9),
            str(item.get("task_id") or ""),
            str(item.get("record_type") or ""),
            str(item.get("field") or ""),
            str(item.get("record_id") or ""),
            str(item.get("message") or ""),
        )
    )
    return diagnostics


def _effective_claimed_identity(task: dict[str, Any], metadata: dict[str, Any], queue_state: str, claim_identity: str | None) -> tuple[Any, str]:
    """AIPOS-F311 件①: 开工 / 交回 / 结案归属比对身份 = 该卡有效认领身份(唯一实现 claim_identity.effective_claim_identity)。

    显式传入的 claim_identity 优先(basis=explicit); 未传且 task 带 repo_root 与 task_id、卡处于 claimed(归属比对与 needs_owner 判定所在态;
    complete / block 等账务动词由 queue_mutation 显式传入, 不经此处)时自动解析: 仅本轮补正记录 / 本轮有效 claim 记录被采用
    (basis=correction / claim_record), 否则保持原 metadata['claimed_by'] 历史口径(basis=card)——无 repo_root 的内存单测、其余队列态与
    无补正旧卡 100% 兼容, 全队列 validate 不为 completed / blocked 存量卡逐卡读盘。
    推导读不出(ValueError / OSError / SchemaLoadError)= 不放宽: 保持卡面口径并出声(stderr), 由下游账务动词按同一单源 fail-closed。
    返回 (claimed_identity, basis)。"""
    explicit = str(claim_identity or "").strip()
    if explicit:
        return explicit, "explicit"
    card_claimed_by = metadata.get("claimed_by")
    repo_root = task.get("repo_root")
    task_id = str(metadata.get("task_id") or "").strip()
    if not repo_root or not task_id or queue_state != "claimed":
        return card_claimed_by, "card"
    try:
        from tools.aipos_cli.claim_identity import effective_claim_identity

        effective = effective_claim_identity(repo_root, task_id, metadata)
    except (ValueError, OSError, SchemaLoadError) as exc:
        print(f"AIPOS-F311: effective claim identity unreadable for {task_id}, falls back to card claimed_by: {exc}", file=sys.stderr)
        return card_claimed_by, "card"
    instance = str(effective.get("instance") or "").strip()
    basis = str(effective.get("basis") or "").strip()
    if instance and basis in {"correction", "claim_record"}:
        return instance, basis
    return card_claimed_by, "card"


def validate_task(
    task: dict[str, Any],
    duplicate_task_ids: set[str] | None = None,
    current_actor: str | None = None,
    records: dict[str, Any] | None = None,
    profiles: dict[str, Any] | None = None,
    claim_identity: str | None = None,
) -> dict[str, Any]:
    metadata = task["metadata"]
    queue_state = task["queue_state"]
    blocking_reasons: list[str] = []
    warnings: list[str] = []
    needs_owner_reasons: list[str] = []
    # AIPOS-F308: claim_identity = 该卡有效认领身份(claim_identity.effective_claim_identity 唯一推导: 本轮补正 > 本轮 claim 记录);
    # 非空 = 开工 / 交回归属比对以其为准(卡面 claimed_by 可能是历史错名, 只留档); 空 / 未传 = 历史行为(比对卡面 claimed_by)
    # AIPOS-F311 件①: 未显式传入时自动解析(有 repo_root 的真实卡), 调用方(validate_tasks / audit_validated / queue_mutation 全路径)口径一致
    claimed_identity, claimed_identity_basis = _effective_claimed_identity(task, metadata, queue_state, claim_identity)
    match_details = {
        "matched": False,
        "reason": "not_checked",
        "matched_value": None,
        "actor_canonical_agent": None,
        "task_assigned_to_canonical": None,
        "actor_aliases": [],
    }

    if task["parse_errors"]:
        for error in task["parse_errors"]:
            _add(blocking_reasons, f"Frontmatter parse issue: {error}")

    for field in REQUIRED_FIELDS:
        if _is_missing(metadata.get(field)):
            _add(blocking_reasons, f"Missing required field: {field}")

    task_id = metadata.get("task_id")
    if duplicate_task_ids and task_id in duplicate_task_ids:
        _add(blocking_reasons, f"Duplicate task_id across queue: {task_id}")
        _add(needs_owner_reasons, f"Duplicate task_id requires manual repair: {task_id}")

    if task["frontmatter_status"] != queue_state:
        _add(blocking_reasons, "Queue directory does not match frontmatter status")
        _add(needs_owner_reasons, "Directory/status mismatch")

    from tools.aipos_cli.task_loader import QUEUE_STATES  # AIPOS-F104 件②: 队列目录值域唯一投影(惰性: task_loader 链)

    if queue_state not in QUEUE_STATES:
        _add(blocking_reasons, f"Invalid queue state: {queue_state}")

    if _is_missing(metadata.get("project")):
        _add(warnings, "Missing project")
    if _is_missing(metadata.get("agent_instance")) and not _is_missing(metadata.get("assigned_to")):
        _add(warnings, "Missing agent_instance")
    if _is_missing(metadata.get("model_tier")):
        if str(metadata.get("risk_level")).lower() == "high":
            _add(needs_owner_reasons, "High-risk task missing model_tier")
        else:
            _add(warnings, "Missing model_tier")
    if _is_missing(metadata.get("session_policy")):
        _add(warnings, "Missing session_policy")
    if _is_missing(metadata.get("context_isolation")):
        if str(metadata.get("risk_level")).lower() == "high":
            _add(needs_owner_reasons, "High-risk task missing context_isolation")
        else:
            _add(warnings, "Missing context_isolation")
    if _is_missing(metadata.get("artifact_scope")):
        _add(warnings, "Missing artifact_scope")
    if _is_missing(metadata.get("memory_scope")):
        _add(warnings, "Missing memory_scope")

    _validate_external_intake_metadata(metadata, warnings)
    # AIPOS-F133 件③: 传治理根, 依赖判据读门生记录(task_complexity.unmet_dependencies 唯一实现; 原不传 → 退回卡面自报)
    governance_root = Path(task["repo_root"]) if task.get("repo_root") else None
    # 依赖门 = 认领门: 只对 pending(可认领)卡执行; 已认领/已结案卡不再按依赖判(原各状态都判, 结案卡也会因存量依赖报 BLOCK)
    complexity = validate_task_complexity(metadata, enforce_dependency_gate=(queue_state == "pending"), governance_root=governance_root)
    for message in complexity["blocking_reasons"]:
        _add(blocking_reasons, message)
    classification_warnings = list(complexity["warnings"])
    for message in complexity["needs_owner_reasons"]:
        _add(needs_owner_reasons, message)

    if metadata.get("needs_owner") is True:
        _add(needs_owner_reasons, "needs_owner is true")
    if metadata.get("approval_required") is True:
        _add(needs_owner_reasons, "approval_required is true")
    if metadata.get("owner_review_required") is True:
        _add(needs_owner_reasons, "owner_review_required is true")

    if current_actor:
        claim_policy = str(metadata.get("claim_policy") or "").strip()
        if claim_policy == "specific_instance_only":
            match_details = specific_instance_match_details(metadata, current_actor, profiles or {})
            actor_matches = bool(match_details.get("matched"))
            if not actor_matches:
                required = match_details.get("required_instance_id") or "<missing>"
                claimant = match_details.get("claimant_instance_id") or "<missing>"
                _add(
                    blocking_reasons,
                    f"specific_instance_only requires {required}; current instance is {claimant}",
                )
        else:
            actor_matches = (
                actor_matches_task(task, current_actor, profiles or {})
                or actor_matches_task_actor(current_actor, claimed_identity, profiles or {})
                if profiles is not None
                else current_actor in {
                    metadata.get("assigned_to"),
                    metadata.get("agent_instance"),
                    metadata.get("claimed_by"),
                    claimed_identity,
                }
            )
        if profiles is not None:
            if claim_policy != "specific_instance_only":
                match_details = actor_match_details(task, current_actor, profiles)
            availability_warning = availability_warning_for_actor(current_actor, profiles)
            if availability_warning:
                _add(warnings, availability_warning)
        if not actor_matches:
            _add(blocking_reasons, "Current actor does not match assigned_to or agent_instance")

        reviewed_executor = str(metadata.get("reviewed_executor_instance") or "").strip()
        distinct_required = metadata.get("independence_distinct_instance") is True or str(
            metadata.get("independence_distinct_instance") or ""
        ).lower() == "true"
        if reviewed_executor and distinct_required:
            if profiles is not None:
                actor_resolved = resolve_instance_id(current_actor, profiles or {})
                reviewed_resolved = resolve_instance_id(reviewed_executor, profiles or {})
                same_instance = (
                    actor_resolved.get("resolution") != "ambiguous"
                    and reviewed_resolved.get("resolution") != "ambiguous"
                    and bool(actor_resolved.get("canonical_instance_id"))
                    and actor_resolved.get("canonical_instance_id") == reviewed_resolved.get("canonical_instance_id")
                )
            else:
                same_instance = current_actor == reviewed_executor
            if same_instance:
                _add(
                    blocking_reasons,
                    f"independence_distinct_instance requires auditor distinct from reviewed_executor_instance {reviewed_executor}",
                )

    if queue_state == "claimed":
        for field in ("claim_id", "claimed_by", "claimed_at", "active_session_id"):
            if _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Claimed task missing {field}")
        if not _is_missing(metadata.get("claim_id")) and not _valid_runtime_id(
            metadata.get("claim_id"), RecordType.CLAIM, task_id
        ):
            _add(blocking_reasons, "Invalid claim_id format on claimed task")
        if not _is_missing(metadata.get("active_session_id")) and not _valid_runtime_id(
            metadata.get("active_session_id"), "session", task_id
        ):
            _add(blocking_reasons, "Invalid active_session_id format on claimed task")
        # AIPOS-F311 件①②: 卡面归属一致性按有效认领身份比对(已补正卡以补正实例为准, 不再误报 needs_owner; 未补正 = 原卡面 claimed_by 口径)
        claimed_by_matches = (
            actor_matches_task_actor(claimed_identity, metadata.get("assigned_to"), profiles or {})
            or actor_matches_task_actor(claimed_identity, metadata.get("agent_instance"), profiles or {})
            if profiles is not None
            else claimed_identity in {metadata.get("assigned_to"), metadata.get("agent_instance")}
        )
        if claimed_identity and not claimed_by_matches:
            _add(needs_owner_reasons, "claimed_by does not match assigned_to or agent_instance")
        if metadata.get("last_session_id") and metadata.get("active_session_id"):
            _add(warnings, "Claimed task has both last_session_id and active_session_id")
        if current_actor and claimed_identity and not (
            actor_matches_task_actor(current_actor, claimed_identity, profiles or {})
            if profiles is not None
            else claimed_identity == current_actor
        ):
            _add(blocking_reasons, "Task is claimed by another actor")

    elif queue_state == "completed":
        for field in ("completed_by", "completed_at"):
            if _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Completed task missing {field}")
        if _is_missing(metadata.get("last_session_id")):
            _add(warnings, "Completed task missing last_session_id")
        if not _is_missing(metadata.get("active_session_id")):
            _add(blocking_reasons, "Completed task should not have active_session_id")

    elif queue_state == "blocked":
        for field in ("blocked_by", "blocked_at", "block_reason"):
            if _is_missing(metadata.get(field)):
                _add(blocking_reasons, f"Blocked task missing {field}")
        if _is_missing(metadata.get("last_session_id")):
            _add(warnings, "Blocked task missing last_session_id")
        if not _is_missing(metadata.get("active_session_id")):
            _add(blocking_reasons, "Blocked task should not have active_session_id")

    elif queue_state == "pending":
        if not _is_missing(metadata.get("active_session_id")):
            _add(warnings, "Pending task has active_session_id")
        if not _is_missing(metadata.get("claim_id")):
            _add(warnings, "Pending task retains claim_id")

    record_links = {"sessions": [], "claims": []}
    record_ref_checks = {"checks": [], "warnings": [], "needs_owner_reasons": []}
    if records is not None and task_id:
        record_links = find_records_for_task(records, str(task_id))
        record_ref_checks = check_task_record_refs(task, records)
        for message in record_ref_checks["warnings"]:
            _add(warnings, message)
        for message in record_ref_checks["needs_owner_reasons"]:
            _add(needs_owner_reasons, message)

    verdict = _derive_verdict(blocking_reasons, warnings, needs_owner_reasons)
    recommended_action = {
        Verdict.PASS: "start_session",
        Verdict.WARN: "acknowledge_and_continue",
        Verdict.NEEDS_OWNER: "send_to_needs_owner",
        Verdict.BLOCK: "do_not_execute",
    }[verdict]
    if "Queue directory does not match frontmatter status" in blocking_reasons:
        recommended_action = "repair_status_frontmatter"

    return {
        **task,
        "status": metadata.get("status"),
        "verdict": verdict,
        "blocking_reasons": blocking_reasons,
        "warnings": [*warnings, *classification_warnings],
        "classification_warnings": classification_warnings,
        "needs_owner_reasons": needs_owner_reasons,
        "recommended_action": recommended_action,
        "record_links": record_links,
        "record_ref_checks": record_ref_checks["checks"],
        "records": _task_records_summary(
            {"record_links": record_links, "record_ref_checks": record_ref_checks["checks"]}
        ),
        "actor_match": match_details,
        # AIPOS-F311 件①: 归属比对所用身份及其来源(explicit / correction / claim_record / card), 供审计与测试核对
        "claimed_identity": claimed_identity,
        "claimed_identity_basis": claimed_identity_basis,
    }


def validate_tasks(
    tasks: list[dict[str, Any]],
    current_actor: str | None = None,
    records: dict[str, Any] | None = None,
    profiles: dict[str, Any] | None = None,
) -> dict[str, Any]:
    counts = Counter(task["task_id"] for task in tasks if task.get("task_id"))
    duplicate_task_ids = {task_id for task_id, count in counts.items() if count > 1}

    validated = [
        validate_task(task, duplicate_task_ids, current_actor=current_actor, records=records, profiles=profiles)
        for task in tasks
    ]
    authority_report = build_authority_report(tasks=validated, records=records or {})
    authority_by_path = {
        finding["subject_ref"]: finding
        for finding in authority_report.get("task_authority", [])
        if finding.get("subject_ref")
    }
    for task in validated:
        task_authority = authority_by_path.get(task.get("path"))
        if not task_authority:
            continue
        task["authority_verdict"] = task_authority.get("authority_verdict")
        task["effective_truth"] = bool(task_authority.get("effective_truth", True))
        task["authority_findings"] = list(task_authority.get("authority_findings", []))
        if task.get("authority_verdict") in {"ORPHAN_INVALID", "QUARANTINED", "CONTRADICTORY"}:
            task["recommended_action"] = "owner_authority_review"
    summary = Counter(task["verdict"].lower() for task in validated)
    # AIPOS-255 F-BOARD-1: add queue_state counts for board UI
    queue_state_counts = Counter(task["queue_state"] for task in validated if task.get("queue_state"))
    return {
        "scope": "queue",
        "summary": {
            "total_tasks": len(validated),
            "pass": summary.get("pass", 0),
            "warn": summary.get("warn", 0),
            "block": summary.get("block", 0),
            "needs_owner": summary.get("needs_owner", 0),
            # AIPOS-255 F-BOARD-1: queue state counts (board UI contract)
            "pending": queue_state_counts.get("pending", 0),
            "claimed": queue_state_counts.get("claimed", 0),
            "blocked": queue_state_counts.get("blocked", 0),
            "completed": queue_state_counts.get("completed", 0),
        },
        "records_summary": build_records_summary(records or {}, validated),
        "records_diagnostics": build_records_diagnostics(records or {}, validated),
        "authority_summary": authority_report.get("authority_summary", {}),
        "authority_findings": authority_report.get("authority_findings", []),
        "effective_queue_summary": authority_report.get("effective_queue_summary", {}),
        "tasks": validated,
    }


def validate_single_task(
    task: dict[str, Any],
    tasks: list[dict[str, Any]] | None = None,
    current_actor: str | None = None,
    records: dict[str, Any] | None = None,
    profiles: dict[str, Any] | None = None,
    claim_identity: str | None = None,
) -> dict[str, Any]:
    comparison_tasks = tasks or [task]
    counts = Counter(item["task_id"] for item in comparison_tasks if item.get("task_id"))
    duplicate_task_ids = {task_id for task_id, count in counts.items() if count > 1}
    return validate_task(task, duplicate_task_ids, current_actor=current_actor, records=records, profiles=profiles, claim_identity=claim_identity)
# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
