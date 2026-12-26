"""AIPOS-F325 item 3: Unified post-hoc audit log CLI (lybra audit log).

Pure read-only aggregation of governance records (returns / audit_verdicts /
finalizations / closures / events / handoffs) grouped by task, sorted by
latest activity descending. Supports --task-id / --since / --with-warnings /
--limit / --json filters. Zero writes.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tools.aipos_cli.record_writer import record_dir


# Record subdirectories to scan (under 5_tasks/records/)
_RECORD_KINDS = ("returns", "audit_verdicts", "finalizations", "closures", "events", "handoffs", "auto_checks", "spot_checks")


def _records_root(workspace_root: Path) -> Path:
    """Locate 5_tasks/records/ under the governance root via record_writer.records_root."""
    from tools.aipos_cli.record_writer import records_root as _records_root_fn
    return Path(workspace_root) / _records_root_fn()


def _parse_frontmatter_safe(path: Path) -> dict[str, Any]:
    """Best-effort frontmatter parse; returns {} on failure."""
    try:
        from tools.aipos_cli.frontmatter import read_markdown_frontmatter
        fm, _body, _errors, _has_block = read_markdown_frontmatter(path)
        return fm if isinstance(fm, dict) else {}
    except Exception:
        return {}


def _scan_record_files(workspace_root: Path, kind: str) -> list[dict[str, Any]]:
    """Scan all .md files under the declared record directory for kind and extract frontmatter + path."""
    kind_dir = record_dir(workspace_root, kind)
    if not kind_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for task_dir in sorted(kind_dir.iterdir()):
        if not task_dir.is_dir():
            continue
        for md_file in sorted(task_dir.glob("*.md")):
            fm = _parse_frontmatter_safe(md_file)
            if not fm:
                continue
            entries.append({
                "kind": kind,
                "task_id": str(fm.get("task_id") or task_dir.name),
                "path": str(md_file),
                "frontmatter": fm,
            })
    return entries


def _extract_timestamp(fm: dict[str, Any]) -> str:
    """Extract the most relevant timestamp from frontmatter for sorting."""
    for key in ("returned_at", "verdict_at", "finalized_at", "closed_at", "recorded_at",
                "created_at", "dispatched_at", "timestamp"):
        val = fm.get(key)
        if val and isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_warnings(fm: dict[str, Any]) -> list[str]:
    """Extract gate_warnings or warning-like fields from frontmatter."""
    warnings: list[str] = []
    gw = fm.get("gate_warnings")
    if isinstance(gw, list):
        warnings.extend(str(w) for w in gw if w)
    elif isinstance(gw, str) and gw.strip():
        warnings.append(gw.strip())
    # Also check notes for warning indicators
    notes = fm.get("notes")
    if isinstance(notes, list):
        for n in notes:
            ns = str(n)
            if "warning" in ns.lower() or "gate_warning" in ns.lower():
                warnings.append(ns)
    return warnings


def _extract_gate_profile(fm: dict[str, Any]) -> str:
    """Extract gate_profile from frontmatter if present."""
    gp = fm.get("gate_profile")
    if isinstance(gp, dict):
        return str(gp.get("mode") or "")
    if isinstance(gp, str):
        return gp
    return ""


def aggregate_audit_log(
    workspace_root: Path,
    *,
    task_id: str | None = None,
    since: str | None = None,
    with_warnings: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """AIPOS-F325: Aggregate audit records into a unified log. Pure read-only.

    Returns list of {task_id, records: [{kind, path, timestamp, commit_sha, verdict,
    gate_profile, warnings, ...}], latest_activity, has_warnings} sorted by
    latest_activity descending, limited to `limit` entries.
    """
    workspace_root = Path(workspace_root)
    records_root = _records_root(workspace_root)
    if not records_root.is_dir():
        return []

    # Collect all records
    all_entries: list[dict[str, Any]] = []
    for kind in _RECORD_KINDS:
        all_entries.extend(_scan_record_files(workspace_root, kind))

    # Filter by task_id
    if task_id:
        all_entries = [e for e in all_entries if e["task_id"] == task_id]

    # Filter by since date
    if since:
        since_dt = since.strip()
        filtered = []
        for e in all_entries:
            ts = _extract_timestamp(e["frontmatter"])
            if ts and ts >= since_dt:
                filtered.append(e)
            elif not ts:
                # Include entries without timestamps if since filter is active
                # (conservative: include them)
                filtered.append(e)
        all_entries = filtered

    # Group by task_id
    by_task: dict[str, list[dict[str, Any]]] = {}
    for entry in all_entries:
        tid = entry["task_id"]
        by_task.setdefault(tid, []).append(entry)

    # Build per-task summary
    results: list[dict[str, Any]] = []
    for tid, entries in by_task.items():
        warnings: list[str] = []
        record_summaries: list[dict[str, Any]] = []
        latest = ""
        for e in entries:
            fm = e["frontmatter"]
            ts = _extract_timestamp(fm)
            if ts > latest:
                latest = ts
            w = _extract_warnings(fm)
            warnings.extend(w)
            record_summaries.append({
                "kind": e["kind"],
                "path": e["path"],
                "timestamp": ts,
                "commit_sha": str(fm.get("commit_sha") or ""),
                "verdict": str(fm.get("verdict") or fm.get("basis") or fm.get("outcome") or ""),
                "gate_profile": _extract_gate_profile(fm),
                "warnings": w,
            })
        # Sort records within task by timestamp descending
        record_summaries.sort(key=lambda r: r["timestamp"], reverse=True)
        has_warnings = bool(warnings)
        if with_warnings and not has_warnings:
            continue
        results.append({
            "task_id": tid,
            "latest_activity": latest,
            "has_warnings": has_warnings,
            "warnings": warnings,
            "records": record_summaries,
        })

    # Sort by latest activity descending
    results.sort(key=lambda r: r["latest_activity"], reverse=True)

    # Apply limit
    return results[:limit]


def render_audit_log_text(entries: list[dict[str, Any]], *, workspace_root: Path) -> str:
    """Render audit log entries as human-readable text."""
    if not entries:
        return "No audit records found."
    lines: list[str] = []
    for entry in entries:
        tid = entry["task_id"]
        latest = entry["latest_activity"] or "unknown"
        warning_mark = " [WARNINGS]" if entry["has_warnings"] else ""
        lines.append(f"=== {tid} (latest: {latest}){warning_mark} ===")
        if entry["warnings"]:
            for w in entry["warnings"]:
                lines.append(f"  WARNING: {w}")
        for rec in entry["records"]:
            kind = rec["kind"]
            ts = rec["timestamp"] or "?"
            verdict = rec["verdict"] or "-"
            sha = rec["commit_sha"][:12] if rec["commit_sha"] else "-"
            gp = rec["gate_profile"] or "-"
            line = f"  [{kind}] {ts}  verdict={verdict}  commit={sha}  gate_profile={gp}"
            lines.append(line)
            if rec["warnings"]:
                for w in rec["warnings"]:
                    lines.append(f"    warning: {w}")
            lines.append(f"    path: {rec['path']}")
        lines.append("")
    return "\n".join(lines)


def render_audit_log_json(entries: list[dict[str, Any]]) -> str:
    """Render audit log entries as JSON."""
    return json.dumps(entries, indent=2, ensure_ascii=False)
