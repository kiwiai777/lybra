from __future__ import annotations

import json
from typing import Any





def _task_line(task: dict[str, Any]) -> str:
    assigned = task.get("assigned_to") or "-"
    agent = task.get("agent_instance") or "-"
    mode = task.get("task_mode") or "-"
    task_class = task.get("effective_task_class") or "simple"
    tier = task.get("model_tier") or "-"
    task_id = task.get("task_id") or "<missing-task-id>"
    title = task.get("title") or "<missing-title>"
    return (
        f"{task_id} | {task.get('queue_state')}/{task.get('status') or '-'} | {task.get('verdict')} | "
        f"{assigned} | {agent} | {mode} | {task_class} | {tier} | {title} | {task.get('path')}"
    )


def render_queue_text(report: dict[str, Any]) -> str:
    lines = ["Task Queue", "task_id | queue/status | verdict | assigned_to | agent_instance | task_mode | task_class | model_tier | title | path"]
    if not report["tasks"]:
        lines.append("(no task files found)")
        return "\n".join(lines)
    for task in report["tasks"]:
        lines.append(_task_line(task))
    return "\n".join(lines)


def render_queue_mutation_text(result: dict[str, Any]) -> str:
    lines = [
        "Queue Mutation",
        f"Action: {result.get('action') or '-'}",
        f"Task ID: {result.get('task_id') or '-'}",
        f"Actor: {result.get('actor') or '-'}",
        f"Source: {result.get('source_path') or '-'}",
        f"Target: {result.get('target_path') or '-'}",
        f"From State: {result.get('from_state') or '-'}",
        f"To State: {result.get('to_state') or '-'}",
        f"Dry-run: {result.get('dry_run')}",
        f"Would Write: {result.get('would_write')}" if "would_write" in result else None,
        f"Wrote: {result.get('wrote')}" if "wrote" in result else None,
        f"Would Move: {result.get('would_move')}" if "would_move" in result else None,
        f"Moved: {result.get('moved')}" if "moved" in result else None,
        f"Records Enabled: {result.get('records_enabled')}" if "records_enabled" in result else None,
        f"Proposed Claim ID: {result.get('proposed_claim_id') or '-'}" if result.get("with_records") else None,
        f"Proposed Session ID: {result.get('proposed_session_id') or '-'}" if result.get("with_records") else None,
        f"Claim Log Path: {result.get('claim_log_path') or '-'}" if result.get("with_records") else None,
        f"Session Record Path: {result.get('session_record_path') or '-'}" if result.get("with_records") else None,
    ]
    lines = [line for line in lines if line is not None]
    if result.get("blocking_reasons"):
        lines.append("Blocking Reasons:")
        lines.extend(f"- {reason}" for reason in result["blocking_reasons"])
    # AIPOS-F88 件①: 认领建卡工作树结果单列(建树失败 = 明确拒因, 不混进 warnings)
    if result.get("worktree_created"):
        lines.append(f"Worktree: {result.get('worktree_path')} (branch {result.get('worktree_branch')})")
        if result.get("worktree_carried_line"):
            # AIPOS-F186 件②: 撤换承继(卡分支从原卡分支 tip 建)
            lines.append(f"  {result.get('worktree_carried_line')}")
    elif result.get("worktree_error"):
        # AIPOS-F90 件①: 建树失败 = 门拒认领(队列与记录未变更)
        lines.append(f"✗ 卡工作树未建立(认领被拒, 队列与记录未变更): {result.get('worktree_error')}")
    if result.get("warnings"):
        lines.append("Warnings:")
        lines.extend(f"- {warning}" for warning in result["warnings"])
    if result.get("record_writes"):
        lines.append("Record Writes:")
        lines.extend(f"- {item.get('path')} ({item.get('record_type')})" for item in result["record_writes"])
    if result.get("record_updates"):
        lines.append("Record Updates:")
        lines.extend(f"- {item.get('path')} ({item.get('record_type')})" for item in result["record_updates"])
    if result.get("record_warnings"):
        lines.append("Record Warnings:")
        lines.extend(f"- {warning}" for warning in result["record_warnings"])
    lines.append(f"Safety Notice: {result.get('safety_notice') or '-'}")
    return "\n".join(lines)


def render_my_tasks_text(report: dict[str, Any], actor: str) -> str:
    lines = [f"My Tasks: {actor}"]
    if report.get("availability_status"):
        lines.append(f"availability: {report.get('availability_status')}")
    if report.get("availability_warning"):
        lines.append(f"warning: {report.get('availability_warning')}")
    if not report["tasks"]:
        lines.append("(no matching tasks)")
        return "\n".join(lines)
    for task in report["tasks"]:
        lines.append(_task_line(task))
        match_reason = task.get("actor_match", {}).get("reason")
        if match_reason and match_reason != "not_checked":
            lines.append(f"  actor_match: {match_reason}")
        reasons = task["blocking_reasons"] or task["warnings"] or task["needs_owner_reasons"]
        if reasons:
            lines.append(f"  notes: {', '.join(reasons[:3])}")
        carried = (task.get("metadata") or {}).get("carried_from")
        if carried:
            # AIPOS-F186 件②: 撤换承继来源(开工面 JSON 另有 carried_line 含先合入当前基线的命令)
            from tools.aipos_cli.next_resolver import carried_kickoff_line

            try:
                line = carried_kickoff_line(task.get("metadata"), str(task.get("task_id") or ""))
            except ValueError as exc:
                line = f"CARRIED_FROM_INVALID: {exc}"
            lines.append(f"  carried_from: {line}")
    return "\n".join(lines)


def render_needs_owner_text(report: dict[str, Any], *, groups: dict[str, list[dict[str, Any]]] | None = None,
                            lane: str | list[str] | None = None) -> str:
    """AIPOS-F133 件②: groups(machine_zone.group_rows_by_lane 结果)给出 = 按 lane 分组输出; lane 给出 = 标题注明过滤。
    AIPOS-F141: report["view"](machine_zone.visible_cards 结果)给出 = 冻结行标 frozen_marker, 末尾附同一汇总行(render_visible_summary)。"""
    from tools.aipos_cli.machine_zone import lane_filter_label, lane_view_declaration, render_visible_summary  # AIPOS-F139: 集合

    view = report.get("view")
    lines = ["Needs Owner" + (f" — lane {lane_filter_label(lane)}" if lane else "")]
    summary = render_visible_summary(view) if view else []
    if not report["tasks"]:
        lines.append("(no tasks currently require owner review)")
        return "\n".join(lines + summary)
    marker = str(lane_view_declaration()["visible_cards"]["frozen_marker"]) if view else ""

    def _emit(task: dict[str, Any]) -> None:
        lines.append(_task_line(task) + (f" {marker}" if task.get("frozen") else ""))
        reasons = task["needs_owner_reasons"] or task["blocking_reasons"] or ["owner review requested"]
        lines.append(f"  reasons: {', '.join(reasons[:3])}")
        if task.get("lane_error"):
            lines.append(f"  lane: {task.get('lane_error')}")

    if groups:
        for name, tasks in groups.items():
            lines.append(f"== lane {name} ({len(tasks)}) ==")
            for task in tasks:
                _emit(task)
        return "\n".join(lines + summary)
    for task in report["tasks"]:
        _emit(task)
    return "\n".join(lines + summary)


def render_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def render_draft_result_text(result: dict[str, Any]) -> str:
    action = result.get("action") or "draft_action"
    if action == "draft_publish":
        lines = [
            "Draft Publish",
            f"Source: {result.get('source_path') or '-'}",
            f"Target: {result.get('target_path') or '-'}",
            f"Task ID: {result.get('task_id') or '-'}",
            f"Verdict: {result.get('verdict') or '-'}",
            f"Dry-run: {result.get('dry_run')}" if "dry_run" in result else None,
            (
                f"Would Write: {result.get('would_write')}"
                if "would_write" in result
                else f"Wrote: {result.get('wrote')}"
            ),
            f"Wrote: {result.get('wrote')}" if "wrote" in result else None,
        ]
        lines = [line for line in lines if line is not None]
        blocking_reasons = result.get("blocking_reasons", [])
        warnings = result.get("warnings", [])
        if blocking_reasons:
            lines.append("Blocking Reasons:")
            lines.extend(f"- {reason}" for reason in blocking_reasons)
        if warnings:
            lines.append("Warnings:")
            lines.extend(f"- {warning}" for warning in warnings)
        if result.get("planned_writes"):
            lines.append("Planned Writes:")
            lines.extend(f"- {item.get('path')} ({item.get('kind')})" for item in result["planned_writes"])
        lines.append(
            "Safety Notice: draft_publish writes a validated draft to 5_tasks/queue/pending/ "
            "and a publish provenance record. It does not claim, complete, block, or run agents."
        )
        return "\n".join(lines)

    lines = [
        f"Action: {action}",
        f"task_id: {result.get('task_id') or '-'}",
        f"target_path: {result.get('target_path') or result.get('path') or '-'}",
        f"verdict: {result.get('verdict') or '-'}",
        f"dry_run: {result.get('dry_run')}" if "dry_run" in result else None,
        f"would_write: {result.get('would_write')}" if "would_write" in result else None,
        f"wrote: {result.get('wrote')}" if "wrote" in result else None,
    ]
    lines = [line for line in lines if line is not None]
    blocking_reasons = result.get("blocking_reasons", [])
    warnings = result.get("warnings", [])
    if blocking_reasons:
        lines.append("blocking_reasons:")
        lines.extend(f"- {reason}" for reason in blocking_reasons)
    if warnings:
        lines.append("warnings:")
        lines.extend(f"- {warning}" for warning in warnings)
    if result.get("planned_writes"):
        lines.append("planned_writes:")
        lines.extend(f"- {item.get('path')} ({item.get('kind')})" for item in result["planned_writes"])
    return "\n".join(lines)


def render_draft_list_text(result: dict[str, Any]) -> str:
    lines = ["Draft List", "task_id | status | verdict | assigned_to | project | task_class | title | path"]
    drafts = result.get("drafts", [])
    if not drafts:
        lines.append("(no draft files found)")
        return "\n".join(lines)
    for draft in drafts:
        lines.append(
            f"{draft.get('task_id') or '-'} | {draft.get('status') or '-'} | {draft.get('verdict') or '-'} | "
            f"{draft.get('assigned_to') or '-'} | {draft.get('project') or '-'} | "
            f"{draft.get('effective_task_class') or 'simple'} | {draft.get('title') or '-'} | {draft.get('path') or '-'}"
        )
    return "\n".join(lines)


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
