"""AIPOS-F318 — 跨顾问结构化交接回执协议(`lybra handoff write/list/ack`)。

一句话: 顾问间遇阻或解阻时, 经本模块把升级 / 解阻 / 跨机证据 / 授权变更写成 append-only 治理仓记录,
`lybra next` 自动透出未签收回执, Owner 只需说「已解决 / 继续」即可自动读回执核验并续跑。

写入路径: <governance_root>/5_tasks/records/handoffs/<task_id>/handoff_<task_id>_<YYYYMMDD_HHMMSS>_<8位hex>.md
签收路径: <governance_root>/5_tasks/records/handoffs/<task_id>/ack_<handoff_id>_<YYYYMMDD_HHMMSS>.md

安全:
- 所有文本与 evidence JSON 过既有 credential_guard 凭据守卫, 含凭据/token 样式一律 fail-closed 拒收零写入
- 校验 task_id / kind / to_role / from_actor / summary 非空且合法, 非法值 fail-closed 拒收零写入
- 缺省 --dry-run 零写入预演, 显式 --confirm 才落盘
- ack 对同一 handoff_id 幂等(已签收再签返回 ok=True, already_acked=True, 不报错不重复写入)
- 不存在的 handoff_id fail-closed 拒收 HANDOFF_NOT_FOUND

项目无关: 经 --workspace-root 或 --home-root 自动发现任意项目, 零项目名硬编码。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tools.aipos_cli.clock import iso_z, utc_now, file_slug

# ---------------------------------------------------------------------------
# 声明读取口(verbs.schema handoff 节, 唯一读取)
# ---------------------------------------------------------------------------

_VALID_KINDS: tuple[str, ...] | None = None
_VALID_TO_ROLES: tuple[str, ...] | None = None


def _handoff_declaration() -> dict[str, Any]:
    """verbs.schema.json verbs.lybra_handoff 节(唯一读取口)。缺 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    schema = load_schema("verbs", code_repo_schema_root())
    verbs = schema.get("verbs", {}) if isinstance(schema, dict) else {}
    decl = verbs.get("lybra_handoff") if isinstance(verbs, dict) else None
    if not isinstance(decl, dict):
        raise SchemaLoadError("verbs.schema.json lybra_handoff 未声明(AIPOS-F318)")
    return decl


def valid_kinds() -> list[str]:
    """kind 枚举值(声明 verbs.schema lybra_handoff.kinds)。"""
    global _VALID_KINDS
    if _VALID_KINDS is None:
        decl = _handoff_declaration()
        kinds = decl.get("kinds")
        if not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) and k for k in kinds):
            from tools.schema_loader import SchemaLoadError
            raise SchemaLoadError("verbs.schema.json lybra_handoff.kinds 未声明齐")
        _VALID_KINDS = tuple(kinds)
    return list(_VALID_KINDS)


def valid_to_roles() -> list[str]:
    """to_role 枚举值(声明 verbs.schema lybra_handoff.to_roles)。"""
    global _VALID_TO_ROLES
    if _VALID_TO_ROLES is None:
        decl = _handoff_declaration()
        roles = decl.get("to_roles")
        if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r for r in roles):
            from tools.schema_loader import SchemaLoadError
            raise SchemaLoadError("verbs.schema.json lybra_handoff.to_roles 未声明齐")
        _VALID_TO_ROLES = tuple(roles)
    return list(_VALID_TO_ROLES)


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------

def _handoffs_root(governance_root: Path) -> Path:
    """交接记录根目录: 经 record_writer.record_dir 解析(AIPOS-F109 件①)"""
    from tools.aipos_cli.record_writer import record_dir
    return record_dir(governance_root, "handoffs")


def _task_handoffs_dir(governance_root: Path, task_id: str) -> Path:
    """单卡交接记录目录: <governance_root>/5_tasks/records/handoffs/<task_id>/"""
    return _handoffs_root(governance_root) / task_id


def _generate_handoff_id(task_id: str, moment: datetime) -> str:
    """生成交接 ID: handoff_<task_id>_<YYYYMMDD_HHMMSS>_<8位hex>"""
    slug = file_slug("compact", moment)
    # 8 位 hex = 时间戳 + task_id 的 sha256 前 8 位(确保唯一)
    hash_input = f"{task_id}:{iso_z(moment)}:{os.getpid()}"
    hex_suffix = hashlib.sha256(hash_input.encode()).hexdigest()[:8]
    return f"handoff_{task_id}_{slug}_{hex_suffix}"


# ---------------------------------------------------------------------------
# 凭据守卫(复用既有 credential_guard)
# ---------------------------------------------------------------------------

def _check_credentials(text: str) -> list[dict[str, Any]]:
    """文本过凭据守卫(credential_guard 唯一判定)。命中 = 返回非空列表(调用方 fail-closed 拒收零写入)。"""
    from tools.aipos_cli.credential_guard import credential_guard_declaration, credential_hits

    decl = credential_guard_declaration()
    if decl is None:
        return []
    return credential_hits(text, decl)


def _guard_text(text: str, *, field: str) -> None:
    """单段文本凭据守卫: 命中 = ValueError(HANDOFF_CREDENTIAL_DETECTED, fail-closed 零写入)。"""
    hits = _check_credentials(text)
    if hits:
        kinds = ", ".join(sorted({h["kind"] for h in hits}))
        raise ValueError(f"HANDOFF_CREDENTIAL_DETECTED: {field} 含明文凭据({kinds}), fail-closed 拒收零写入")


def _guard_evidence(evidence: dict[str, Any] | None) -> None:
    """evidence JSON 序列化后过凭据守卫。"""
    if not evidence:
        return
    text = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    _guard_text(text, field="evidence")


# ---------------------------------------------------------------------------
# write: 写交接记录
# ---------------------------------------------------------------------------

def write_handoff(
    governance_root: Path,
    *,
    task_id: str,
    kind: str,
    from_actor: str,
    to_role: str,
    summary: str,
    evidence: dict[str, Any] | None = None,
    next_action: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """写一条交接记录(append-only)。

    返回:
    {
        "ok": bool,
        "dry_run": bool,
        "handoff_id": str,
        "path": str | None,
        "preview": str | None,  # dry_run 时给预览
    }
    """
    # 校验
    _validate_write_params(task_id=task_id, kind=kind, from_actor=from_actor, to_role=to_role, summary=summary)
    # 凭据守卫
    _guard_text(summary, field="summary")
    _guard_text(from_actor, field="from_actor")
    _guard_evidence(evidence)
    if next_action:
        _guard_text(next_action, field="next_action")

    governance_root = Path(governance_root)
    now = utc_now()
    handoff_id = _generate_handoff_id(task_id, now)
    target_dir = _task_handoffs_dir(governance_root, task_id)
    filename = f"{handoff_id}.md"
    target_path = target_dir / filename

    # 构造 frontmatter
    metadata: dict[str, Any] = {
        "record_type": "handoff",
        "handoff_id": handoff_id,
        "task_id": task_id,
        "kind": kind,
        "from_actor": from_actor,
        "to_role": to_role,
        "summary": summary,
        "created_at": iso_z(now),
    }
    if evidence:
        metadata["evidence"] = evidence
    if next_action:
        metadata["next_action"] = next_action

    from tools.aipos_cli.record_writer import render_markdown
    body = f"# Handoff: {kind}\n\n{summary}\n"
    if next_action:
        body += f"\n**Next action**: {next_action}\n"
    content = render_markdown(metadata, body)

    if not confirm:
        return {
            "ok": True,
            "dry_run": True,
            "handoff_id": handoff_id,
            "path": None,
            "preview": content,
        }

    # --confirm: 落盘
    # AIPOS-F322 件①: Schema-on-Write B④——写盘前强制校验 record_type
    from tools.aipos_cli.record_writer import validate_record_b4_on_write
    validate_record_b4_on_write(content, record_id=handoff_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path.write_text(content, encoding="utf-8")
    return {
        "ok": True,
        "dry_run": False,
        "handoff_id": handoff_id,
        "path": str(target_path),
        "preview": None,
    }


def _validate_write_params(
    *,
    task_id: str,
    kind: str,
    from_actor: str,
    to_role: str,
    summary: str,
) -> None:
    """校验 write 参数(fail-closed: 非法值 = ValueError 拒收零写入)。"""
    if not task_id or not str(task_id).strip():
        raise ValueError("HANDOFF_INVALID: task_id 不可为空")
    if not kind or str(kind) not in valid_kinds():
        raise ValueError(f"HANDOFF_INVALID: kind 须为 {valid_kinds()} 之一, 得到 {kind!r}")
    if not from_actor or not str(from_actor).strip():
        raise ValueError("HANDOFF_INVALID: from_actor 不可为空")
    if not to_role or str(to_role) not in valid_to_roles():
        raise ValueError(f"HANDOFF_INVALID: to_role 须为 {valid_to_roles()} 之一, 得到 {to_role!r}")
    if not summary or not str(summary).strip():
        raise ValueError("HANDOFF_INVALID: summary 不可为空")


# ---------------------------------------------------------------------------
# list: 列出交接记录
# ---------------------------------------------------------------------------

def _parse_handoff_file(path: Path) -> dict[str, Any] | None:
    """解析单个交接记录文件。解析失败 = None(不报错, 跳过)。"""
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, _body, _warnings = parse_markdown_frontmatter(text)
    if not meta or not isinstance(meta.get("handoff_id"), str):
        return None
    return {**meta, "_path": str(path)}


def _parse_ack_file(path: Path) -> dict[str, Any] | None:
    """解析单个签收记录文件。解析失败 = None。"""
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, _body, _warnings = parse_markdown_frontmatter(text)
    if not meta or not isinstance(meta.get("handoff_id"), str):
        return None
    return {**meta, "_path": str(path)}


def _acked_handoff_ids(governance_root: Path, task_id: str) -> set[str]:
    """已签收的 handoff_id 集合(扫描 <task_id>/ack_*.md)。"""
    task_dir = _task_handoffs_dir(governance_root, task_id)
    if not task_dir.is_dir():
        return set()
    acked: set[str] = set()
    for ack_path in sorted(task_dir.glob("ack_*.md")):
        ack = _parse_ack_file(ack_path)
        if ack and ack.get("handoff_id"):
            acked.add(str(ack["handoff_id"]))
    return acked


def list_handoffs(
    governance_root: Path,
    *,
    task_id: str | None = None,
    to_role: str | None = None,
    pending_only: bool = False,
    home_root: Path | None = None,
) -> list[dict[str, Any]]:
    """列出交接记录。

    - task_id: 只列该卡的交接
    - to_role: 只列目标角色为该值的交接
    - pending_only: 只列未签收的交接
    - home_root: 跨项目聚合(扫描 home_root 下所有已注册项目的 handoffs)
    """
    governance_root = Path(governance_root)

    if home_root is not None:
        return _list_cross_project(home_root=Path(home_root), to_role=to_role, pending_only=pending_only)

    if task_id:
        return _list_single_task(governance_root, task_id=task_id, to_role=to_role, pending_only=pending_only)

    # 无 task_id: 列所有交接
    handoffs_root = _handoffs_root(governance_root)
    if not handoffs_root.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for task_dir in sorted(handoffs_root.iterdir()):
        if not task_dir.is_dir():
            continue
        tid = task_dir.name
        results.extend(_list_single_task(governance_root, task_id=tid, to_role=to_role, pending_only=pending_only))
    return results


def _list_single_task(
    governance_root: Path,
    *,
    task_id: str,
    to_role: str | None = None,
    pending_only: bool = False,
) -> list[dict[str, Any]]:
    """单卡交接列表。"""
    task_dir = _task_handoffs_dir(governance_root, task_id)
    if not task_dir.is_dir():
        return []
    acked = _acked_handoff_ids(governance_root, task_id) if pending_only else set()
    results: list[dict[str, Any]] = []
    for path in sorted(task_dir.glob("handoff_*.md")):
        record = _parse_handoff_file(path)
        if record is None:
            continue
        if to_role and str(record.get("to_role") or "") != to_role:
            continue
        hid = str(record.get("handoff_id") or "")
        if pending_only and hid in acked:
            continue
        # 清理内部字段
        clean = {k: v for k, v in record.items() if not k.startswith("_")}
        clean["acked"] = hid in acked if acked else None
        results.append(clean)
    return results


def _list_cross_project(
    *,
    home_root: Path,
    to_role: str | None = None,
    pending_only: bool = False,
) -> list[dict[str, Any]]:
    """跨项目聚合交接列表(扫描 home_root 下所有已注册项目)。"""
    results: list[dict[str, Any]] = []
    # 扫描 home_root 下的项目(每个含 project.json 的子目录)
    for project_dir in sorted(home_root.iterdir()):
        if not project_dir.is_dir():
            continue
        project_json = project_dir / "project.json"
        if not project_json.is_file():
            continue
        # 这是一个治理根
        handoffs_root = _handoffs_root(project_dir)
        if not handoffs_root.is_dir():
            continue
        for task_dir in sorted(handoffs_root.iterdir()):
            if not task_dir.is_dir():
                continue
            tid = task_dir.name
            items = _list_single_task(project_dir, task_id=tid, to_role=to_role, pending_only=pending_only)
            for item in items:
                item["project"] = project_dir.name
                item["governance_root"] = str(project_dir)
            results.extend(items)
    return results


# ---------------------------------------------------------------------------
# ack: 签收交接记录
# ---------------------------------------------------------------------------

def ack_handoff(
    governance_root: Path,
    *,
    handoff_id: str,
    actor: str,
    note: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """签收一条交接记录(append-only 独立签收记录)。

    幂等: 已签收再签返回 ok=True, already_acked=True, 不报错不重复写入。
    不存在的 handoff_id fail-closed 拒收 HANDOFF_NOT_FOUND。
    """
    if not handoff_id or not str(handoff_id).strip():
        raise ValueError("HANDOFF_INVALID: handoff_id 不可为空")
    if not actor or not str(actor).strip():
        raise ValueError("HANDOFF_INVALID: actor 不可为空")
    # 凭据守卫
    _guard_text(actor, field="actor")
    if note:
        _guard_text(note, field="note")

    governance_root = Path(governance_root)
    # 找到 handoff_id 对应的交接记录
    handoff_record = _find_handoff(governance_root, handoff_id)
    if handoff_record is None:
        raise ValueError(f"HANDOFF_NOT_FOUND: handoff_id {handoff_id!r} 不存在")

    task_id = str(handoff_record.get("task_id") or "")
    task_dir = _task_handoffs_dir(governance_root, task_id)

    # 检查是否已签收(幂等)
    acked = _acked_handoff_ids(governance_root, task_id)
    if handoff_id in acked:
        return {"ok": True, "already_acked": True, "dry_run": not confirm, "handoff_id": handoff_id, "path": None}

    now = utc_now()
    slug = file_slug("compact", now)
    ack_filename = f"ack_{handoff_id}_{slug}.md"
    ack_path = task_dir / ack_filename

    metadata: dict[str, Any] = {
        "record_type": "handoff_ack",
        "handoff_id": handoff_id,
        "task_id": task_id,
        "acked_by": actor,
        "acked_at": iso_z(now),
    }
    if note:
        metadata["note"] = note

    from tools.aipos_cli.record_writer import render_markdown
    body = f"# Ack: {handoff_id}\n\nAcked by {actor} at {iso_z(now)}\n"
    if note:
        body += f"\n**Note**: {note}\n"
    content = render_markdown(metadata, body)

    if not confirm:
        return {"ok": True, "already_acked": False, "dry_run": True, "handoff_id": handoff_id, "path": None, "preview": content}

    # --confirm: 落盘
    # AIPOS-F322 件①: Schema-on-Write B④——写盘前强制校验 record_type
    from tools.aipos_cli.record_writer import validate_record_b4_on_write
    validate_record_b4_on_write(content, record_id=handoff_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    ack_path.write_text(content, encoding="utf-8")
    return {"ok": True, "already_acked": False, "dry_run": False, "handoff_id": handoff_id, "path": str(ack_path)}


def _find_handoff(governance_root: Path, handoff_id: str) -> dict[str, Any] | None:
    """按 handoff_id 查找交接记录(扫描所有 task 目录)。"""
    handoffs_root = _handoffs_root(governance_root)
    if not handoffs_root.is_dir():
        return None
    for task_dir in sorted(handoffs_root.iterdir()):
        if not task_dir.is_dir():
            continue
        target = task_dir / f"{handoff_id}.md"
        if target.is_file():
            return _parse_handoff_file(target)
    return None


# ---------------------------------------------------------------------------
# pending_handoffs: 供 next_resolver 使用
# ---------------------------------------------------------------------------

def pending_handoffs_for_task(governance_root: Path, task_id: str) -> list[dict[str, Any]]:
    """返回该卡所有未签收交接回执的关键字段(按时间升序)。

    返回字段: handoff_id, kind, from_actor, to_role, summary, evidence, next_action, created_at
    无未签收时返回 []。
    """
    items = _list_single_task(governance_root, task_id=task_id, pending_only=True)
    result: list[dict[str, Any]] = []
    for item in items:
        result.append({
            "handoff_id": item.get("handoff_id", ""),
            "kind": item.get("kind", ""),
            "from_actor": item.get("from_actor", ""),
            "to_role": item.get("to_role", ""),
            "summary": item.get("summary", ""),
            "evidence": item.get("evidence"),
            "next_action": item.get("next_action"),
            "created_at": item.get("created_at", ""),
        })
    return result


# ---------------------------------------------------------------------------
# i18n: 双语文案
# ---------------------------------------------------------------------------

_HANDOFF_TEXTS: dict[str, dict[str, str]] = {
    "zh": {
        "write_title": "交接记录",
        "write_dry_run": "预演(零写入; 加 --confirm 落盘)",
        "write_done": "已写入",
        "write_handoff_id": "交接 ID",
        "write_path": "路径",
        "list_title": "交接记录列表",
        "list_empty": "无交接记录",
        "list_count": "共 {count} 条",
        "ack_title": "签收",
        "ack_done": "已签收",
        "ack_already": "已签收(幂等)",
        "ack_dry_run": "预演(零写入; 加 --confirm 落盘)",
        "error_not_found": "交接记录不存在",
        "error_credential": "含明文凭据, 拒收零写入",
    },
    "en": {
        "write_title": "Handoff record",
        "write_dry_run": "Dry run (zero writes; add --confirm to persist)",
        "write_done": "Written",
        "write_handoff_id": "Handoff ID",
        "write_path": "Path",
        "list_title": "Handoff records",
        "list_empty": "No handoff records",
        "list_count": "{count} record(s)",
        "ack_title": "Acknowledgment",
        "ack_done": "Acknowledged",
        "ack_already": "Already acknowledged (idempotent)",
        "ack_dry_run": "Dry run (zero writes; add --confirm to persist)",
        "error_not_found": "Handoff record not found",
        "error_credential": "Contains plaintext credentials, rejected with zero writes",
    },
}


def _text(key: str, lang: str) -> str:
    """取一种语言的文案。"""
    table = _HANDOFF_TEXTS.get(lang, _HANDOFF_TEXTS["zh"])
    return str(table.get(key, key))
