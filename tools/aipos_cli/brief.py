"""AIPOS-F67: lybra brief — 顾问真相派生(冷启动简报算出来,不写出来)

零新解析器红线: 全部转调既有实现
- records 读取 → tools/aipos_cli/records.py (F55 分组缓存)
- queue 读取 → 既有 lybra_queue_list via confirm_client
- 治理档/decision/stage 解析 → 既有声明解析 (governance_add 用的同一套)
- 阶段快照检查 → finalize.py::check_stage_archive_gate

输出先列接手要用的四节(AIPOS-F353: 未处理交接、在途卡、最近的 Owner 决定、进行中的里程碑), 再列五项:
1. 阶段坐标 (最新 stage 快照)
2. 增量真相 (该快照后的 decision_log, 按 status/superseded_by 裁剪)
3. 当前在跑什么 (queue 各态计数 + 在途卡三查)
4. active 契约清单 (治理档按 status 筛选, 标出辖域冲突)
5. 新鲜度自曝 (stage 快照距今多久、多少卡未入快照)
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import datetime
from tools.aipos_cli.clock import local_now, utc_now
from pathlib import Path
from typing import Any

from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
from tools.schema_loader import resolve_governance_path


def _parse_date(date_str: str | None) -> datetime | None:
    """解析日期字符串为 datetime (支持 ISO8601 和 YYYY-MM-DD)。"""
    if not date_str:
        return None
    date_str = str(date_str).strip()
    # Try ISO8601 with timezone
    for fmt in ["%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"]:
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return None


def _get_stage_snapshot_info(governance_root: Path, repo_root: Path | None = None,
                             unreadable: list[str] | None = None) -> dict[str, Any]:
    """获取最新阶段快照信息 (转调 finalize.py 的 stage gate 逻辑)。
    
    Returns:
        {
            "latest_snapshot": Path | None,
            "snapshot_date": str | None,
            "stage_name": str | None,
            "snapshot_count": int,
            "days_since_snapshot": int | None,
        }
    """
    from tools.aipos_cli.finalize import check_stage_archive_gate
    
    from tools.aipos_cli.workspace_config import stage_archive_root

    gate_result = check_stage_archive_gate(governance_root, repo_root)

    # AIPOS-F145 件①: 阶段档案落点经唯一读取口(project.json paths.stage_archive_root 声明, 缺省 = governance_structure)
    stage_dir = stage_archive_root(governance_root)
    
    if not stage_dir.is_dir():
        return {
            "latest_snapshot": None,
            "snapshot_date": None,
            "stage_name": None,
            "snapshot_count": 0,
            "days_since_snapshot": None,
        }
    
    # 获取所有快照 (排除 README/index) - 按 mtime 排序（最新的在最后）
    snapshots = sorted(
        (p for p in stage_dir.glob("*.md")
         if p.name.lower() not in {"readme.md", "index.md"}),
        key=lambda p: p.stat().st_mtime
    )
    
    if not snapshots:
        return {
            "latest_snapshot": None,
            "snapshot_date": None,
            "stage_name": None,
            "snapshot_count": 0,
            "days_since_snapshot": None,
        }
    
    latest = snapshots[-1]
    
    # 解析 frontmatter
    # AIPOS-F100 件②: 读不出不省略——收进 unreadable(展示「读不出: <路径>: <原因>」)
    try:
        fm, _ = require_frontmatter(latest, allow_missing_block=True)
        snapshot_date = fm.get("snapshot_date")
        stage_name = fm.get("stage_name")
    except FrontmatterReadError as exc:
        if unreadable is not None:
            unreadable.append(str(exc))
        snapshot_date = None
        stage_name = None
    
    # 计算距今天数
    days_since = None
    if snapshot_date:
        dt = _parse_date(snapshot_date)
        if dt:
            now = utc_now() if dt.tzinfo else local_now()
            delta = now - dt
            days_since = delta.days
    
    return {
        "latest_snapshot": latest,
        "snapshot_date": snapshot_date,
        "stage_name": stage_name,
        "snapshot_count": len(snapshots),
        "days_since_snapshot": days_since,
    }


def _get_decision_log_entries(
    governance_root: Path,
    since_date: datetime | None = None,
    repo_root: Path | None = None,
    unreadable: list[str] | None = None,
) -> list[dict[str, Any]]:
    """获取 decision_log 条目 (按 status 裁剪, 尊重 superseded_by)。
    
    Args:
        governance_root: 治理工作区根
        since_date: 只返回此日期之后的条目
        repo_root: 产品仓根
    
    Returns:
        按时间排序的 decision 条目列表, 每项含 {path, frontmatter, decided_at_dt}
    """
    try:
        decision_log_dir = resolve_governance_path("decision_log_dir", governance_root, repo_root)
    except Exception as e:
        # Fail-closed: 路径解析失败
        raise ValueError(f"decision_log_dir resolution failed: {e}")
    
    if not decision_log_dir.is_dir():
        # Fail-closed: 目录不存在
        raise ValueError(f"decision_log directory does not exist: {decision_log_dir}")
    
    entries = []
    
    # 遍历 YYYY-MM 子目录
    for month_dir in sorted(decision_log_dir.glob("*")):
        if not month_dir.is_dir():
            continue
        
        for md_file in sorted(month_dir.glob("*.md")):
            try:
                fm, body = require_frontmatter(md_file, allow_missing_block=True)
                
                # 解析 decided_at
                decided_at = fm.get("decided_at")
                decided_dt = _parse_date(decided_at)
                
                # since_date 过滤
                if since_date and decided_dt:
                    if decided_dt < since_date:
                        continue
                
                entries.append({
                    "path": md_file,
                    "frontmatter": fm,
                    "body": body,
                    "decided_at_dt": decided_dt,
                })
            except FrontmatterReadError as exc:
                if unreadable is not None:
                    unreadable.append(str(exc))
                continue
            except Exception:
                continue
    
    # 按 decided_at 排序
    entries.sort(key=lambda x: x["decided_at_dt"] or datetime.min)
    
    # 按 status 和 superseded_by 裁剪
    active_entries = []
    superseded_map: dict[str, str] = {}  # old_path -> new_path
    
    for entry in entries:
        status = entry["frontmatter"].get("status", "").lower()
        superseded_by = entry["frontmatter"].get("superseded_by")
        
        # 只保留 active 的
        if status == "active":
            active_entries.append(entry)
        
        # 记录 superseded 关系
        if superseded_by:
            old_path = str(entry["path"])
            superseded_map[old_path] = str(superseded_by)
    
    return active_entries


def _get_governance_docs(governance_root: Path, repo_root: Path | None = None,
                         unreadable: list[str] | None = None) -> list[dict[str, Any]]:
    """获取治理文档清单 (按 status 筛选 active, 标出辖域冲突)。
    
    Returns:
        治理文档列表, 每项含 {path, name, status, jurisdiction, conflicts}
    """
    try:
        governance_docs_dir = resolve_governance_path("governance_docs", governance_root, repo_root)
    except Exception as e:
        # Fail-closed: 路径解析失败
        raise ValueError(f"governance_docs resolution failed: {e}")
    
    if not governance_docs_dir.is_dir():
        # Fail-closed: 目录不存在
        raise ValueError(f"governance_docs directory does not exist: {governance_docs_dir}")
    
    docs = []
    
    for md_file in sorted(governance_docs_dir.glob("*.md")):
        if md_file.name.lower() in {"readme.md", "index.md"}:
            continue
        
        try:
            fm, body = require_frontmatter(md_file, allow_missing_block=True)
            
            status = fm.get("status", "").lower()
            jurisdiction = fm.get("jurisdiction", "")
            
            docs.append({
                "path": md_file,
                "name": md_file.name,
                "status": status,
                "jurisdiction": jurisdiction,
                "frontmatter": fm,
            })
        except FrontmatterReadError as exc:
            if unreadable is not None:
                unreadable.append(str(exc))
            continue
        except Exception:
            continue
    
    # 只保留 active 的
    active_docs = [d for d in docs if d["status"] == "active"]
    
    # 检测辖域冲突 (两个 active 文档辖域重叠)
    for doc in active_docs:
        doc["conflicts"] = []
    
    # 简单冲突检测: 如果 jurisdiction 字段有值且相同, 标记冲突
    jurisdiction_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for doc in active_docs:
        jurisdiction = doc.get("jurisdiction", "").strip()
        if jurisdiction:
            jurisdiction_groups[jurisdiction].append(doc)
    
    for jurisdiction, group in jurisdiction_groups.items():
        if len(group) > 1:
            for doc in group:
                doc["conflicts"] = [other["name"] for other in group if other != doc]
    
    return active_docs


def _queue_dir_states() -> tuple[str, ...]:
    """AIPOS-F104 件②: 队列目录名 = task_loader.QUEUE_STATES(enums queue_state queue_dir 投影; returned 为记录推导态, 无目录)。"""
    from tools.aipos_cli.task_loader import QUEUE_STATES

    return QUEUE_STATES


def _get_queue_summary(governance_root: Path, repo_root: Path | None = None,
                       unreadable: list[str] | None = None, *, lane: str | list[str] | None = None,
                       include_frozen: bool = False, viewer: dict[str, Any] | None = None) -> dict[str, Any]:
    """获取队列摘要 (转调 records.py 读取记录; 卡遍历只走 task_loader.iter_queue_task_paths, AIPOS-F133 件①)。

    AIPOS-F141: 卡行经四视图唯一可见卡入口 machine_zone.visible_cards(冻结卡缺省不计 = F122 唯一判定; lane 经唯一派生
    lane_of_card + 唯一过滤 filter_rows_by_lane, 给定 lane 时未解析 lane 的卡单独成「未归 lane」组);
    lanes = 按 lane 分组的同形摘要(group_rows_by_lane)。

    Returns:
        {
            <task_loader.QUEUE_STATES 各目录名>: int,  # pending/claimed/completed/blocked/withdrawn
            "in_flight": list[dict],  # 在途卡详情
            "lane_filter": list[str] | None,  # AIPOS-F139: --lane 仓集合(规范 lane 键)
            "lanes": {<lane>: {<各目录名>: int, "in_flight": list[dict]}},
            "frozen_hidden": list[str], "unresolved_lane": list[dict], "frozen_error": str | None,  # AIPOS-F141
        }
    """
    from tools.aipos_cli.machine_zone import group_rows_by_lane, visible_cards
    from tools.aipos_cli.records import load_records
    from tools.aipos_cli.task_loader import iter_queue_task_paths

    # load_records 的第一个参数是 repo_root (治理工作区根)
    records_data = load_records(governance_root, groups=["claims", "returns", "closures"])

    claims = records_data.get("claims", [])
    returns = records_data.get("returns", [])
    closures = records_data.get("closures", [])

    # 队列根解析(唯一读取口 task_loader.queue_root_for); 解析失败/目录不在 = fail-closed 报错而非返回全零
    try:
        from tools.aipos_cli.task_loader import queue_root_for  # AIPOS-F89 件① M8: 队列根唯一读取口

        queue_dir = queue_root_for(governance_root)
    except Exception as e:
        return {
            "error": f"Queue directory resolution failed: {e}",
            **{state: None for state in _queue_dir_states()},
            "in_flight": [],
        }

    if not queue_dir.exists():
        return {
            "error": f"Queue directory does not exist: {queue_dir}",
            **{state: None for state in _queue_dir_states()},
            "in_flight": [],
        }

    entries: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for card_file in iter_queue_task_paths(Path(governance_root)):
        try:
            fm, _ = require_frontmatter(card_file)
        except FrontmatterReadError as exc:
            if unreadable is not None:
                unreadable.append(str(exc))
            fm = None  # 读不出的卡仍计数(按所在目录), lane = 未解析; 冻结判定按文件名回落
        entries.append(({
            "task_id": (fm or {}).get("task_id"),
            "path": str(card_file),
            "queue_state": card_file.parent.name,
            "status": (fm or {}).get("status"),
        }, fm))
    view = visible_cards(Path(governance_root), entries, lane=lane, include_frozen=include_frozen,
                         viewer=viewer)  # AIPOS-F156 件②: 归属视角同一判定(归属其他实例的卡不计入, 单列 owner_other)
    rows = view["rows"]

    def _summary(subset: list[dict[str, Any]]) -> dict[str, Any]:
        counts = {state: sum(1 for r in subset if r["queue_state"] == state) for state in _queue_dir_states()}
        # 在途卡三查 (claimed 但缺某环节的)
        in_flight = []
        for r in subset:
            task_id = r.get("task_id")
            if r["queue_state"] != "claimed" or not task_id:
                continue
            missing = []
            if not any(c.get("task_id") == task_id for c in claims):
                missing.append("claim")
            if not any(x.get("task_id") == task_id for x in returns):
                missing.append("return")
            if not any(c.get("task_id") == task_id for c in closures):
                missing.append("closure")
            if missing:
                in_flight.append({"task_id": task_id, "missing": missing, "status": r.get("status"), "lane": r.get("lane")})
        return {**counts, "in_flight": in_flight}

    lanes = {name: _summary(subset) for name, subset in group_rows_by_lane(rows, Path(governance_root)).items()}
    lane_errors = sorted({f"{r.get('task_id') or '?'}: {r['lane_error']}" for r in rows if r.get("lane_error")})
    return {**_summary(rows), "lane_filter": lane, "lanes": lanes, "lane_errors": lane_errors,
            "frozen_hidden": view["frozen_hidden"], "unresolved_lane": view["unresolved_lane"], "frozen_error": view["frozen_error"],
            "owner_view": view["owner_view"], "owner_other": view["owner_other"]}


def _count_cards_since_snapshot(
    governance_root: Path,
    snapshot_date: datetime | None,
    repo_root: Path | None = None,
) -> int:
    """统计快照后完成的卡数 (通过 closures 记录)。"""
    if not snapshot_date:
        return 0
    
    from tools.aipos_cli.records import load_records
    
    records_data = load_records(governance_root, groups=["closures"])
    closures = records_data.get("closures", [])
    
    count = 0
    for closure in closures:
        closed_at = closure.get("closed_at")
        closed_dt = _parse_date(closed_at)
        
        if closed_dt and closed_dt > snapshot_date:
            count += 1
    
    return count


def _collect_sections(workspace_root: Path, repo_root: Path | None, since_dt: datetime | None, *, lane: Any, include_frozen: bool,
                      actor: str | None) -> dict[str, Any]:
    """简报五节的数据(只读)。键 = run_brief 输出用的同名变量; 队列读不出 = {"error": 原因}。"""
    from tools.aipos_cli.machine_zone import owner_viewer

    # 1. 阶段坐标
    unreadable: list[str] = []  # AIPOS-F100 件②: 读不出的文件不省略, 末节逐条列出
    stage_info = _get_stage_snapshot_info(workspace_root, repo_root, unreadable)

    # 2. 增量真相 (decision_log)
    snapshot_date = None
    if stage_info["snapshot_date"]:
        snapshot_date = _parse_date(stage_info["snapshot_date"])

    # 使用 since 参数或 snapshot_date (取较晚者)
    filter_date = since_dt
    if snapshot_date and (not filter_date or snapshot_date > filter_date):
        filter_date = snapshot_date

    decisions = _get_decision_log_entries(workspace_root, filter_date, repo_root, unreadable)

    # 3. 队列摘要
    queue_summary = _get_queue_summary(workspace_root, repo_root, unreadable, lane=lane, include_frozen=include_frozen,
                                       viewer=owner_viewer(workspace_root, actor=actor, lane=lane))

    # Fail-closed: 队列读不出 = 只带错误返回(run_brief 出声并非零退出)
    if "error" in queue_summary:
        return {"error": queue_summary["error"]}

    # AIPOS-F162 件②: 已结案卡补充审计链路(唯一实现 audit_derivation.supplementary_audit_overview, needs-owner 同读)
    from tools.aipos_cli.audit_derivation import supplementary_audit_overview

    supplementary = supplementary_audit_overview(workspace_root, unreadable)
    # AIPOS-F166 件②③: 有效信封用量预警(唯一判定 autonomy_policy.envelope_warnings)+ 合并后回归未完成(post_merge_regression.unfinished_regressions)
    from tools.aipos_cli.autonomy_policy import authorization_warnings, envelope_warnings
    from tools.aipos_cli.post_merge_regression import unfinished_regressions

    envelope_warns = envelope_warnings(workspace_root)
    # AIPOS-F232 件③: 项目授权告知(已用 / 到期; 唯一判定 autonomy_policy.authorization_notices, 行 = authorization_warnings, 收件箱 / loop status 同读)
    authorization_warns = authorization_warnings(workspace_root)
    regression_unfinished = unfinished_regressions(workspace_root)

    # 4. 治理文档清单
    governance_docs = _get_governance_docs(workspace_root, repo_root, unreadable)

    # 5. 新鲜度
    cards_since_snapshot = 0
    if snapshot_date:
        cards_since_snapshot = _count_cards_since_snapshot(workspace_root, snapshot_date, repo_root)
    return {"unreadable": unreadable, "stage_info": stage_info, "decisions": decisions, "queue_summary": queue_summary,
            "supplementary": supplementary, "envelope_warns": envelope_warns, "authorization_warns": authorization_warns,
            "regression_unfinished": regression_unfinished, "governance_docs": governance_docs, "cards_since_snapshot": cards_since_snapshot}


def _recent_decisions(workspace_root: Path, repo_root: Path | None, limit: int) -> list[dict[str, str]]:
    """最近的 Owner 决定(decision_log, 新的在前): {decided_at, title, path}。已归档 / 已被取代 / 还没定的不列。日期 = decided_at > date > 文件名;
    按月目录从新到旧读够即停。"""
    out: list[dict[str, str]] = []
    for month in sorted((p for p in resolve_governance_path("decision_log_dir", workspace_root, repo_root).glob("*") if p.is_dir()), reverse=True):
        for path in month.glob("*.md"):
            try:
                fm, body = require_frontmatter(path, allow_missing_block=True)
            except FrontmatterReadError as exc:
                out.append({"decided_at": path.stem[:10], "title": str(exc), "path": str(path)})
                continue
            if fm.get("superseded_by") or str(fm.get("status") or "").lower().startswith(("archived", "superseded", "draft", "pending", "proposed")):
                continue
            heading = next((line.lstrip("# ").strip() for line in body.splitlines() if line.startswith("#")), path.stem)
            out.append({"decided_at": str(fm.get("decided_at") or fm.get("date") or path.stem)[:10], "title": heading, "path": str(path)})
        if len(out) >= limit:
            break
    return sorted(out, key=lambda d: (d["decided_at"], d["path"]), reverse=True)[:limit]


def _cards_in_flight(workspace_root: Path, *, lane: Any, viewer: dict[str, Any] | None) -> list[dict[str, str]]:
    """已认领或受阻的卡(审计卡不单列, 最近改动的在前): {task_id, title, state, instance}。可见判定同队列摘要(machine_zone.visible_cards)。"""
    from tools.aipos_cli.audit_derivation import is_audit_card
    from tools.aipos_cli.claim_identity import effective_claim_identity
    from tools.aipos_cli.machine_zone import visible_cards
    from tools.aipos_cli.task_loader import iter_queue_task_paths

    entries = []
    paths = [p for p in iter_queue_task_paths(workspace_root) if p.parent.name in ("claimed", "blocked")]
    for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            fm: dict[str, Any] = require_frontmatter(path)[0]
        except FrontmatterReadError:
            fm = {}
        if not is_audit_card(str(fm.get("task_id") or path.stem), fm):
            entries.append(({"task_id": fm.get("task_id") or path.stem, "path": str(path), "queue_state": path.parent.name, "title": fm.get("title")}, fm))
    faces = {row["path"]: fm for row, fm in entries}
    return [{"task_id": str(r["task_id"]), "title": str(r.get("title") or ""), "state": str(r["queue_state"]),
             "instance": str(effective_claim_identity(workspace_root, str(r["task_id"]), faces[r["path"]], allow_card_fallback=True).get("instance") or "-")}
            for r in visible_cards(workspace_root, entries, lane=lane, viewer=viewer)["rows"]]


def _active_milestones(workspace_root: Path) -> list[dict[str, Any]]:
    """进行中的里程碑(路线图同一推导), 最近有活动的在前: {id, title, met, total, state}。"""
    from tools.aipos_cli.roadmap_drift import roadmap_status

    rows = [m for m in roadmap_status(workspace_root)["milestones"] if m.get("status") == "active"]
    rows.sort(key=lambda m: str(m.get("last_activity") or ""), reverse=True)
    return [{"id": m["id"], "title": m.get("title") or "", "met": m["progress"]["met"], "total": m["progress"]["total"], "state": m["status"]}
            for m in rows]


def entry_sections(workspace_root: Path, repo_root: Path | None, *, lane: Any, viewer: dict[str, Any] | None,
                   actor: str | None) -> list[tuple[str, Any]]:
    """接手会话先看的四节: [(节名, 取数函数)]; 便宜的在前。"""
    from tools.aipos_cli.handoff import _handoff_declaration
    from tools.aipos_cli.handoff_cli import entry_view

    limit = int(_handoff_declaration()["limits"]["recent_decisions"])
    return [("handoffs", lambda: entry_view(workspace_root, actor)),
            ("cards", lambda: _cards_in_flight(workspace_root, lane=lane, viewer=viewer)),
            ("decisions", lambda: _recent_decisions(workspace_root, repo_root, limit)),
            ("milestones", lambda: _active_milestones(workspace_root))]


def _entry_section_lines(name: str, data: Any, workspace_root: Path, lang: str) -> list[str]:
    from tools.aipos_cli.handoff import _handoff_declaration, text
    from tools.aipos_cli.handoff_cli import entry_lines
    from tools.aipos_cli.i18n import pick

    limits = _handoff_declaration()["limits"]

    def say(key: str, **values: Any) -> str:
        return pick(text(key, **values), lang)

    if name == "handoffs":
        return entry_lines(data, lang)
    if name == "cards":
        shown = data[:int(limits["entry_cards"])]
        more = [say("entry_more", count=len(data) - len(shown), command=f"lybra next --workspace-root {workspace_root}")] if len(data) > len(shown) else []
        return ([say("brief_cards_head", count=len(data))] + [say("brief_card_line", **c) for c in shown] + more) if data else [say("brief_cards_none")]
    if name == "decisions":
        return [say("brief_decisions_head")] + ([say("brief_decision_line", **d) for d in data] or [say("brief_decisions_none")])
    return [say("brief_milestone_head")] + ([say("brief_milestone_line", **m) for m in data[:int(limits["entry_milestones"])]]
                                            or [say("brief_milestone_none")])


def _entry_json(sections: list[tuple[str, Any]]) -> dict[str, Any]:
    """--json 的四节数据; 一节读不出 = {"error": 原因}, 不影响其余。"""
    out: dict[str, Any] = {}
    for name, compute in sections:
        try:
            out[name] = compute()
        except (OSError, ValueError, KeyError) as exc:
            out[name] = {"error": str(exc)}
    return out


def _print_entry(workspace_root: Path, sections: list[tuple[str, Any]], lang: str, deadline: float | None) -> bool:
    """逐节算、逐节印; 一节读不出 = 该节一行原因, 不影响其余。返回是否在限时内算完。"""
    from tools.aipos_cli.handoff import command, text
    from tools.aipos_cli.handoff_cli import within
    from tools.aipos_cli.i18n import pick

    finished = True
    for name, compute in sections:
        try:
            finished, data = within(deadline, compute)
            lines = _entry_section_lines(name, data, workspace_root, lang) if finished else []
        except (OSError, ValueError, KeyError) as exc:
            head = {"cards": "brief_cards_unknown", "decisions": "brief_decisions_head", "milestones": "brief_milestone_head"}.get(name)
            lines = ([pick(text(head), lang)] if head else []) + [pick(text("brief_section_failed", error=str(exc)), lang)]
        print("\n".join([*lines, ""]) if lines else "", end="\n" if lines else "", flush=True)
        if not finished:
            break
    print(pick(text("brief_continue", command=command(workspace_root, "next")), lang), flush=True)
    return finished


def run_brief(
    workspace_root: Path | None = None,
    repo_root: Path | None = None,
    output_format: str = "text",
    since: str | None = None,
    lane: str | list[str] | None = None,
    include_frozen: bool = False,
    actor: str | None = None,
    lang: str | None = None,
    full: bool = True,
) -> int:
    """运行 lybra brief 命令。先印接手要用的四节(交接 / 在途卡 / 最近 Owner 决定 / 里程碑, AIPOS-F353), 再印冷启动五节。
    
    Args:
        workspace_root: 治理工作区根 (默认: 当前目录或环境变量)
        repo_root: 产品仓根 (用于读取 schema, 默认: 自动检测)
        output_format: 输出格式 ("text" | "json")
        since: 只显示此日期之后的 decision (YYYY-MM-DD)
        lane: AIPOS-F133 件②: 只看该 lane(machine_zone.resolve_lane_filter 校验); 缺省 = 全部并按 lane 分组
        include_frozen: AIPOS-F141 件①: 存量冻结卡也计入(缺省不计, 汇总行给冻结张数)
        lang: 前四节的语言(缺省按 i18n.resolve_language)
        full: 不限时; False = 文本输出到 verbs.schema lybra_handoff.entry.budget_seconds 就先给已有部分并说明
        actor: AIPOS-F156 件②: 归属视角实例(machine_zone.owner_viewer; 缺省按 --lane 的信封归属实例, 都无 = 不按归属分)
    
    Returns:
        退出码 (0=成功)
    """
    # 解析 workspace_root
    if workspace_root is None:
        workspace_root = Path.cwd()
    else:
        workspace_root = Path(workspace_root)
    
    if not workspace_root.is_dir():
        print(f"Error: Workspace root not found: {workspace_root}", file=sys.stderr)
        return 1
    
    # 解析 since 参数
    since_dt = None
    if since:
        since_dt = _parse_date(since)
        if not since_dt:
            print(f"Error: Invalid date format: {since}. Use YYYY-MM-DD.", file=sys.stderr)
            return 1
    
    # AIPOS-F133 件②: --lane 校验(不在声明 = 拒, 点名可选值; 退出码读 verbs.schema lane_view.invalid_lane_exit_code)
    from tools.aipos_cli.handoff import command
    from tools.aipos_cli.handoff_cli import budget_line, entry_deadline, within
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.machine_zone import (LaneFilterInvalid, lane_filter_label, lane_view_declaration, owner_viewer,
                                              render_visible_summary, resolve_lane_filter)
    from tools.aipos_cli.task_loader import read_request_scope

    lang = lang or resolve_language()

    try:
        lane = resolve_lane_filter(workspace_root, lane)
    except LaneFilterInvalid as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return int(lane_view_declaration()["invalid_lane_exit_code"])

    try:
        sections = entry_sections(workspace_root, repo_root, lane=lane, viewer=owner_viewer(workspace_root, actor=actor, lane=lane), actor=actor)
        deadline = entry_deadline(full or output_format == "json")
        with read_request_scope():
            finished = output_format == "json" or _print_entry(workspace_root, sections, lang, deadline)
            entry = _entry_json(sections) if output_format == "json" else {}
            data = None
            if finished:
                finished, data = within(deadline, lambda: _collect_sections(workspace_root, repo_root, since_dt, lane=lane,
                                                                            include_frozen=include_frozen, actor=actor))
        if not finished:
            print(budget_line("budget_part_brief", command(workspace_root, "brief", "--full"), lang))
            return 0
        if "error" in data:
            print(f"Error: {data['error']}", file=sys.stderr)
            print(f"\nQueue path resolution failed. Please verify:", file=sys.stderr)
            print(f"  - Workspace root: {workspace_root}", file=sys.stderr)
            print(f"  - Expected queue structure: <workspace>/5_tasks/queue/", file=sys.stderr)
            return 1
        unreadable, stage_info, decisions, queue_summary = (data[k] for k in ("unreadable", "stage_info", "decisions", "queue_summary"))
        supplementary, envelope_warns, authorization_warns = (data[k] for k in ("supplementary", "envelope_warns", "authorization_warns"))
        regression_unfinished, governance_docs = data["regression_unfinished"], data["governance_docs"]
        cards_since_snapshot = data["cards_since_snapshot"]

        # 输出
        if output_format == "json":
            result = {
                "entry": entry,  # AIPOS-F353: 交接 / 在途卡 / 最近 Owner 决定 / 进行中的里程碑
                "stage": {
                    "latest_snapshot": str(stage_info["latest_snapshot"]) if stage_info["latest_snapshot"] else None,
                    "snapshot_date": str(stage_info["snapshot_date"]) if stage_info["snapshot_date"] else None,
                    "stage_name": stage_info["stage_name"],
                    "snapshot_count": stage_info["snapshot_count"],
                    "days_since_snapshot": stage_info["days_since_snapshot"],
                },
                "decisions": [
                    {
                        "path": str(d["path"]),
                        "decided_at": str(d["frontmatter"].get("decided_at")) if d["frontmatter"].get("decided_at") else None,
                        "status": d["frontmatter"].get("status"),
                        "title": d["path"].stem,
                    }
                    for d in decisions
                ],
                "queue": queue_summary,
                "supplementary_audits": supplementary,
                "envelope_warnings": envelope_warns,
                "authorization_warnings": authorization_warns,
                "post_merge_regression_unfinished": regression_unfinished,
                "governance_docs": [
                    {
                        "name": d["name"],
                        "status": d["status"],
                        "jurisdiction": d["jurisdiction"],
                        "conflicts": d["conflicts"],
                    }
                    for d in governance_docs
                ],
                "freshness": {
                    "cards_since_snapshot": cards_since_snapshot,
                    "days_since_snapshot": stage_info["days_since_snapshot"],
                },
                "unreadable": unreadable,
            }
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            # Text 输出
            print("=" * 80)
            print("Lybra Brief — 冷启动简报 (算出来, 不写出来)")
            print("=" * 80)
            print()
            
            # 1. 阶段坐标
            print("【1. 阶段坐标】")
            if stage_info["latest_snapshot"]:
                print(f"  当前阶段: {stage_info['stage_name'] or 'N/A'}")
                print(f"  快照日期: {stage_info['snapshot_date'] or 'N/A'}")
                print(f"  快照文件: {stage_info['latest_snapshot'].name}")
                if stage_info["days_since_snapshot"] is not None:
                    print(f"  距今: {stage_info['days_since_snapshot']} 天")
            else:
                print("  ⚠️  无阶段快照 (stage_archive/ 为空)")
            print()
            
            # 2. 增量真相
            print(f"【２. 增量真相】(decision_log, 自快照后 active 条目)")
            if decisions:
                print(f"  共 {len(decisions)} 条:")
                for d in decisions[:20]:  # 最多显示 20 条
                    decided_at_raw = d["frontmatter"].get("decided_at", "")
                    # decided_at 可能是字符串或 datetime 对象
                    if isinstance(decided_at_raw, str):
                        decided_at = decided_at_raw[:10]  # YYYY-MM-DD
                    else:
                        decided_at = str(decided_at_raw)[:10] if decided_at_raw else ""
                    title = d["path"].stem
                    print(f"    - [{decided_at}] {title}")
                if len(decisions) > 20:
                    print(f"    ... 还有 {len(decisions) - 20} 条 (使用 --json 查看全部)")
            else:
                print("  (无)")
            print()
            
            # 3. 队列状态
            print("【3. 当前在跑什么】" + (f"(lane {lane_filter_label(lane)})" if lane else ""))  # AIPOS-F139: 集合显示
            for state in _queue_dir_states():  # AIPOS-F104 件②: 队列目录唯一投影(原写死含恒为 0 的 returned 行、漏 withdrawn)
                print(f"  {state + ':':<10} {queue_summary.get(state, 0)}")
            
            if queue_summary["in_flight"]:
                print()
                print("  在途卡缺环 (claimed 但缺记录):")
                for card in queue_summary["in_flight"][:10]:
                    missing_str = ", ".join(card["missing"])
                    print(f"    - {card['task_id']}: 缺 {missing_str}")
                if len(queue_summary["in_flight"]) > 10:
                    print(f"    ... 还有 {len(queue_summary['in_flight']) - 10} 张")
            if not lane:
                # AIPOS-F133 件②: 不带 --lane 时按 lane 分组(总顾问/Owner 一眼看各子项目)
                print()
                print("  按 lane:")
                for name, part in queue_summary.get("lanes", {}).items():
                    counts = " ".join(f"{state}={part.get(state, 0)}" for state in _queue_dir_states())
                    gap = f"  在途缺环 {len(part['in_flight'])}" if part["in_flight"] else ""
                    print(f"    - {name}: {counts}{gap}")
            for line in queue_summary.get("lane_errors", [])[:10]:
                print(f"  lane 不可解析: {line}")
            for line in render_visible_summary(queue_summary):  # AIPOS-F141: 可见卡汇总行(四视图同一渲染)
                print(f"  {line}")
            if supplementary:  # AIPOS-F162 件②
                print()
                print("  补充审计链路(已结案卡):")
                for row in supplementary:
                    print(f"    - {row['line']}")
            for row in envelope_warns:  # AIPOS-F166 件②: 每个达阈值的有效信封一行(含续签命令)
                print(f"  {row['line']}")
            for row in authorization_warns:  # AIPOS-F232 件③: 每份有告知的项目授权一行(含扩大授权命令)
                print(f"  {row['line']}")
            for row in regression_unfinished:  # AIPOS-F166 件③
                print(f"  {row['line']}")
            print()
            
            # 4. 契约文档
            print("【4. Active 契约清单】")
            if governance_docs:
                for doc in governance_docs:
                    conflict_str = ""
                    if doc["conflicts"]:
                        conflict_str = f" ⚠️  辖域冲突: {', '.join(doc['conflicts'])}"
                    print(f"  - {doc['name']}{conflict_str}")
            else:
                print("  (无)")
            print()
            
            # 5. 新鲜度
            print("【5. 新鲜度自曝】")
            if stage_info["days_since_snapshot"] is not None:
                print(f"  距上次快照: {stage_info['days_since_snapshot']} 天")
                print(f"  快照后完成: {cards_since_snapshot} 张卡")
                
                if cards_since_snapshot > 10 or stage_info["days_since_snapshot"] > 14:
                    print("  💡 建议: 运行 `lybra governance add stage` 出新快照")
            else:
                print("  ⚠️  无快照基线, 无法评估新鲜度")
            print()

            if unreadable:
                print(f"【6. 读不出的文件】(共 {len(unreadable)} 份, 上文统计未计入)")
                for line in unreadable:
                    print(f"  - {line}")
                print()

            # AIPOS-F167 件③: 末尾「Lybra 未读更新」(四出口同一渲染; 归属视角实例 / 缺省治理根 .lybra/role 实例; 无未读 = 不显示)
            from tools.aipos_cli.advisor_updates_cli import advisor_banner_lines

            update_banner = advisor_banner_lines(workspace_root, actor)
            for line in update_banner:
                print(line)
            if update_banner:
                print()
            
            print("=" * 80)
        
        return 0
        
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1
