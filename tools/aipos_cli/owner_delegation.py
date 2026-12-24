"""AIPOS-F303 (P3-1, P0-B): Formal lybra-advisor role & Owner graded delegation engine.

Single source of truth for:
- Declarative Owner delegation archive (<home_root>/_lybra/delegations/<delegation_id>/r<NNNN>.md, append-only)
- Tier3 one-time challenge archive (<home_root>/_lybra/challenges/<challenge_id>.md)
- Deterministic delegation verification (check_delegated_op): fail-closed, Tier1/2 vs Tier3
- Offline immediate local revocation (revoke_delegation): zero gate/network dependency
- Owner-only challenge confirmation (confirm_challenge): never confirmable by lybra-advisor

All declarations read from schema/verbs.schema.json (verbs.lybra_owner_delegation)
and schema/config.schema.json (governance_structure.paths.owner_delegations_root / owner_challenges_root).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tools.aipos_cli.clock import iso_z, utc_now
from tools.aipos_cli.credential_guard import credential_guard_declaration, credential_hits
from tools.aipos_cli.frontmatter import parse_markdown_frontmatter
from tools.aipos_cli.record_writer import render_markdown
from tools.aipos_cli.workspace_config import resolve_home_root
from tools.schema_loader import SchemaLoadError, load_schema

DELEGATION_TRACE_FIELDS = ("delegate_actor", "owner_intent_ref", "delegation_id")
_DELEGATION_BASE_KEYS = frozenset(
    {
        "record_type", "delegation_id", "revision", "status", "delegate_instance", "delegate_role", "projects", "allowed_ops",
        "issued_by", "issued_at", "expires_at", "owner_intent_ref", "revoked_at", "revocation_reason", "supersedes_revision",
        "confirmed_challenge_id",
    }
)
_DELEGATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,95}$")
_REVISION_FILE_RE = re.compile(r"^r(\d{4})\.md$")


def delegation_declaration() -> dict[str, Any]:
    """Read verbs.schema.json verbs.lybra_owner_delegation (fail-closed)."""
    verbs = load_schema("verbs").get("verbs") or {}
    decl = verbs.get("lybra_owner_delegation")
    if not isinstance(decl, dict):
        raise SchemaLoadError("verbs.schema.json missing verbs.lybra_owner_delegation")
    return decl


def _home_base(home_root: str | Path | None = None) -> Path:
    return Path(home_root).expanduser().resolve() if home_root is not None else resolve_home_root().expanduser().resolve()


def _platform_path(key: str, home_root: str | Path | None = None) -> Path:
    cfg = load_schema("config")
    paths = (cfg.get("governance_structure") or {}).get("paths") or {}
    entry = paths.get(key)
    if not isinstance(entry, dict) or not str(entry.get("path") or "").strip():
        raise SchemaLoadError(f"config.schema.json missing governance_structure.paths.{key}")
    rel = str(entry["path"]).strip().lstrip("/")
    return _home_base(home_root) / rel


def delegations_root(home_root: str | Path | None = None) -> Path:
    return _platform_path("owner_delegations_root", home_root)


def challenges_root(home_root: str | Path | None = None) -> Path:
    return _platform_path("owner_challenges_root", home_root)


def delegation_text(key: str, *, lang: str = "zh", **kwargs: Any) -> str:
    decl = delegation_declaration()
    texts = decl.get("texts") or {}
    lang_key = "en" if str(lang or "").strip().lower().startswith("en") else "zh"
    table = texts.get(lang_key) or texts.get("zh") or {}
    template = str(table.get(key) or key)
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError):
        return template


def _parse_iso(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _now(now: datetime | None = None) -> datetime:
    dt = now if now is not None else utc_now()
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _check_credential_guard(fields: dict[str, Any], *, lang: str = "zh") -> dict[str, Any] | None:
    decl = credential_guard_declaration()
    if not decl:
        return None
    for field_name, val in fields.items():
        if val is None:
            continue
        text = str(val)
        if not text.strip():
            continue
        hits = credential_hits(text, decl)
        if hits:
            return {
                "ok": False,
                "allowed": False,
                "code": "CREDENTIAL_LEAK_REFUSED",
                "field": field_name,
                "message": delegation_text("CREDENTIAL_LEAK_REFUSED", lang=lang, field=field_name),
            }
    return None


def is_owner_credential(
    *,
    role: str | None = None,
    capability: dict[str, Any] | None = None,
) -> bool:
    """Return True ONLY for the owner role class (never lybra-advisor or any other role)."""
    owner_cls = str(delegation_declaration().get("owner_role_class") or "owner")
    if capability is not None:
        cap_role = str(capability.get("role_class") or capability.get("role") or "").strip()
        if cap_role != owner_cls:
            return False
        scopes = capability.get("scopes")
        if isinstance(scopes, (list, tuple, set)):
            return "owner_confirm" in scopes  # 空表 = 注册表未解析到 = 拒(fail-closed)
        return True
    return str(role or "").strip() == owner_cls


def owner_grantable_tier3_ops() -> list[str]:
    """AIPOS-F316 件①: Owner 签发 / 修订委托时可显式写进 allowed_ops 的 Tier3 op 子集(verbs.schema ops.owner_grantable_tier3 单源)。

    当前仅 grant_open_forbidden_zone(Owner 2026-12-18 裁定); 其它 Tier3 op 不可授予。"""
    return [str(o).strip() for o in (((delegation_declaration().get("ops") or {}).get("owner_grantable_tier3")) or []) if str(o).strip()]


def full_project_authority_ops() -> list[str]:
    """AIPOS-F316 件①: `lybra owner delegate issue --full-project-authority` 一键 = ops.tier1_2 ∪ ops.owner_grantable_tier3

    (verbs.schema lybra_owner_delegation.full_project_authority.ops_from; 顺序 = tier1_2 原序后追加可授予 Tier3, 去重)。"""
    ops_decl = delegation_declaration().get("ops") or {}
    out = [str(o).strip() for o in (ops_decl.get("tier1_2") or []) if str(o).strip()]
    for op in owner_grantable_tier3_ops():
        if op not in out:
            out.append(op)
    return out


def _resolve_delegate_class(delegate_instance: str) -> str:
    """Extract role class from delegate instance name or literal role name via custom_roles single source."""
    raw = str(delegate_instance or "").strip()
    if not raw:
        return ""
    decl = delegation_declaration()
    owner_cls = str(decl.get("owner_role_class") or "owner")
    delegate_cls = str(decl.get("delegate_role_class") or "lybra-advisor")
    if raw == owner_cls or raw.startswith(f"{owner_cls}."):
        return owner_cls
    if raw == delegate_cls or raw.startswith(f"{delegate_cls}."):
        return delegate_cls
    from tools.aipos_cli.custom_roles import resolve_instance_role_class

    resolved = resolve_instance_role_class(raw)
    if resolved:
        # AIPOS-F303A: 唯一实现返回 (角色名, 角色类) 元组; 原按 str(元组) 比较使任何实例名都判 DELEGATION_TARGET_ROLE_INVALID
        return str(resolved[1] if isinstance(resolved, tuple) else resolved).strip()
    return ""


def _validate_delegate(delegate_instance: str, *, lang: str = "zh") -> dict[str, Any] | None:
    decl = delegation_declaration()
    owner_cls = str(decl.get("owner_role_class") or "owner")
    delegate_cls = str(decl.get("delegate_role_class") or "lybra-advisor")
    raw = str(delegate_instance or "").strip()
    resolved = _resolve_delegate_class(raw)
    if resolved == owner_cls:
        return {
            "ok": False,
            "allowed": False,
            "code": "SELF_DELEGATION_FORBIDDEN",
            "message": delegation_text("SELF_DELEGATION_FORBIDDEN", lang=lang, delegate=raw or owner_cls),
        }
    if resolved != delegate_cls or not raw:
        return {
            "ok": False,
            "allowed": False,
            "code": "DELEGATION_TARGET_ROLE_INVALID",
            "message": delegation_text("DELEGATION_TARGET_ROLE_INVALID", lang=lang, delegate=raw or "(empty)"),
        }
    return None


# AIPOS-F303A 返工 F-3: 服务端按请求时刻盖的时间戳不进摘要(预演 / 确认后重试各自取 now, 进摘要即把合法重试误拒)
_CHALLENGE_VOLATILE_PARAM_KEYS = frozenset({"active_from", "revised_at"})
# 挑战档 / Owner 确认预演展示的关键参数键(按 op; 未声明的 op 回落紧凑 JSON)。摘要始终绑定完整 payload, 此处只决定展示什么
_CHALLENGE_DISPLAY_KEYS: dict[str, tuple[str, ...]] = {
    "grant_open_forbidden_zone": (
        "zones_open", "hosts", "lanes", "launch_harnesses", "quota_mode", "max_tasks", "expires_at", "action", "authorization_id",
    ),
    "delegation_expand": ("projects", "allowed_ops", "expires_at"),
}


def _strip_volatile_params(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _strip_volatile_params(v) for k, v in obj.items() if str(k) not in _CHALLENGE_VOLATILE_PARAM_KEYS}
    if isinstance(obj, (list, tuple)):
        return [_strip_volatile_params(x) for x in obj]
    return obj


def normalize_challenge_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """规范化完整 payload: 深拷贝成 JSON 纯类型(键序无关) + 剔除服务端时间戳。库侧单一实现, create / verify 同调, 门侧不另写一份。"""
    try:
        plain = json.loads(json.dumps(params or {}, sort_keys=True, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        plain = {}
    return _strip_volatile_params(plain) if isinstance(plain, dict) else {}


def grant_block_of(params: dict[str, Any] | None) -> dict[str, Any]:
    """grant 类 op 的授权块: 门侧形状 {project_authorization: {...}} 或库侧扁平形状, 统一取块本身。"""
    p = dict(params or {})
    block = p.get("project_authorization")
    return dict(block) if isinstance(block, dict) else p


def describe_challenge_params(op: str, params: dict[str, Any] | None) -> str:
    """挑战关键参数的紧凑 JSON(展示用; 非空值才列)。"""
    block = grant_block_of(normalize_challenge_params(params))
    keys = _CHALLENGE_DISPLAY_KEYS.get(str(op or "").strip())
    shown = block if keys is None else {k: block[k] for k in keys if k in block and block[k] not in (None, "", [], {})}
    return json.dumps(shown, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _rec_base_revision(rec: dict[str, Any] | None) -> int | None:
    raw = (rec or {}).get("base_revision")
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def params_digest(
    op: str, project: str, params: dict[str, Any] | None = None, *, base_revision: int | None = None
) -> str:
    """AIPOS-F303A 返工 F-1/F-2/F-3: 摘要 = 规范化完整 payload(含 hosts / lanes / drivers / harnesses / quota_mode 等)+ base_revision。"""
    payload: dict[str, Any] = {
        "op": str(op or "").strip(),
        "project": str(project or "").strip(),
        "params": normalize_challenge_params(params),
    }
    if base_revision is not None:
        payload["base_revision"] = int(base_revision)
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_delegation_revisions(deleg_dir: Path) -> list[dict[str, Any]]:
    if not deleg_dir.is_dir():
        return []
    revs: list[tuple[int, Path]] = []
    for child in deleg_dir.iterdir():
        m = _REVISION_FILE_RE.match(child.name)
        if m and child.is_file():
            revs.append((int(m.group(1)), child))
    revs.sort(key=lambda pair: pair[0])
    records: list[dict[str, Any]] = []
    for rev_num, path in revs:
        fm, _body, warns = parse_markdown_frontmatter(path.read_text(encoding="utf-8"))
        if not isinstance(fm, dict) or not fm:
            if records:  # AIPOS-F330 件⑥: 更新的修订整档读不出(可能正是撤销 / 收窄)→ 标在上一修订上, 判定时不得据它放行
                records[-1]["_unreadable_revision"] = f"{path.name}: {'; '.join(warns) or 'no frontmatter'}"
            continue
        rec = dict(fm)
        rec.setdefault("revision", rev_num)
        rec["_path"] = str(path)
        if warns:  # AIPOS-F330 件⑥: 解析器会丢弃读不出的键(如非法时间戳), 到期判定须知道「缺」是读坏而非空值
            rec["_parse_warnings"] = list(warns)
        records.append(rec)
    return records


def show_delegation(
    home_root: str | Path | None,
    delegation_id: str,
    *,
    include_revisions: bool = True,
) -> dict[str, Any] | None:
    did = str(delegation_id or "").strip()
    if not did or not _DELEGATION_ID_RE.fullmatch(did):
        return None
    revs = _read_delegation_revisions(delegations_root(home_root) / did)
    if not revs:
        return None
    latest = dict(revs[-1])
    if include_revisions:
        latest["revisions"] = revs
    return latest


def list_delegations(
    home_root: str | Path | None = None,
    *,
    delegate_instance: str | None = None,
    status: str | None = None,
    include_revisions: bool = False,
) -> list[dict[str, Any]]:
    root = delegations_root(home_root)
    if not root.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        revs = _read_delegation_revisions(child)
        if not revs:
            continue
        latest = dict(revs[-1])
        if delegate_instance and str(latest.get("delegate_instance") or "") != str(delegate_instance).strip():
            continue
        if status and str(latest.get("status") or "") != str(status).strip():
            continue
        if include_revisions:
            latest["revisions"] = revs
        results.append(latest)
    return results


def _is_widening_delegation(
    existing: dict[str, Any],
    *,
    new_projects: list[str],
    new_ops: list[str],
    new_expires_at: str | None,
) -> bool:
    old_projects = [str(p) for p in (existing.get("projects") or [])]
    old_ops = [str(o) for o in (existing.get("allowed_ops") or [])]
    if "*" not in old_projects:
        if "*" in new_projects or not set(new_projects).issubset(set(old_projects)):
            return True
    if not set(new_ops).issubset(set(old_ops)):
        return True
    old_exp = _parse_iso(existing.get("expires_at"))
    new_exp = _parse_iso(new_expires_at)
    if old_exp is not None and (new_exp is None or new_exp > old_exp):
        return True
    return False


def _render_delegation_md(record: dict[str, Any]) -> str:
    meta = {k: v for k, v in record.items() if not k.startswith("_") and k != "revisions"}
    lines = [
        f"# Owner Delegation `{meta['delegation_id']}` (r{int(meta['revision']):04d})",
        "",
        f"- status: `{meta['status']}`",
        f"- delegate_instance: `{meta['delegate_instance']}`",
        f"- projects: `{', '.join(meta.get('projects') or [])}`",
        f"- allowed_ops: `{', '.join(meta.get('allowed_ops') or [])}`",
        f"- issued_by: `{meta.get('issued_by')}`",
        f"- owner_intent_ref: {meta.get('owner_intent_ref') or ''}",
    ]
    if meta.get("expires_at"):
        lines.append(f"- expires_at: `{meta['expires_at']}`")
    if meta.get("rebound_from"):
        lines.append(f"- rebound_from: `{meta['rebound_from']}`")
    if meta.get("revoked_at"):
        lines.append(f"- revoked_at: `{meta['revoked_at']}`")
    if meta.get("revocation_reason"):
        lines.append(f"- revocation_reason: {meta['revocation_reason']}")
    return render_markdown(meta, "\n".join(lines) + "\n")


def _render_challenge_md(record: dict[str, Any]) -> str:
    meta = {k: v for k, v in record.items() if not k.startswith("_")}
    lines = [
        f"# Owner Tier3 Challenge `{meta['challenge_id']}`",
        "",
        f"- status: `{meta['status']}`",
        f"- op: `{meta['op']}`",
        f"- project: `{meta['project']}`",
        f"- delegate_actor: `{meta['delegate_actor']}`",
    ]
    # AIPOS-F303A 返工 F-1/F-2/F-3: 挑战档展示所属委托 / 基线修订 / 关键参数(Owner 确认前看得见扩的是什么)
    if meta.get("delegation_id"):
        lines.append(f"- delegation_id: `{meta['delegation_id']}`")
    if _rec_base_revision(meta) is not None:
        lines.append(f"- base_revision: `{_rec_base_revision(meta)}`")
    lines.append(f"- params_sha256: `{meta['params_sha256']}`")
    lines.append(f"- params: `{describe_challenge_params(str(meta.get('op') or ''), meta.get('params'))}`")
    lines.append(f"- expires_at: `{meta['expires_at']}`")
    if meta.get("confirmed_by"):
        lines.append(f"- confirmed_by: `{meta['confirmed_by']}`")
    if meta.get("confirmed_at"):
        lines.append(f"- confirmed_at: `{meta['confirmed_at']}`")
    if meta.get("superseded_at"):
        lines.append(f"- superseded_at: `{meta['superseded_at']}`")
    if meta.get("superseded_reason"):
        lines.append(f"- superseded_reason: `{meta['superseded_reason']}`")
    return render_markdown(meta, "\n".join(lines) + "\n")


def create_challenge(
    home_root: str | Path | None,
    *,
    delegate_actor: str,
    op: str,
    project: str,
    params: dict[str, Any] | None = None,
    delegation_id: str | None = None,
    base_revision: int | None = None,
    owner_intent_ref: str | None = None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
    lang: str = "zh",
    reuse_pending: bool = False,
) -> dict[str, Any]:
    """Create a one-time Tier3 challenge bound to delegate, op, project, normalized full params sha256, base revision, and TTL.

    AIPOS-F303A: reuse_pending=True 时, 若同 (delegate, op, project, params 摘要, delegation, base_revision) 的待确认挑战
    仍在有效期内则原样返回(重复预演不再堆叠同义挑战; Owner 确认的仍是同一份参数)。
    AIPOS-F303A 返工 F-1/F-3: 挑战记录绑定 base_revision(消费时当前最新修订须相等)与完整规范化 params(供 Owner 预演展示)。"""
    leak = _check_credential_guard({"owner_intent_ref": owner_intent_ref, "delegate_actor": delegate_actor}, lang=lang)
    if leak is not None:
        return leak
    norm_params = normalize_challenge_params(params)
    # 返工 F-3: 完整 payload 入档供 Owner 预演展示, 同过 credential_guard(命中 = 拒建挑战, 零写入)
    leak = _check_credential_guard({"params": json.dumps(norm_params, sort_keys=True, ensure_ascii=False)}, lang=lang)
    if leak is not None:
        return leak
    base_rev = int(base_revision) if base_revision is not None else None
    decl = delegation_declaration()
    ttl = int(ttl_seconds) if ttl_seconds is not None else int(decl.get("challenge_ttl_seconds") or 3600)  # AIPOS-F316 件③: 缺省 1h(schema 单源)
    if ttl <= 0:
        ttl = int(decl.get("challenge_ttl_seconds") or 3600)
    moment = _now(now).replace(microsecond=0)
    expires_at = iso_z(moment + timedelta(seconds=ttl))
    prefix = str(decl.get("challenge_id_prefix") or "chal_")
    cid = f"{prefix}{secrets.token_hex(6)}"
    digest = params_digest(op, project, norm_params, base_revision=base_rev)
    if reuse_pending:
        for pending in list_challenges(home_root, status="pending", delegate_actor=str(delegate_actor or "").strip()):
            pending_exp = _parse_iso(pending.get("expires_at"))
            if (
                str(pending.get("op") or "") == str(op or "").strip()
                and str(pending.get("project") or "") == str(project or "").strip()
                and str(pending.get("params_sha256") or "") == digest
                and str(pending.get("delegation_id") or "") == str(delegation_id or "").strip()
                and _rec_base_revision(pending) == base_rev
                and pending_exp is not None
                and pending_exp > moment
            ):
                return {
                    "ok": True,
                    "challenge_id": str(pending.get("challenge_id") or ""),
                    "challenge": pending,
                    "path": str(pending.get("_path") or ""),
                    "confirm_command": f"lybra owner confirm {pending.get('challenge_id')}",
                    "reused": True,
                }
    record: dict[str, Any] = {
        "record_type": str(decl.get("challenge_record_type") or "owner_challenge"),
        "challenge_id": cid,
        "status": "pending",
        "delegation_id": str(delegation_id or "").strip() or None,
        "delegate_actor": str(delegate_actor or "").strip(),
        "op": str(op or "").strip(),
        "project": str(project or "").strip(),
        "params_sha256": digest,
        "params": norm_params,
        "base_revision": base_rev,
        "owner_intent_ref": str(owner_intent_ref or "").strip() or None,
        "created_at": iso_z(moment),
        "expires_at": expires_at,
        "confirmed_at": None,
        "confirmed_by": None,
        "consumed_at": None,
    }
    path = challenges_root(home_root) / f"{cid}.md"
    _atomic_write(path, _render_challenge_md(record))
    record["_path"] = str(path)
    return {
        "ok": True,
        "challenge_id": cid,
        "challenge": record,
        "path": str(path),
        "confirm_command": f"lybra owner confirm {cid}",
    }


def _read_challenge(home_root: str | Path | None, challenge_id: str) -> tuple[dict[str, Any] | None, Path | None]:
    cid = str(challenge_id or "").strip()
    if not cid or not _DELEGATION_ID_RE.fullmatch(cid):
        return None, None
    path = challenges_root(home_root) / f"{cid}.md"
    if not path.is_file():
        return None, path
    fm, _body, _warns = parse_markdown_frontmatter(path.read_text(encoding="utf-8"))
    if not isinstance(fm, dict) or not fm:
        return None, path
    rec = dict(fm)
    rec["_path"] = str(path)
    return rec, path


def list_challenges(
    home_root: str | Path | None = None,
    *,
    status: str | None = None,
    delegate_actor: str | None = None,
) -> list[dict[str, Any]]:
    root = challenges_root(home_root)
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_file() or not child.name.endswith(".md"):
            continue
        fm, _body, _warns = parse_markdown_frontmatter(child.read_text(encoding="utf-8"))
        if not isinstance(fm, dict) or not fm:
            continue
        rec = dict(fm)
        rec["_path"] = str(child)
        if status and str(rec.get("status") or "") != str(status).strip():
            continue
        if delegate_actor and str(rec.get("delegate_actor") or "") != str(delegate_actor).strip():
            continue
        out.append(rec)
    return out


def _delegation_revision_record(home_root: str | Path | None, delegation_id: str, revision: int) -> dict[str, Any] | None:
    for rec in _read_delegation_revisions(delegations_root(home_root) / delegation_id):
        if int(rec.get("revision") or 0) == int(revision):
            return rec
    return None


def _challenge_delegation_binding(
    home_root: str | Path | None, rec: dict[str, Any], *, lang: str = "zh"
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """AIPOS-F303A 返工 F-1: 挑战绑定的委托基线修订记录。委托已撤销 / 非 active / 最新修订已前进(base 之后 Owner 又改过或撤销重签)= 挑战已失效,
    拒确认(零写入, 错误码见返回)。无 delegation_id 的挑战 = (None, None)。"""
    did = str(rec.get("delegation_id") or "").strip()
    if not did:
        return None, None
    existing = show_delegation(home_root, did, include_revisions=False)
    if existing is None or str(existing.get("status") or "") != "active":
        code = "DELEGATION_REVOKED" if existing is not None and str(existing.get("status") or "") == "revoked" else "DELEGATION_NOT_FOUND"
        kwargs: dict[str, Any] = {"delegation_id": did} if code == "DELEGATION_REVOKED" else {"delegate": did}
        return None, {
            "ok": False,
            "code": code,
            "delegation_id": did,
            "message": delegation_text(code, lang=lang, **kwargs),
        }
    base_rev = _rec_base_revision(rec)
    current_rev = int(existing.get("revision") or 0)
    if base_rev is not None and current_rev != base_rev:
        return None, {
            "ok": False,
            "code": "CHALLENGE_PARAMS_MISMATCH",
            "delegation_id": did,
            "message": delegation_text(
                "CHALLENGE_STALE_BASE",
                lang=lang,
                challenge_id=str(rec.get("challenge_id") or ""),
                delegation_id=did,
                base_revision=base_rev,
                current_revision=current_rev,
            ),
        }
    return _delegation_revision_record(home_root, did, base_rev if base_rev is not None else current_rev), None


def _describe_expand_diff(base: dict[str, Any] | None, params: dict[str, Any] | None, *, base_revision: int, lang: str = "zh") -> str:
    """AIPOS-F303A 返工 F-2: 扩权前后差异(基线修订 → 挑战请求), Owner 确认预演必显。"""
    p = dict(params or {})
    base_p = dict(base or {})

    def _csv(values: Any) -> str:
        return ",".join(str(v) for v in (values or [])) or "(none)"

    def _exp(value: Any) -> str:
        return str(value) if value not in (None, "") else "(none)"

    return delegation_text(
        "confirm_diff",
        lang=lang,
        delegation_id=str(p.get("delegation_id") or base_p.get("delegation_id") or "(unknown)"),
        base_revision=base_revision,
        next_revision=base_revision + 1,
        before_projects=_csv(base_p.get("projects")),
        after_projects=_csv(p.get("projects")),
        before_ops=_csv(base_p.get("allowed_ops")),
        after_ops=_csv(p.get("allowed_ops")),
        before_expires=_exp(base_p.get("expires_at")),
        after_expires=_exp(p.get("expires_at")),
    )


def confirm_challenge(
    home_root: str | Path | None,
    *,
    challenge_id: str,
    confirmer_role: str | None = None,
    confirmer_capability: dict[str, Any] | None = None,
    confirmer_actor: str = "owner",
    dry_run: bool = False,
    now: datetime | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """Confirm a Tier3 challenge. ONLY Owner credentials may confirm (never lybra-advisor)."""
    effective_role = (
        str(confirmer_capability.get("role_class") or confirmer_capability.get("role") or "")
        if confirmer_capability is not None
        else str(confirmer_role or "")
    )
    if not is_owner_credential(role=confirmer_role, capability=confirmer_capability):
        return {
            "ok": False,
            "code": "CHALLENGE_CONFIRM_REQUIRES_OWNER",
            "message": delegation_text("CHALLENGE_CONFIRM_REQUIRES_OWNER", lang=lang, role=effective_role or "unknown"),
        }
    rec, path = _read_challenge(home_root, challenge_id)
    if rec is None or path is None:
        return {
            "ok": False,
            "code": "CHALLENGE_INVALID",
            "message": delegation_text("CHALLENGE_INVALID", lang=lang, challenge_id=challenge_id),
        }
    if str(rec.get("status") or "") != "pending":
        return {
            "ok": False,
            "code": "CHALLENGE_INVALID",
            "message": delegation_text("CHALLENGE_INVALID", lang=lang, challenge_id=challenge_id),
        }
    moment = _now(now).replace(microsecond=0)
    exp = _parse_iso(rec.get("expires_at"))
    if exp is not None and exp <= moment:
        return {
            "ok": False,
            "code": "CHALLENGE_EXPIRED",
            "message": delegation_text("CHALLENGE_EXPIRED", lang=lang, challenge_id=challenge_id, expires_at=rec.get("expires_at")),
        }
    # AIPOS-F303A 返工 F-1: 挑战绑定的委托须仍 active 且最新修订 == base_revision, 否则 Owner 确认的已不是眼前这份扩权(拒, 零写入)
    binding, bind_err = _challenge_delegation_binding(home_root, rec, lang=lang)
    if bind_err is not None:
        return bind_err
    updated = dict(rec)
    updated["status"] = "confirmed"
    updated["confirmed_at"] = iso_z(moment)
    updated["confirmed_by"] = str(confirmer_actor or "owner").strip() or "owner"
    op_name = str(updated.get("op") or "")
    did = str(updated.get("delegation_id") or "") or "(none)"
    base_rev = _rec_base_revision(updated)
    # 返工 F-2/F-3: 预演消息展示 delegation_id / 受托人 / 基线修订 / 扩权前后差异(或关键参数)
    diff = _describe_expand_diff(binding, updated.get("params"), base_revision=base_rev, lang=lang) if op_name == "delegation_expand" and base_rev is not None else None
    message = delegation_text(
        "confirm_preview",
        lang=lang,
        challenge_id=challenge_id,
        op=op_name,
        project=updated.get("project"),
        delegation_id=did,
        delegate=str(updated.get("delegate_actor") or "(unknown)"),
        base_revision=base_rev if base_rev is not None else "(none)",
    )
    shown_params = describe_challenge_params(op_name, updated.get("params"))
    if diff:
        message += " " + diff
    if op_name != "delegation_expand" and shown_params != "{}":
        message += " " + delegation_text(
            "confirm_params", lang=lang, params_sha256=str(updated.get("params_sha256") or ""), params=shown_params
        )
    preview_keys = {
        "delegation_id": updated.get("delegation_id") or None,
        "delegate_instance": str(updated.get("delegate_actor") or "") or None,
        "base_revision": base_rev,
        "diff": diff,
        "params": updated.get("params") or {},
        "message": message,
    }
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "wrote": False,
            "challenge_id": challenge_id,
            "challenge": updated,
            **preview_keys,
        }
    _atomic_write(path, _render_challenge_md(updated))
    return {
        "ok": True,
        "dry_run": False,
        "wrote": True,
        "challenge_id": challenge_id,
        "challenge": updated,
        "path": str(path),
        **{k: v for k, v in preview_keys.items() if k != "message"},
        "message": delegation_text(
            "confirm_confirmed",
            lang=lang,
            challenge_id=challenge_id,
            op=op_name,
            project=updated.get("project"),
            delegation_id=did,
            delegate=str(updated.get("delegate_actor") or "(unknown)"),
        ),
    }


def verify_challenge(
    home_root: str | Path | None,
    *,
    challenge_id: str,
    delegate_actor: str,
    op: str,
    project: str,
    params: dict[str, Any] | None = None,
    consume: bool = False,
    base_revision: int | None = None,
    now: datetime | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """Verify an Owner-confirmed challenge matches delegate, op, project, normalized full params digest, base revision, and TTL."""
    rec, path = _read_challenge(home_root, challenge_id)
    if rec is None or path is None:
        return {
            "ok": False,
            "allowed": False,
            "code": "CHALLENGE_INVALID",
            "message": delegation_text("CHALLENGE_INVALID", lang=lang, challenge_id=challenge_id),
        }
    if str(rec.get("status") or "") != "confirmed":
        return {
            "ok": False,
            "allowed": False,
            "code": "CHALLENGE_INVALID",
            "message": delegation_text("CHALLENGE_INVALID", lang=lang, challenge_id=challenge_id),
        }
    if not str(rec.get("confirmed_by") or "").strip():
        return {
            "ok": False,
            "allowed": False,
            "code": "CHALLENGE_CONFIRM_REQUIRES_OWNER",
            "message": delegation_text("CHALLENGE_CONFIRM_REQUIRES_OWNER", lang=lang, role="none"),
        }
    moment = _now(now).replace(microsecond=0)
    exp = _parse_iso(rec.get("expires_at"))
    if exp is not None and exp <= moment:
        return {
            "ok": False,
            "allowed": False,
            "code": "CHALLENGE_EXPIRED",
            "message": delegation_text("CHALLENGE_EXPIRED", lang=lang, challenge_id=challenge_id, expires_at=rec.get("expires_at")),
        }
    # AIPOS-F303A 返工 F-1: 挑战绑定委托基线修订; 消费时当前最新修订 ≠ base_revision(Owner 其后又改 / 撤销重签)= 摘要不符
    rec_base = _rec_base_revision(rec)
    want_base = int(base_revision) if base_revision is not None else None
    if rec_base != want_base:
        return {
            "ok": False,
            "allowed": False,
            "code": "CHALLENGE_PARAMS_MISMATCH",
            "message": delegation_text("CHALLENGE_PARAMS_MISMATCH", lang=lang, challenge_id=challenge_id),
        }
    expected_digest = params_digest(op, project, params, base_revision=rec_base)
    if (
        str(rec.get("delegate_actor") or "") != str(delegate_actor or "").strip()
        or str(rec.get("op") or "") != str(op or "").strip()
        or str(rec.get("project") or "") != str(project or "").strip()
        or str(rec.get("params_sha256") or "") != expected_digest
    ):
        return {
            "ok": False,
            "allowed": False,
            "code": "CHALLENGE_PARAMS_MISMATCH",
            "message": delegation_text("CHALLENGE_PARAMS_MISMATCH", lang=lang, challenge_id=challenge_id),
        }
    if consume:
        updated = dict(rec)
        updated["status"] = "consumed"
        updated["consumed_at"] = iso_z(moment)
        _atomic_write(path, _render_challenge_md(updated))
        rec = updated
    return {"ok": True, "allowed": True, "challenge": rec, "challenge_id": challenge_id}


def normalize_delegated_op(op: str | None, params: dict[str, Any] | None = None) -> str:
    """AIPOS-F330 件①: 委托 op 归一化唯一实现(委托选择 / 判定 / 门侧推断同调)。grant 类 op 带非空 zones_open =
    grant_open_forbidden_zone(授权声明里的 zones 全是禁区类, 开任何一个都升级)。"""
    op_str = str(op or "").strip()
    if op_str.startswith("grant_") and grant_block_of(params).get("zones_open"):
        return "grant_open_forbidden_zone"
    return op_str


def _delegation_expiry(rec: dict[str, Any]) -> tuple[datetime | None, str | None]:
    """AIPOS-F330 件⑥: 委托到期时刻 (时刻 | None = 长期有效, 读不出的原因 | None)。原因非空 = 坏档, 调用方一律按不合格处理。"""
    if rec.get("_unreadable_revision"):
        return None, str(rec["_unreadable_revision"])
    if "expires_at" not in rec:
        dropped = [w for w in (rec.get("_parse_warnings") or []) if "expires_at" in str(w)]
        if dropped:  # 值非法到解析器整键丢弃: 不得当成「空值 = 长期有效」
            return None, str(dropped[-1])
    raw = rec.get("expires_at")
    try:
        return _parse_iso(raw), None
    except ValueError:
        return None, str(raw)


def _covers_project(rec: dict[str, Any], project: str) -> bool:
    covered = [str(p) for p in (rec.get("projects") or [])]
    return "*" in covered or project in covered


def coexisting_delegations(
    home_root: str | Path | None,
    *,
    delegate_instance: str,
    projects: list[str],
    allowed_ops: list[str],
    exclude_id: str | None = None,
    now: datetime | None = None,
    lang: str = "zh",
) -> list[dict[str, Any]]:
    """AIPOS-F330 件④: 同一受托实例名下、与给定项目有交集且仍有效(active + 未到期 + 到期值可读)的其他委托(只读)。"""
    moment = _now(now).replace(microsecond=0)
    out: list[dict[str, Any]] = []
    for rec in list_delegations(home_root, delegate_instance=delegate_instance, status="active"):
        did = str(rec.get("delegation_id") or "")
        exp, unreadable = _delegation_expiry(rec)
        if did == str(exclude_id or "") or unreadable or (exp is not None and exp <= moment):
            continue
        if "*" not in projects and not any(_covers_project(rec, p) for p in projects):
            continue
        ops = [str(o) for o in (rec.get("allowed_ops") or [])]
        out.append(
            {
                "delegation_id": did,
                "projects": [str(p) for p in (rec.get("projects") or [])],
                "expires_at": iso_z(exp) if exp is not None else None,
                "ops_only_in_existing": [o for o in ops if o not in allowed_ops],
                "ops_only_in_new": [o for o in allowed_ops if o not in ops],
                "revoke_command": delegation_text(
                    "coexisting_revoke_cmd", lang=lang, delegation_id=did, home_root=shlex.quote(str(_home_base(home_root)))
                ),
            }
        )
    return out


def _coexisting_notice(items: list[dict[str, Any]], *, delegate: str, lang: str) -> str:
    """件④ 人读提示(无并存 = 空串, 文案单源 verbs.schema texts)。"""
    if not items:
        return ""
    lines = [delegation_text("coexisting_notice", lang=lang, delegate=delegate, count=len(items))]
    for it in items:
        lines.append(
            delegation_text(
                "coexisting_item",
                lang=lang,
                delegation_id=it["delegation_id"],
                projects=",".join(it["projects"]),
                expires_at=it["expires_at"] or "-",
                only_existing=",".join(it["ops_only_in_existing"]) or "-",
                only_new=",".join(it["ops_only_in_new"]) or "-",
                revoke_command=it["revoke_command"],
            )
        )
    return "\n" + "\n".join(lines)


def issue_delegation(
    home_root: str | Path | None,
    *,
    delegate_instance: str,
    projects: list[str] | tuple[str, ...],
    owner_intent_ref: str,
    allowed_ops: list[str] | tuple[str, ...] | None = None,
    expires_at: str | None = None,
    issuer_role: str = "owner",
    issuer_capability: dict[str, Any] | None = None,
    issuer_instance: str | None = None,
    delegation_id: str | None = None,
    challenge_id: str | None = None,
    create_challenge_on_tier3: bool = True,
    dry_run: bool = True,
    now: datetime | None = None,
    lang: str = "zh",
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Issue (or expand) an Owner delegation revision.

    - Fresh issuance requires an Owner credential.
    - Target must be lybra-advisor (self-delegation to owner is SELF_DELEGATION_FORBIDDEN).
    - Expanding an existing delegation by non-owner requires Tier3 delegation_expand challenge;
      AIPOS-F303A: the caller identity (issuer_instance) must equal delegate_instance — an advisor can only
      expand its OWN delegation, never another advisor's.
    - All text fields pass credential_guard; default dry_run=True writes nothing.
    - AIPOS-F306: extra_fields = extra provenance keys written into the revision frontmatter (e.g. rebind's
      rebound_from); keys colliding with the base record are refused (fail-closed).
    """
    decl = delegation_declaration()
    tier1_2_ops = list((decl.get("ops") or {}).get("tier1_2") or [])
    extra = {str(k): v for k, v in dict(extra_fields or {}).items() if not str(k).startswith("_")}
    clash = sorted(k for k in extra if k in _DELEGATION_BASE_KEYS)
    if clash:  # 调用方编程错误(仅 rebind_delegation 内部使用), 不得覆盖基础字段
        raise ValueError(f"extra_fields collides with delegation base keys: {clash}")
    if extra:
        leak_extra = _check_credential_guard(extra, lang=lang)
        if leak_extra is not None:
            return leak_extra
    delegate_err = _validate_delegate(delegate_instance, lang=lang)
    if delegate_err is not None:
        return delegate_err
    intent = str(owner_intent_ref or "").strip()
    if not intent:
        return {
            "ok": False,
            "code": "OWNER_INTENT_REF_REQUIRED",
            "message": delegation_text("OWNER_INTENT_REF_REQUIRED", lang=lang),
        }
    leak = _check_credential_guard(
        {"owner_intent_ref": intent, "delegate_instance": delegate_instance, "delegation_id": delegation_id},
        lang=lang,
    )
    if leak is not None:
        return leak

    proj_list = [str(p).strip() for p in (projects or []) if str(p).strip()]
    if not proj_list:
        return {
            "ok": False,
            "code": "DELEGATION_PROJECT_NOT_COVERED",
            "message": delegation_text("DELEGATION_PROJECT_NOT_COVERED", lang=lang, project="(empty)", delegation_id=delegation_id or "(new)"),
        }
    ops_list = [str(o).strip() for o in (allowed_ops if allowed_ops is not None else tier1_2_ops) if str(o).strip()]
    # AIPOS-F316 件①: Tier3 op 子集(ops.owner_grantable_tier3, 当前仅 grant_open_forbidden_zone)只能由 Owner 签发 / 修订时显式授予
    # (门侧 is_owner_credential 核定); 非 Owner(受托顾问扩权申请)带该 op = DELEGATION_TIER3_OP_OWNER_ONLY, 不建挑战、不落盘;
    # 其余未声明 op 仍 = DELEGATION_OP_NOT_ALLOWED(行为不变)
    is_owner = is_owner_credential(role=issuer_role, capability=issuer_capability)
    owner_grantable = set(owner_grantable_tier3_ops())
    for op in ops_list:
        if op in tier1_2_ops:
            continue
        if op in owner_grantable:
            if not is_owner:
                return {
                    "ok": False,
                    "code": "DELEGATION_TIER3_OP_OWNER_ONLY",
                    "message": delegation_text(
                        "DELEGATION_TIER3_OP_OWNER_ONLY", lang=lang, op=op, role=str(issuer_role or "unknown")
                    ),
                }
            continue
        return {
            "ok": False,
            "code": "DELEGATION_OP_NOT_ALLOWED",
            "message": delegation_text("DELEGATION_OP_NOT_ALLOWED", lang=lang, op=op, delegation_id=delegation_id or "(new)"),
        }

    exp_iso: str | None = None
    if expires_at is not None and str(expires_at).strip():
        exp_dt = _parse_iso(expires_at)
        # AIPOS-F303A: 到期时间解析失败 = 拒(原静默当无到期 = 失败开放)
        if exp_dt is None:
            return {
                "ok": False,
                "code": "DELEGATION_EXPIRES_AT_INVALID",
                "message": delegation_text("DELEGATION_EXPIRES_AT_INVALID", lang=lang, value=str(expires_at).strip()),
            }
        exp_iso = iso_z(exp_dt)

    did = str(delegation_id or "").strip()
    existing = show_delegation(home_root, did, include_revisions=False) if did else None
    effective_role = (
        str(issuer_capability.get("role_class") or issuer_capability.get("role") or "")
        if issuer_capability is not None
        else str(issuer_role or "")
    )
    widening = existing is not None and _is_widening_delegation(
        existing, new_projects=proj_list, new_ops=ops_list, new_expires_at=exp_iso
    )
    expand_params = {
        "delegation_id": did,
        "delegate_instance": str(delegate_instance).strip(),
        "projects": sorted(proj_list),
        "allowed_ops": sorted(ops_list),
        "expires_at": exp_iso,
    }
    base_revision = int(existing["revision"]) if existing is not None else None
    if not is_owner:
        caller_instance = str(issuer_instance or "").strip()
        # AIPOS-F303A: 非 Owner 只能扩自己的委托(调用方身份 = 受托实例), 禁替别的顾问扩权
        if not caller_instance or caller_instance != str(delegate_instance).strip():
            return {
                "ok": False,
                "code": "DELEGATION_EXPAND_SELF_ONLY",
                "message": delegation_text("DELEGATION_EXPAND_SELF_ONLY", lang=lang, delegation_id=did or "(none)"),
            }
        # AIPOS-F303A 返工 F-1: 非 Owner 只能就既有委托申请扩权(全新签发 = Owner); 以下全部先于挑战校验, 零写入
        if existing is None:
            if did:
                return {
                    "ok": False,
                    "code": "DELEGATION_NOT_FOUND",
                    "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=did),
                }
            return {
                "ok": False,
                "code": "DELEGATION_ISSUE_REQUIRES_OWNER",
                "message": delegation_text("DELEGATION_ISSUE_REQUIRES_OWNER", lang=lang, role=effective_role or "unknown"),
            }
        # 返工 F-2: 既有委托必须属于调用方(禁接管别的顾问名下的委托), 且请求的 delegate_instance == existing.delegate_instance
        if str(existing.get("delegate_instance") or "") != caller_instance:
            return {
                "ok": False,
                "code": "DELEGATION_EXPAND_SELF_ONLY",
                "message": delegation_text("DELEGATION_EXPAND_SELF_ONLY", lang=lang, delegation_id=did),
            }
        # 返工 F-1: 撤销 / 非 active = 立即拒(带不带挑战都拒), 零写入
        existing_status = str(existing.get("status") or "")
        if existing_status == "revoked":
            return {
                "ok": False,
                "allowed": False,
                "code": "DELEGATION_REVOKED",
                "delegation_id": did,
                "message": delegation_text("DELEGATION_REVOKED", lang=lang, delegation_id=did),
            }
        if existing_status != "active":
            return {
                "ok": False,
                "allowed": False,
                "code": "DELEGATION_NOT_FOUND",
                "delegation_id": did,
                "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=caller_instance),
            }
    if not is_owner and challenge_id and not widening:
        # AIPOS-F303A: 带了 challenge_id 却不再是扩权请求(典型 = 已消费的重放)→ 先核挑战, 不落到泛化的「须 Owner」
        v = verify_challenge(
            home_root,
            challenge_id=challenge_id,
            delegate_actor=str(issuer_instance).strip(),
            op="delegation_expand",
            project=",".join(sorted(proj_list)),
            params=expand_params,
            consume=False,
            base_revision=base_revision,
            now=now,
            lang=lang,
        )
        if not v.get("allowed"):
            return v
    if widening:
        if not is_owner:
            if challenge_id:
                v = verify_challenge(
                    home_root,
                    challenge_id=challenge_id,
                    delegate_actor=str(issuer_instance).strip(),
                    op="delegation_expand",
                    project=",".join(sorted(proj_list)),
                    params=expand_params,
                    consume=not dry_run,
                    base_revision=base_revision,
                    now=now,
                    lang=lang,
                )
                if not v.get("allowed"):
                    return v
            else:
                if not create_challenge_on_tier3:
                    # 零写入预演: 不造挑战, 只提示须经门 --confirm 申请
                    return {
                        "ok": False,
                        "allowed": False,
                        "code": "TIER3_CHALLENGE_REQUIRED",
                        "op": "delegation_expand",
                        "challenge_id": None,
                        "confirm_command": None,
                        "message": delegation_text("tier3_preview_no_challenge", lang=lang, op="delegation_expand"),
                    }
                chal = create_challenge(
                    home_root,
                    delegate_actor=str(issuer_instance).strip(),
                    op="delegation_expand",
                    project=",".join(sorted(proj_list)),
                    params=expand_params,
                    delegation_id=did,
                    base_revision=base_revision,
                    owner_intent_ref=intent,
                    now=now,
                    lang=lang,
                    reuse_pending=True,
                )
                if not chal.get("ok"):
                    return chal
                return {
                    "ok": False,
                    "allowed": False,
                    "code": "TIER3_CHALLENGE_REQUIRED",
                    "op": "delegation_expand",
                    "challenge_id": chal["challenge_id"],
                    "confirm_command": chal["confirm_command"],
                    "message": delegation_text(
                        "TIER3_CHALLENGE_REQUIRED",
                        lang=lang,
                        op="delegation_expand",
                        challenge_id=chal["challenge_id"],
                        confirm_command=chal["confirm_command"],
                    ),
                }
    elif not is_owner:
        return {
            "ok": False,
            "code": "DELEGATION_ISSUE_REQUIRES_OWNER",
            "message": delegation_text("DELEGATION_ISSUE_REQUIRES_OWNER", lang=lang, role=effective_role or "unknown"),
        }

    prefix = str(decl.get("id_prefix") or "deleg_")
    if not did:
        did = f"{prefix}{secrets.token_hex(6)}"
    elif not _DELEGATION_ID_RE.fullmatch(did):
        return {"ok": False, "code": "DELEGATION_NOT_FOUND", "message": f"Invalid delegation_id: {did!r}"}

    next_rev = int(existing["revision"]) + 1 if existing is not None else 1
    moment = _now(now).replace(microsecond=0)
    record: dict[str, Any] = {
        "record_type": str(decl.get("record_type") or "owner_delegation"),
        "delegation_id": did,
        "revision": next_rev,
        "status": "active",
        "delegate_instance": str(delegate_instance).strip(),
        "delegate_role": str(decl.get("delegate_role_class") or "lybra-advisor"),
        "projects": proj_list,
        "allowed_ops": ops_list,
        "issued_by": "owner" if is_owner else str(delegate_instance).strip(),
        "issued_at": iso_z(moment),
        "expires_at": exp_iso,
        "owner_intent_ref": intent,
        "revoked_at": None,
        "revocation_reason": None,
        "supersedes_revision": int(existing["revision"]) if existing is not None else None,
        **({"confirmed_challenge_id": challenge_id} if challenge_id else {}),
        **extra,
    }
    # AIPOS-F330 件④: 并存的其他有效委托只提示(预演与确认同一判定), 不进委托档、不自动撤销
    coexisting = coexisting_delegations(
        home_root, delegate_instance=record["delegate_instance"], projects=proj_list, allowed_ops=ops_list, exclude_id=did,
        now=moment, lang=lang,
    )
    notice = _coexisting_notice(coexisting, delegate=record["delegate_instance"], lang=lang)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "wrote": False,
            "delegation_id": did,
            "revision": next_rev,
            "preview": record,
            "coexisting_delegations": coexisting,
            "message": delegation_text(
                "issue_preview",
                lang=lang,
                delegation_id=did,
                delegate=record["delegate_instance"],
                projects=",".join(proj_list),
                ops=",".join(ops_list),
            )
            + notice,
        }

    rev_tpl = str(decl.get("revision_file_template") or "r{revision:04d}.md")
    path = delegations_root(home_root) / did / rev_tpl.format(revision=next_rev)
    _atomic_write(path, _render_delegation_md(record))
    record["_path"] = str(path)
    return {
        "ok": True,
        "dry_run": False,
        "wrote": True,
        "delegation_id": did,
        "revision": next_rev,
        "path": str(path),
        "record": record,
        "coexisting_delegations": coexisting,
        "message": delegation_text(
            "issue_confirmed",
            lang=lang,
            delegation_id=did,
            revision=next_rev,
            delegate=record["delegate_instance"],
            projects=",".join(proj_list),
        )
        + notice,
    }


def revoke_delegation(
    home_root: str | Path | None,
    *,
    delegation_id: str,
    reason: str = "Owner revoked",
    revoked_by: str = "owner",
    dry_run: bool = False,
    now: datetime | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """Pure local, offline, immediate revocation by appending a status=revoked revision."""
    did = str(delegation_id or "").strip()
    existing = show_delegation(home_root, did, include_revisions=False)
    if existing is None:
        return {
            "ok": False,
            "code": "DELEGATION_NOT_FOUND",
            "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=did or "(empty)"),
        }
    reason_str = str(reason or "Owner revoked").strip()
    leak = _check_credential_guard({"reason": reason_str, "revoked_by": revoked_by}, lang=lang)
    if leak is not None:
        return leak
    next_rev = int(existing["revision"]) + 1
    moment = _now(now).replace(microsecond=0)
    record = {k: v for k, v in existing.items() if not k.startswith("_") and k != "revisions"}
    record.update(
        {
            "revision": next_rev,
            "status": "revoked",
            "revoked_at": iso_z(moment),
            "revoked_by": str(revoked_by or "owner").strip() or "owner",
            "revocation_reason": reason_str,
            "supersedes_revision": int(existing["revision"]),
        }
    )
    # AIPOS-F303A 返工 F-1: 撤销 = 该委托名下全部 pending / confirmed 挑战同步失效(superseded), 已确认未消费的挑战也不能复活委托
    superseded = sorted(
        (
            c
            for c in list_challenges(home_root)
            if str(c.get("delegation_id") or "") == did and str(c.get("status") or "") in ("pending", "confirmed")
        ),
        key=lambda c: str(c.get("challenge_id") or ""),
    )
    superseded_ids = [str(c.get("challenge_id") or "") for c in superseded]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "wrote": False,
            "delegation_id": did,
            "revision": next_rev,
            "superseded_challenges": superseded_ids,
            "preview": record,
            "message": delegation_text("revoke_preview", lang=lang, delegation_id=did, reason=reason_str),
        }
    decl = delegation_declaration()
    rev_tpl = str(decl.get("revision_file_template") or "r{revision:04d}.md")
    path = delegations_root(home_root) / did / rev_tpl.format(revision=next_rev)
    _atomic_write(path, _render_delegation_md(record))
    record["_path"] = str(path)
    for chal in superseded:
        updated = dict(chal)
        updated.update(
            {
                "status": "superseded",
                "superseded_at": iso_z(moment),
                "superseded_reason": "delegation_revoked",
                "superseded_by_delegation_revision": next_rev,
            }
        )
        _atomic_write(Path(str(chal.get("_path") or "")), _render_challenge_md(updated))
    message = delegation_text("revoke_confirmed", lang=lang, delegation_id=did, revision=next_rev)
    if superseded_ids:
        message += " " + delegation_text(
            "revoke_superseded", lang=lang, delegation_id=did, count=len(superseded_ids), challenge_ids=",".join(superseded_ids)
        )
    return {
        "ok": True,
        "dry_run": False,
        "wrote": True,
        "delegation_id": did,
        "revision": next_rev,
        "path": str(path),
        "record": record,
        "superseded_challenges": superseded_ids,
        "message": message,
    }


# ---------------------------------------------------------------------------
# AIPOS-F306 件③: 委托改绑(Owner-only)——唯一实现 rebind_delegation
# ---------------------------------------------------------------------------


def rebind_delegation(
    home_root: str | Path | None,
    *,
    from_delegation: str | None = None,
    to_instance: str,
    owner_intent_ref: str,
    projects: list[str] | tuple[str, ...] | None = None,
    allowed_ops: list[str] | tuple[str, ...] | None = None,
    expires_at: str | None = None,
    no_revoke_old: bool = False,
    issuer_role: str = "owner",
    issuer_capability: dict[str, Any] | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
    lang: str = "zh",
    # 卡面签名的别名(同一实现, 不另开第二份): from_delegation_id / caller_role / caller_instance / revoke_old
    from_delegation_id: str | None = None,
    caller_role: str | None = None,
    caller_instance: str | None = None,
    revoke_old: bool = True,
) -> dict[str, Any]:
    """AIPOS-F306 件③: 委托改绑 = 撤销旧委托 + 签发新委托(继承旧档 projects / allowed_ops / expires_at, 显式参数覆盖;
    新档 rebound_from = 旧 ID)+ 新受托接入指引(handoff 文本 + handoff_commands 清单, 均出自 verbs.schema texts)。

    只认 Owner 凭据(is_owner_credential; lybra-advisor 自改绑 = REBIND_REQUIRES_OWNER, 零写入零撤销); 目标须 lybra-advisor
    角色类(_validate_delegate); 新旧受托同实例 = REBIND_SAME_INSTANCE。dry_run=True(缺省)= 零写入预演; False = 先签新再撤旧
    (签新失败 = 旧委托原样保留; 撤旧同步使其名下 pending / confirmed 挑战失效, 复用 revoke_delegation), revoke_old=False /
    no_revoke_old=True = 只签新。凭据永不落指引(只按名引用)。"""
    from_delegation = str(from_delegation or from_delegation_id or "")
    if caller_role:
        issuer_role = str(caller_role)
    if revoke_old is False:
        no_revoke_old = True
    revoked_by = str(caller_instance or "").strip() or "owner"
    decl = delegation_declaration()
    rebind_decl = decl.get("rebind") or {}
    effective_role = (
        str(issuer_capability.get("role_class") or issuer_capability.get("role") or "")
        if issuer_capability is not None
        else str(issuer_role or "")
    )
    if not is_owner_credential(role=issuer_role, capability=issuer_capability):
        return {
            "ok": False, "code": "REBIND_REQUIRES_OWNER",
            "message": delegation_text("REBIND_REQUIRES_OWNER", lang=lang, role=effective_role or "unknown"),
        }
    old_id = str(from_delegation or "").strip()
    old = show_delegation(home_root, old_id, include_revisions=False) if old_id else None
    if old is None:
        return {
            "ok": False, "code": "DELEGATION_NOT_FOUND",
            "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=old_id or "(empty)"),
        }
    old_delegate = str(old.get("delegate_instance") or "").strip()
    to_str = str(to_instance or "").strip()
    delegate_err = _validate_delegate(to_str, lang=lang)
    if delegate_err is not None:
        return delegate_err
    if to_str == old_delegate:
        return {
            "ok": False, "code": "REBIND_SAME_INSTANCE", "delegation_id": old_id,
            "message": delegation_text("REBIND_SAME_INSTANCE", lang=lang, to_instance=to_str),
        }
    intent = str(owner_intent_ref or "").strip()
    if not intent:
        return {"ok": False, "code": "OWNER_INTENT_REF_REQUIRED", "message": delegation_text("OWNER_INTENT_REF_REQUIRED", lang=lang)}
    leak = _check_credential_guard({"owner_intent_ref": intent, "to_instance": to_str, "from_delegation": old_id}, lang=lang)
    if leak is not None:
        return leak
    proj_list = [str(p).strip() for p in (projects if projects is not None else (old.get("projects") or [])) if str(p).strip()]
    ops_list = [str(o).strip() for o in (allowed_ops if allowed_ops is not None else (old.get("allowed_ops") or [])) if str(o).strip()]
    exp_in = expires_at if expires_at is not None else old.get("expires_at")
    exp_text = str(exp_in or "-")

    if dry_run:
        revoke_note = delegation_text(
            "rebind_keep_note" if no_revoke_old else "rebind_revoke_note", lang=lang, from_delegation=old_id
        )
        # AIPOS-F330 件④: 新受托实例名下的其他有效委托(旧委托属另一实例, 天然不在列)
        coexisting = coexisting_delegations(
            home_root, delegate_instance=to_str, projects=proj_list, allowed_ops=ops_list, exclude_id=old_id, now=now, lang=lang
        )
        return {
            "ok": True, "dry_run": True, "wrote": False,
            "from_delegation": old_id, "to_instance": to_str, "delegation_id": None,
            "handoff_commands": _rebind_handoff_commands(lang, to_instance=to_str, delegation_id="<new delegation_id>"),
            "preview": {
                "rebound_from": old_id, "delegate_instance": to_str, "projects": proj_list, "allowed_ops": ops_list,
                "expires_at": exp_in or None, "revoke_old": not no_revoke_old,
                "old_delegate_instance": old_delegate, "old_status": old.get("status"),
            },
            "coexisting_delegations": coexisting,
            "message": delegation_text(
                "rebind_preview", lang=lang, from_delegation=old_id, from_delegate=old_delegate, to_instance=to_str,
                projects=",".join(proj_list), ops=",".join(ops_list), expires_at=exp_text, revoke_note=revoke_note,
            )
            + _coexisting_notice(coexisting, delegate=to_str, lang=lang),
            "handoff": delegation_text("rebind_handoff", lang=lang, to_instance=to_str, delegation_id="<new delegation_id>"),
        }

    issued = issue_delegation(
        home_root, delegate_instance=to_str, projects=proj_list, owner_intent_ref=intent, allowed_ops=ops_list,
        expires_at=exp_in, issuer_role=issuer_role, issuer_capability=issuer_capability, create_challenge_on_tier3=False,
        dry_run=False, now=now, lang=lang, extra_fields={"rebound_from": old_id},
    )
    if not issued.get("ok") or not issued.get("wrote"):
        return issued  # 新委托未落 = 旧委托原样保留(零撤销)
    new_id = str(issued.get("delegation_id") or "")
    revoked: dict[str, Any] | None = None
    if not no_revoke_old:
        reason_tpl = str(rebind_decl.get("revocation_reason") or "rebound to {delegation_id}")
        revoked = revoke_delegation(
            home_root, delegation_id=old_id, reason=reason_tpl.format(delegation_id=new_id), revoked_by=revoked_by, now=now, lang=lang
        )
        if not revoked.get("ok"):  # 新委托已落; 撤销失败如实带回(不静默)
            return {
                **issued, "ok": False, "code": revoked.get("code") or "DELEGATION_NOT_FOUND", "from_delegation": old_id,
                "to_instance": to_str, "old_revoked": False, "revoke_error": revoked,
            }
    revoked_text = delegation_text("rebind_old_kept" if no_revoke_old else "rebind_old_revoked", lang=lang, from_delegation=old_id)
    return {
        **issued, "ok": True, "dry_run": False, "wrote": True, "delegation_id": new_id, "from_delegation": old_id,
        "to_instance": to_str, "old_revoked": bool(revoked and revoked.get("ok")),
        "old_revision": (revoked or {}).get("revision"),
        "superseded_challenges": list((revoked or {}).get("superseded_challenges") or []),
        "handoff_commands": _rebind_handoff_commands(lang, to_instance=to_str, delegation_id=new_id),
        "message": delegation_text(
            "rebind_confirmed", lang=lang, from_delegation=old_id, delegation_id=new_id, revision=int(issued.get("revision") or 0),
            to_instance=to_str, projects=",".join(proj_list), revoked_text=revoked_text,
        )
        + _coexisting_notice(issued.get("coexisting_delegations") or [], delegate=to_str, lang=lang),
        "handoff": delegation_text("rebind_handoff", lang=lang, to_instance=to_str, delegation_id=new_id),
    }


def _rebind_handoff_commands(lang: str, *, to_instance: str, delegation_id: str) -> list[str]:
    """AIPOS-F306 件③: 新受托端接入 / 校验命令清单(每条 = verbs.schema lybra_owner_delegation.texts.rebind_cmd_* 单源渲染,
    与 rebind_handoff 文本同源; 不含任何凭据值, 注册码只经 enroll-deliver 进程内产出)。"""
    return [
        delegation_text(key, lang=lang, to_instance=to_instance, delegation_id=delegation_id)
        for key in ("rebind_cmd_enroll", "rebind_cmd_loop", "rebind_cmd_continue", "rebind_cmd_overview")
    ]


# AIPOS-F330 件①: 一份委托对一次请求的名次(越小越合格; 规则声明 verbs.schema lybra_owner_delegation.selection)
_RANK_ELIGIBLE, _RANK_IN_FORCE, _RANK_PROJECT_NOT_COVERED, _RANK_EXPIRED, _RANK_INACTIVE = range(5)


def _judge_delegation(
    rec: dict[str, Any], *, project: str, op: str, params: dict[str, Any], moment: datetime
) -> tuple[int, str | None, dict[str, Any]]:
    """单份委托对单次请求的唯一判定(选择与放行同调, 只看这一份 = 不跨委托拼权限): (名次, 拒码 | None = 可直接放行, 拒因文案参数)。

    op 须已经 normalize_delegated_op。Tier3 未由本委托显式授予 = (_RANK_IN_FORCE, TIER3_CHALLENGE_REQUIRED)。"""
    did = str(rec.get("delegation_id") or "")
    status = str(rec.get("status") or "")
    if status == "revoked":
        return _RANK_INACTIVE, "DELEGATION_REVOKED", {"delegation_id": did}
    if status != "active":
        return _RANK_INACTIVE, "DELEGATION_NOT_FOUND", {"delegate": str(rec.get("delegate_instance") or "")}
    exp, unreadable = _delegation_expiry(rec)
    if unreadable:
        return _RANK_EXPIRED, "DELEGATION_EXPIRES_AT_INVALID", {"delegation_id": did, "value": unreadable}
    if exp is not None and exp <= moment:
        return _RANK_EXPIRED, "DELEGATION_EXPIRED", {"delegation_id": did, "expires_at": rec.get("expires_at")}
    if not _covers_project(rec, project):
        return _RANK_PROJECT_NOT_COVERED, "DELEGATION_PROJECT_NOT_COVERED", {"project": project, "delegation_id": did}
    decl = delegation_declaration()
    ops_decl = decl.get("ops") or {}
    allowed_ops = {str(o) for o in (rec.get("allowed_ops") or [])}
    if op in set(ops_decl.get("tier3") or []):
        # AIPOS-F316 件①: Owner 签发时显式授予的 Tier3 op(ops.owner_grantable_tier3 ∩ allowed_ops)= 直接放行; 否则一次性挑战
        if op in set(owner_grantable_tier3_ops()) and op in allowed_ops:
            return _RANK_ELIGIBLE, None, {}
        return _RANK_IN_FORCE, "TIER3_CHALLENGE_REQUIRED", {"op": op}
    if op not in set(ops_decl.get("tier1_2") or []) or op not in allowed_ops:
        return _RANK_IN_FORCE, "DELEGATION_OP_NOT_ALLOWED", {"op": op, "delegation_id": did}
    # For enroll_code, forbid issuing owner or lybra-advisor codes
    if op == "enroll_code":
        target_cls = str(params.get("role_class") or params.get("role") or "").strip()
        if target_cls in set(decl.get("enroll_code_forbidden_target_classes") or []):
            return _RANK_IN_FORCE, "DELEGATION_OP_NOT_ALLOWED", {"op": f"enroll_code:{target_cls}", "delegation_id": did}
    return _RANK_ELIGIBLE, None, {}


def _recency(rec: dict[str, Any], *keys: str) -> datetime:
    """同级取最新的排序键(首个非空键; 读不出 = 最旧, 只影响先后, 不影响合格与否)。"""
    for key in keys:
        if rec.get(key) in (None, ""):
            continue
        try:
            return _parse_iso(rec[key]) or datetime.min.replace(tzinfo=timezone.utc)
        except ValueError:
            break
    return datetime.min.replace(tzinfo=timezone.utc)


def _select_delegation(
    home_root: str | Path | None,
    delegate: str,
    *,
    project: str,
    op: str,
    params: dict[str, Any] | None = None,
    moment: datetime,
    delegation_id: str | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """AIPOS-F330 件①⑤: 委托选择唯一实现(check_delegated_op / resolve_driver_delegation 共用), 返回 (委托 | None, 是否可直接放行本请求)。

    给 delegation_id = 只看这一份(不属于本受托方 = None, 绝不改选); 未给 = 名次最前 → issued_at 最新 → delegation_id 升序
    (不依赖目录遍历顺序)。op 须已经 normalize_delegated_op。"""
    if delegation_id:
        rec = show_delegation(home_root, delegation_id, include_revisions=False)
        candidates = [rec] if rec is not None and str(rec.get("delegate_instance") or "") == delegate else []
    else:
        candidates = list_delegations(home_root, delegate_instance=delegate, include_revisions=False)
    if not candidates:
        return None, False
    ranked: list[tuple[int, dict[str, Any]]] = []
    for rec in sorted(candidates, key=lambda c: str(c.get("delegation_id") or "")):
        ranked.append((_judge_delegation(rec, project=project, op=op, params=dict(params or {}), moment=moment)[0], rec))
    best = min(rank for rank, _rec in ranked)
    recency_keys = ("revoked_at", "issued_at") if best == _RANK_INACTIVE else ("issued_at",)
    # max 取首个最大值: 同秒 = delegation_id 升序的第一份
    return max((rec for rank, rec in ranked if rank == best), key=lambda c: _recency(c, *recency_keys)), best == _RANK_ELIGIBLE


def check_delegated_op(
    home_root: str | Path | None,
    delegate: str,
    project: str,
    op: str,
    params: dict[str, Any] | None = None,
    *,
    owner_intent_ref: str | None = None,
    delegation_id: str | None = None,
    challenge_id: str | None = None,
    consume_challenge: bool = False,
    create_challenge_on_tier3: bool = True,
    now: datetime | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """Deterministic fail-closed delegation gate check.

    Returns dict with:
      - allowed: bool
      - code: str (when denied)
      - tier: 'tier1_2' | 'tier3' | 'delegated_tier3'(AIPOS-F316 件①: Owner 签发时显式授予的 Tier3 op, 直接放行零挑战)
      - delegation_id: str
      - trace: {'delegate_actor', 'owner_intent_ref', 'delegation_id'} (when allowed)
      - challenge_id / confirm_command (when TIER3_CHALLENGE_REQUIRED)
      - alternative_delegation_id / alternative_delegation_hint (AIPOS-F330: 钉住的委托被拒而同一受托方另有可直接放行的委托)

    AIPOS-F330 选择规则: 未给 delegation_id / challenge_id = 自动选真正覆盖本请求的有效委托; 给 delegation_id = 只用那一份;
    只给 challenge_id = 用该挑战绑定的委托且必须通过挑战校验(声明 verbs.schema lybra_owner_delegation.selection)。
    """
    decl = delegation_declaration()
    delegate_str = str(delegate or "").strip()
    delegate_err = _validate_delegate(delegate_str, lang=lang)
    if delegate_err is not None:
        return delegate_err

    intent = str(owner_intent_ref or "").strip()
    if not intent:
        return {
            "ok": False,
            "allowed": False,
            "code": "OWNER_INTENT_REF_REQUIRED",
            "message": delegation_text("OWNER_INTENT_REF_REQUIRED", lang=lang),
        }
    leak = _check_credential_guard({"owner_intent_ref": intent}, lang=lang)
    if leak is not None:
        return leak

    proj_str = str(project or "").strip()
    p_dict = dict(params or {})
    op_str = normalize_delegated_op(op, p_dict)  # 先归一化再选委托(带禁区的 grant 须按升级后的 op 选)
    moment = _now(now).replace(microsecond=0)
    pinned_id = str(delegation_id or "").strip()
    by_challenge = bool(challenge_id) and not pinned_id

    def _with_alternative(refusal: dict[str, Any]) -> dict[str, Any]:
        """AIPOS-F330 件③: 请求钉住了某份委托(显式 ID / 挑战绑定)而被拒时, 附上同一受托方名下可直接放行的那份; 只提示, 不改用。"""
        if not pinned_id and not by_challenge:
            return refusal
        alt, eligible = _select_delegation(home_root, delegate_str, project=proj_str, op=op_str, params=p_dict, moment=moment)
        if alt is None or not eligible:
            return refusal
        alt_id = str(alt.get("delegation_id") or "")
        hint = delegation_text("alternative_delegation_hint", lang=lang, delegation_id=alt_id, op=op_str, project=proj_str)
        return {
            **refusal,
            "alternative_delegation_id": alt_id,
            "alternative_delegation_hint": hint,
            "message": f"{refusal.get('message') or ''} {hint}".strip(),
        }

    def _challenge_refused(code: str) -> dict[str, Any]:
        return _with_alternative(
            {"ok": False, "allowed": False, "code": code, "message": delegation_text(code, lang=lang, challenge_id=challenge_id)}
        )

    if by_challenge:
        # AIPOS-F330 件②: 只带挑战码重试 = 用该挑战绑定的委托(挑战签出后又签新委托不得使其对不上)
        chal_rec, _chal_path = _read_challenge(home_root, str(challenge_id))
        if chal_rec is None:
            return _challenge_refused("CHALLENGE_INVALID")
        pinned_rec_id = str(chal_rec.get("delegation_id") or "").strip()
        if str(chal_rec.get("delegate_actor") or "") != delegate_str or not pinned_rec_id:
            return _challenge_refused("CHALLENGE_PARAMS_MISMATCH")
    else:
        pinned_rec_id = pinned_id
    rec, _eligible = _select_delegation(
        home_root, delegate_str, project=proj_str, op=op_str, params=p_dict, moment=moment, delegation_id=pinned_rec_id or None
    )
    if rec is None:
        if by_challenge:
            return _challenge_refused("CHALLENGE_PARAMS_MISMATCH")
        return {
            "ok": False,
            "allowed": False,
            "code": "DELEGATION_NOT_FOUND",
            "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=delegate_str),
        }

    did = str(rec.get("delegation_id") or "")
    _rank, code, text_args = _judge_delegation(rec, project=proj_str, op=op_str, params=p_dict, moment=moment)

    def _allowed(tier: str, **extra: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "allowed": True,
            "tier": tier,
            "op": op_str,
            "delegation_id": did,
            **extra,
            "delegation": rec,
            "trace": {
                "delegate_actor": delegate_str,
                "owner_intent_ref": intent,
                "delegation_id": did,
            },
        }

    if code is not None and code != "TIER3_CHALLENGE_REQUIRED":
        text_key = "delegation_expiry_unreadable" if code == "DELEGATION_EXPIRES_AT_INVALID" else code
        return _with_alternative(
            {
                "ok": False,
                "allowed": False,
                "code": code,
                "delegation_id": did,
                "message": delegation_text(text_key, lang=lang, **text_args),
            }
        )
    if code is None and not by_challenge:
        # Tier1/2, 或 Owner 签发时显式授予的 Tier3(AIPOS-F316 件①: 零挑战, 三要素追溯照写)
        return _allowed("delegated_tier3" if op_str in set((decl.get("ops") or {}).get("tier3") or []) else "tier1_2")

    # AIPOS-F303A 返工 F-1: 挑战绑定当前委托修订(消费时须仍为最新修订; 委托撤销 / 修订后旧挑战一律失效)
    base_revision = int(rec.get("revision") or 0)
    if challenge_id:
        v = verify_challenge(
            home_root,
            challenge_id=challenge_id,
            delegate_actor=delegate_str,
            op=op_str,
            project=proj_str,
            params=p_dict,
            consume=consume_challenge,
            base_revision=base_revision,
            now=moment,
            lang=lang,
        )
        if not v.get("allowed"):
            return _with_alternative(v)
        # AIPOS-F303A: 挑战必须绑到当前委托(禁拿 A 委托的挑战放行 B 委托的操作)
        if str((v.get("challenge") or {}).get("delegation_id") or did) != did:
            return _with_alternative(
                {
                    "ok": False,
                    "allowed": False,
                    "code": "CHALLENGE_PARAMS_MISMATCH",
                    "delegation_id": did,
                    "message": delegation_text("CHALLENGE_PARAMS_MISMATCH", lang=lang, challenge_id=challenge_id),
                }
            )
        return _allowed("tier3", challenge_id=challenge_id)
    # AIPOS-F330 件③: 指定的委托未获授该 Tier3 op, 而同一受托方另有一份可直接放行 → 不造挑战, 直接指给那份
    not_granted = _with_alternative(
        {
            "ok": False,
            "allowed": False,
            "tier": "tier3",
            "code": "DELEGATION_OP_NOT_ALLOWED",
            "op": op_str,
            "delegation_id": did,
            "message": delegation_text("DELEGATION_OP_NOT_ALLOWED", lang=lang, op=op_str, delegation_id=did),
        }
    )
    if not_granted.get("alternative_delegation_id"):
        return not_granted
    if create_challenge_on_tier3:
        chal = create_challenge(
            home_root,
            delegate_actor=delegate_str,
            op=op_str,
            project=proj_str,
            params=p_dict,
            delegation_id=did,
            base_revision=base_revision,
            owner_intent_ref=intent,
            now=moment,
            lang=lang,
            reuse_pending=True,
        )
        if not chal.get("ok"):
            return chal
        return {
            "ok": False,
            "allowed": False,
            "tier": "tier3",
            "code": "TIER3_CHALLENGE_REQUIRED",
            "op": op_str,
            "delegation_id": did,
            "challenge_id": chal["challenge_id"],
            "confirm_command": chal["confirm_command"],
            "message": delegation_text(
                "TIER3_CHALLENGE_REQUIRED",
                lang=lang,
                op=op_str,
                challenge_id=chal["challenge_id"],
                confirm_command=chal["confirm_command"],
            ),
        }
    return {
        "ok": False,
        "allowed": False,
        "tier": "tier3",
        "code": "TIER3_CHALLENGE_REQUIRED",
        "op": op_str,
        "delegation_id": did,
        "message": delegation_text(
            "TIER3_CHALLENGE_REQUIRED",
            lang=lang,
            op=op_str,
            challenge_id="<challenge_id>",
            confirm_command="lybra owner confirm <challenge_id>",
        ),
    }


# ---------------------------------------------------------------------------
# AIPOS-F306 件①②: 受托代位驱动(lybra-advisor + 有效 Owner 委托)——唯一判定 resolve_driver_delegation
# ---------------------------------------------------------------------------


def fallback_driver_role_classes() -> list[str]:
    """roles.schema.json driver.fallback_driver_roles(可缺省 = 无; 唯一读取口, 代码不写死角色类名)。"""
    driver = load_schema("roles").get("driver")
    roles = driver.get("fallback_driver_roles") if isinstance(driver, dict) else None
    if roles is None:
        return []
    if not isinstance(roles, list) or not all(isinstance(r, str) and r.strip() for r in roles):
        raise SchemaLoadError("roles.schema.json driver.fallback_driver_roles 须为字符串列表")
    return [r.strip() for r in roles]


def driver_delegation_declaration() -> dict[str, Any]:
    """verbs.schema.json verbs.lybra_owner_delegation.driver_delegation(AIPOS-F306 单源声明; 缺 = SchemaLoadError)。"""
    dd = delegation_declaration().get("driver_delegation")
    if not isinstance(dd, dict):
        raise SchemaLoadError("verbs.schema.json missing verbs.lybra_owner_delegation.driver_delegation")
    return dd


def _governance_project(governance_root: str | Path | None) -> str:
    """治理根项目名(project.json#project; 读不到 = "", 委托覆盖判定随之 fail-closed)。"""
    if governance_root is None:
        return ""
    try:
        from tools.aipos_cli.workspace_config import read_project_json

        return str((read_project_json(governance_root) or {}).get("project") or "").strip()
    except Exception:
        return ""


def resolve_driver_delegation(
    home_root: str | Path | None,
    governance_root: str | Path | None,
    actor: str | None,
    *,
    op: str | None = None,
    delegation_id: str | None = None,
    now: datetime | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """AIPOS-F306 件①②: 驱动方委托档——代位驱动入口(lybra loop / lybra session continue)的唯一判定(只读, 零写入)。

    返回 {allowed, driver_mode, delegation_id, code, message, delegation, trace, role_class}:
      - actor 角色类 ∉ roles.schema driver.fallback_driver_roles(含解析不到)= project_advisor: 既有授权路径(项目授权 /
        旧信封)原样处理, 本函数不读委托;
      - actor ∈ fallback_driver_roles = 必须持有效 Owner 委托(覆盖治理根项目 + op project_advance): 成立 =
        delegated_master_advancer + delegation_id; 任一不符(不存在 / 撤销 / 过期 / 不覆盖 / 缺 op)= allowed=False + 拒码
        + 拒因(fail-closed, 调用方零写入)。
    意图来源 = 委托档自身的 owner_intent_ref(签发时已记; 代位路径不另设意图参数)。
    """
    from tools.aipos_cli.custom_roles import resolve_instance_role_class

    dd = driver_delegation_declaration()
    fallback = fallback_driver_role_classes()
    actor_str = str(actor or "").strip()
    resolved = resolve_instance_role_class(actor_str, project_root=governance_root, required=False) if actor_str else None
    role_class = str(resolved[1]) if resolved else ""
    direct_mode = str(dd.get("direct_mode") or "project_advisor")
    if not role_class or role_class not in fallback:
        return {
            "ok": True, "allowed": True, "driver_mode": direct_mode, "delegation_id": None, "code": None, "message": None,
            "role_class": role_class or None,
        }
    op_name = str(op or dd.get("op") or "project_advance")
    project = _governance_project(governance_root)
    # AIPOS-F330 件⑤: 与 check_delegated_op 共用同一选择函数, 按代位 op 选; 选定后钉住该 ID 复核
    rec, _eligible = _select_delegation(
        home_root, actor_str, project=project, op=normalize_delegated_op(op_name), moment=_now(now).replace(microsecond=0),
        delegation_id=delegation_id,
    )
    if rec is None:
        return {
            "ok": False, "allowed": False, "driver_mode": None, "delegation_id": None, "code": "DELEGATION_NOT_FOUND",
            "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=actor_str), "role_class": role_class,
        }
    check = check_delegated_op(
        home_root, actor_str, project, op_name, {},
        owner_intent_ref=str(rec.get("owner_intent_ref") or "") or None,
        delegation_id=str(rec.get("delegation_id") or delegation_id or None),
        create_challenge_on_tier3=False, now=now, lang=lang,
    )
    if not check.get("allowed"):
        return {
            "ok": False, "allowed": False, "driver_mode": None, "delegation_id": check.get("delegation_id"),
            "code": check.get("code"), "message": check.get("message"), "role_class": role_class,
            **{k: check[k] for k in ("alternative_delegation_id", "alternative_delegation_hint") if check.get(k)},
        }
    return {
        "ok": True, "allowed": True, "driver_mode": str(dd.get("delegated_mode") or "delegated_master_advancer"),
        "delegation_id": check.get("delegation_id"), "code": None, "message": None, "role_class": role_class,
        "delegation": check.get("delegation"), "trace": check.get("trace"),
    }


def validate_owner_intent_ref(value: str | None, *, lang: str = "zh") -> str | None:
    """Validate optional --owner-intent-ref through credential_guard (fail-closed on suspected secret)."""
    raw = str(value or "").strip()
    if not raw:
        return None
    leak = _check_credential_guard({"owner_intent_ref": raw}, lang=lang)
    if leak is not None:
        raise ValueError(str(leak["message"]))
    return raw


def _resolve_cli_home_root(args: Any) -> Path:
    explicit_home = getattr(args, "home_root", None)
    if explicit_home and str(explicit_home).strip():
        return Path(str(explicit_home)).expanduser().resolve()
    ws = getattr(args, "workspace_root", None)
    if ws and str(ws).strip():
        ws_path = Path(str(ws)).expanduser().resolve()
        if (ws_path / "project.json").is_file():
            return ws_path.parent.resolve()
        return ws_path
    return resolve_home_root().expanduser().resolve()


def _resolve_cli_lang(args: Any) -> str:
    explicit = str(getattr(args, "global_lang", None) or getattr(args, "lang", None) or "").strip().lower()
    if explicit in ("en", "zh"):
        return explicit
    try:
        from tools.aipos_cli.i18n import resolve_language

        return str(resolve_language(args))
    except Exception:
        return "zh"


def _strip_internal(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_internal(v) for k, v in obj.items() if not str(k).startswith("_")}
    if isinstance(obj, list):
        return [_strip_internal(x) for x in obj]
    return obj


def _parse_csv_or_list(values: Any) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    items = values if isinstance(values, (list, tuple)) else [values]
    for item in items:
        for part in str(item).split(","):
            s = part.strip()
            if s:
                out.append(s)
    return out


class OwnerDelegationGateError(RuntimeError):
    """AIPOS-F303A: 薄壳未能触门(凭据文件 / 凭据 / 门地址不可得)。message 为出声拒因, 不含任何凭据值。"""

    def __init__(self, message: str, *, credential_role: str, credential_fingerprint: str | None = None) -> None:
        super().__init__(message)
        self.credential_role = credential_role
        self.credential_fingerprint = credential_fingerprint


def _confirm_pair(dry_run_verb: str) -> str:
    """读 verbs.schema 对 <dry_run_verb> 的配对声明(confirm_verb + confirm_via=dry_run_token); 未声明 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, get_verb_contract

    decl = get_verb_contract(dry_run_verb) or {}
    confirm_verb = str(decl.get("confirm_verb") or "").strip()
    if not confirm_verb or str(decl.get("confirm_via") or "") != "dry_run_token":
        raise SchemaLoadError(f"verbs.schema.json {dry_run_verb} 未声明 confirm_verb / confirm_via=dry_run_token")
    return confirm_verb


def discover_connection_json(home_root: Path | None, *, token_role: str, lang: str = "zh") -> tuple[Path | None, str | None]:
    """AIPOS-F316 件②: 在 --home-root 下自动发现可用的工位 connection.json(Owner 薄壳 `owner delegate issue --confirm` /
    `owner confirm --confirm` 不再要求人在工位目录下敲)。

    候选 = `<home_root>/.lybra/connection.json`(home 级, 若有, 优先) + `<home_root>/*/.lybra/connection.json`(按路径排序);
    只保留能按名取到 token_role 凭据且声明了门地址的文件(只按名引用, 不回显值)。规则: 无候选 = (None, None) 交回调用方按
    既有拒因出声; 候选门地址(rpc_url)不止一个 = (None, 歧义拒因文案, 只列路径); 否则取首个。home_root 不存在 / 非目录 = 不发现。"""
    if home_root is None:
        return None, None
    root = Path(home_root).expanduser()
    if not root.is_dir():
        return None, None
    from tools.aipos_cli.confirm_client import GateAddressError, resolve_gate_base_url
    from tools.aipos_cli.service_mode import CONNECTION_REL, connection_path as workspace_connection_path
    from tools.aipos_cli.two_phase_shell_factory import load_role_token

    # .lybra/connection.json 路径一律经既有原语 service_mode.connection_path / CONNECTION_REL(F106 件④ 单源)
    candidates: list[Path] = []
    home_level = workspace_connection_path(root)
    if home_level.is_file():
        candidates.append(home_level)
    candidates.extend(sorted(p for p in root.glob("*/" + CONNECTION_REL.as_posix()) if p.is_file()))
    viable: list[tuple[Path, str]] = []
    for path in candidates:
        try:
            load_role_token(connection_json_path=str(path), role=token_role)
            base_url = str(resolve_gate_base_url(connection_json=path, require_declared=True) or "")
        except (ValueError, OSError):  # DriverTokenError / GateAddressError 均 ValueError 子类: 无该角色凭据 / 门地址未声明 / 文件不可读 = 不是候选(不猜, 不出声)
            continue
        viable.append((path, base_url))
    if not viable:
        return None, None
    if len({url for _, url in viable}) > 1:
        return None, delegation_text("gate_connection_ambiguous", lang=lang, paths=", ".join(str(p) for p, _ in viable))
    return viable[0][0], delegation_text("gate_connection_discovered", lang=lang, path=str(viable[0][0]), role=token_role)


def open_gate_client(
    *, connection_json: str | None, token_role: str, lang: str = "zh", home_root: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> tuple[Any, Path, str, str]:
    """AIPOS-F303A: Owner 委托薄壳取门凭据 / 门地址的唯一口(envelope_mint.mint_via_gate 同一形制)。

    凭据只从 connection.json 读, 只出指纹; token_role 只是「出示哪份已存凭据」, 不声明身份——身份与 scope 由门按 token 核定(禁本地自断)。
    AIPOS-F316 件② 查找顺序(命中即停, 确定性): (显式) --connection-json > (a) --workspace-root 给出且 <workspace_root>/.lybra/connection.json
    存在 > (b) cwd/.lybra/connection.json > (c) 给了 --home-root 时 discover_connection_json 自动发现(文案非秘密, 挂
    client.connection_discovered 供薄壳出声)。(a)/(b) 是工位文件: 文件在位即选用, 取不到该角色凭据 = gate_credential_unreadable(不猜、不越过
    它再去别处找); 三处都没有 = gate_connection_missing(点名 cwd 路径)。
    返回 (client, conn_path, base_url, token)。门地址 / 凭据不可得 = 抛 OwnerDelegationGateError(未触门)。"""
    from tools.aipos_cli.confirm_client import GateAddressError, GateClient, resolve_gate_base_url
    from tools.aipos_cli.service_mode import connection_path as workspace_connection_path
    from tools.aipos_cli.two_phase_shell_factory import load_role_token

    cwd_path = workspace_connection_path(
        Path.cwd(), connection_target=Path(connection_json).expanduser() if connection_json else None
    )
    conn_path = cwd_path if connection_json is not None else None  # 显式 --connection-json: 唯一候选, 不发现不回退
    discovered: str | None = None
    if connection_json is None:
        # (a) AIPOS-F316 件② / 返工 F-3: --workspace-root 给出时优先取 <workspace_root>/.lybra/connection.json(路径经 service_mode.connection_path 单源)
        if workspace_root is not None:
            ws_path = workspace_connection_path(Path(workspace_root).expanduser())
            if ws_path.is_file():
                conn_path = ws_path
        # (b) cwd 工位文件
        if conn_path is None and cwd_path.is_file():
            conn_path = cwd_path
        # (c) --home-root 自动发现(只在 (a)/(b) 都没选中文件且未给 --connection-json 时)
        if conn_path is None and home_root is not None:
            found, note = discover_connection_json(Path(home_root), token_role=token_role, lang=lang)
            if found is not None:
                conn_path, discovered = found, note
            elif note:
                raise OwnerDelegationGateError(note, credential_role=token_role)
        if conn_path is None:
            conn_path = cwd_path  # 三处皆无: 既有拒因照旧点名 cwd 路径
    if not conn_path.is_file():
        raise OwnerDelegationGateError(
            delegation_text("gate_connection_missing", lang=lang, path=str(conn_path), role=token_role),
            credential_role=token_role,
        )
    try:
        token = load_role_token(connection_json_path=str(conn_path), role=token_role)
    except (OSError, ValueError) as exc:
        raise OwnerDelegationGateError(
            delegation_text("gate_credential_unreadable", lang=lang, role=token_role, path=str(conn_path), error=str(exc)),
            credential_role=token_role,
        ) from exc
    try:
        base_url = resolve_gate_base_url(connection_json=conn_path, require_declared=True)
    except GateAddressError as exc:
        raise OwnerDelegationGateError(
            delegation_text("gate_address_unresolved", lang=lang, error=str(exc)),
            credential_role=token_role,
        ) from exc
    client = GateClient(base_url, token)
    # 自动发现文案(非秘密: 只有文件路径与角色名)挂在 client 上供薄壳出声
    client.connection_discovered = discovered  # type: ignore[attr-defined]
    return client, conn_path, base_url, token



def gate_two_phase(
    dry_run_verb: str,
    dry_run_args: dict[str, Any],
    *,
    connection_json: str | None,
    token_role: str,
    lang: str = "zh",
    home_root: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """AIPOS-F303A: 授权类写入(签发委托 / 确认挑战)唯一路径 = 门两跳 verbs[<dry_run_verb>].confirm_pair
    (<dry_run_verb> → confirm_verb(dry_run_token)), 门按凭据核定身份与 scope 后调核心实现。
    薄壳不落盘、不自断角色; 门不可达 / 门拒 = 如实报回(early=True 表示未触门)。
    AIPOS-F316 件②: workspace_root / home_root 给出时交 open_gate_client 按其声明顺序取工位 connection.json(<workspace_root>/.lybra 优先,
    再 cwd, 再 --home-root 自动发现; 只在未给 --connection-json 时); 报告新键 connection_json(所用文件路径, 非秘密)/
    connection_discovered(自动发现文案或 None)。"""
    from tools.aipos_cli.confirm_client import GateError, token_fingerprint

    report: dict[str, Any] = {
        "ok": False,
        "operation": dry_run_verb,
        "via": "gate",
        "credential_role": token_role,
        "credential_fingerprint": None,
        "gate_url": None,
        "early": False,
        "error": None,
        "error_code": None,
        "dry_run": None,
        "result": None,
        "connection_json": None,
        "connection_discovered": None,
    }
    try:
        client, _conn_path, base_url, token = open_gate_client(
            connection_json=connection_json, token_role=token_role, lang=lang, home_root=home_root, workspace_root=workspace_root
        )
        confirm_verb = _confirm_pair(dry_run_verb)
    except (OwnerDelegationGateError, SchemaLoadError) as exc:
        report.update({"early": True, "error": str(exc)})
        return report
    report["credential_fingerprint"] = token_fingerprint(token)
    report["gate_url"] = base_url
    report["connection_json"] = str(_conn_path)
    report["connection_discovered"] = getattr(client, "connection_discovered", None)
    try:
        client.initialize()
        dry = client.call_tool(dry_run_verb, dict(dry_run_args))
    except GateError as exc:
        report.update({"early": True, "error_code": "GATE_UNREACHABLE",
                       "error": delegation_text("gate_unreachable", lang=lang, gate_url=base_url, error=str(exc))})
        return report
    report["dry_run"] = dry if isinstance(dry, dict) else {}
    dry = report["dry_run"]
    if not dry.get("ok", False) or not dry.get("dry_run_token"):
        code = str(dry.get("error_code") or dry.get("code") or "GATE_REFUSED")
        report["error_code"] = code
        report["error"] = str(dry.get("message") or code)
        for key in ("challenge_id", "confirm_command", "delegation_id", "op", "tier"):
            if dry.get(key):
                report[key] = dry[key]
        return report
    try:
        from tools.aipos_cli.controlled_execute import OWNER_CONFIRMATION_TOKEN

        done = client.call_tool(
            confirm_verb, {"dry_run_token": dry["dry_run_token"], "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN}
        )
    except GateError as exc:
        report.update({"error_code": "GATE_UNREACHABLE",
                       "error": delegation_text("gate_unreachable", lang=lang, gate_url=base_url, error=str(exc))})
        return report
    result = done if isinstance(done, dict) else {}
    report["result"] = result
    if not result.get("ok", False):
        code = str(result.get("error_code") or result.get("code") or "GATE_REFUSED")
        report["error_code"] = code
        report["error"] = str(result.get("message") or code)
        for key in ("challenge_id", "confirm_command", "delegation_id", "op"):
            if result.get(key):
                report[key] = result[key]
        return report
    report["ok"] = True
    return report


def run_owner_delegation_cli(args: Any) -> int:
    """CLI handler for `lybra owner delegate|confirm|challenge`.

    AIPOS-F303A 路由规则: 授权类写入(delegate issue --confirm / owner confirm --confirm)只经门两跳(gate_two_phase),
    门按 Owner 凭据核定; 撤销(revoke = 急停, 削权方向)与 list / show / challenge list / 预演保持本地离线。"""
    import sys

    decl = delegation_declaration()
    codes = decl["exit_codes"]
    lang = _resolve_cli_lang(args)
    json_out = bool(getattr(args, "json", False))
    home = _resolve_cli_home_root(args)
    action = str(getattr(args, "owner_action", "") or "")
    connection_json = getattr(args, "connection_json", None)
    # AIPOS-F316 件②: 薄壳取门凭据时交 open_gate_client 按 (a) <workspace_root>/.lybra → (b) cwd → (c) home 根自动发现 的顺序取工位 connection.json
    # (仅未给 --connection-json 时; rebind 的 --workspace-root 由 attach_workspace_root_flags 挂, 未给 = 属性不存在 → None)
    discovery_home = home if home.is_dir() else None
    discovery_ws = getattr(args, "workspace_root", None)

    def _ops_or_full_authority() -> tuple[list[str] | None, str | None]:
        """AIPOS-F316 件①: --full-project-authority = allowed_ops 一键置为 ops.tier1_2 ∪ ops.owner_grantable_tier3(与 --ops 互斥 = 用法错 exit 2, 不触门)。
        `delegate issue` 与 `delegate rebind` 共用(唯一实现 full_project_authority_ops, 不另开第二份); 返回 (ops 或 None, 冲突文案或 None)。"""
        ops_raw = _parse_csv_or_list(getattr(args, "ops", None))
        if getattr(args, "full_project_authority", False):
            if ops_raw:
                return None, delegation_text(
                    "full_project_authority_conflict", lang=lang, tier3_ops=",".join(owner_grantable_tier3_ops())
                )
            ops_raw = full_project_authority_ops()
        return ops_raw, None

    def _emit(payload: dict[str, Any], text_line: str, rc: int) -> int:
        if json_out:
            print(json.dumps(_strip_internal(payload), ensure_ascii=False, indent=2))
        else:
            stream = sys.stdout if rc == codes["ok"] else sys.stderr
            print(text_line, file=stream)
        return rc

    def _emit_gate(report: dict[str, Any]) -> int:
        code = str(report.get("error_code") or "")
        rc = codes["ok"] if report.get("ok") else (codes["challenge_required"] if code == "TIER3_CHALLENGE_REQUIRED" else codes["refused"])
        result = report.get("result") if report.get("ok") else report.get("dry_run")
        payload = {**report, **({"result": _strip_internal(result)} if isinstance(result, dict) else {})}
        if report.get("ok"):
            message = str((result or {}).get("message") or delegation_text("gate_confirmed", lang=lang))
        else:
            message = str(report.get("error") or code)
            if report.get("challenge_id"):
                message += " → " + delegation_text(
                    "challenge_next", lang=lang, confirm_command=str(report.get("confirm_command") or "lybra owner confirm <challenge_id>")
                )
        payload["message"] = message
        # AIPOS-F316 件②: 自动发现文案(非秘密, 只有文件路径与角色名)随报告出声, 让 Owner 知道凭据取自哪个工位文件
        if report.get("connection_discovered"):
            payload["message"] = f"{report['connection_discovered']}\n{message}"
        return _emit(payload, payload["message"], rc)

    if action == "delegate":
        sub = str(getattr(args, "delegate_action", "") or "")
        if sub == "issue":
            projects = _parse_csv_or_list(getattr(args, "projects", None))
            confirm = bool(getattr(args, "confirm", False))
            token_role = str(getattr(args, "token_role", None) or "owner").strip()
            # AIPOS-F316 件①: --full-project-authority = allowed_ops 一键置为 ops.tier1_2 ∪ ops.owner_grantable_tier3(与 --ops 互斥)
            ops_raw, conflict = _ops_or_full_authority()
            if conflict:
                return _emit({"ok": False, "code": "USAGE", "error": conflict}, conflict, codes["usage"])
            issue_args = {
                "delegate_instance": str(getattr(args, "delegate", "") or ""),
                "projects": projects,
                "allowed_ops": ops_raw or None,
                "expires_at": getattr(args, "expires_at", None),
                "owner_intent_ref": str(getattr(args, "owner_intent_ref", "") or ""),
                "delegation_id": getattr(args, "delegation_id", None),
                "challenge_id": getattr(args, "challenge_id", None),
            }
            if confirm:
                # 授权写入 = 门两跳(Owner 凭据核定; 顾问扩权 = 门造 Tier3 挑战, Owner 确认后带 --challenge-id 重跑)
                report = gate_two_phase(
                    "lybra_owner_delegation_issue_dry_run",
                    {**{k: v for k, v in issue_args.items() if v not in (None, "", [])}, "lang": lang},
                    connection_json=connection_json,
                    token_role=token_role,
                    lang=lang,
                    home_root=discovery_home,
                    workspace_root=discovery_ws,
                )
                return _emit_gate(report)
            # 预演 = 本地零写入(非 Owner 扩权预演不造挑战, 只提示须经门 --confirm 申请)
            res = issue_delegation(
                home,
                issuer_role=token_role,
                issuer_instance=issue_args["delegate_instance"] if token_role != "owner" else None,
                dry_run=True,
                create_challenge_on_tier3=False,
                lang=lang,
                **issue_args,
            )
            if not res.get("ok"):
                rc = codes["challenge_required"] if res.get("code") == "TIER3_CHALLENGE_REQUIRED" else codes["refused"]
                return _emit(res, str(res.get("message") or res.get("code")), rc)
            return _emit(res, str(res.get("message") or ""), codes["ok"])

        if sub == "rebind":  # AIPOS-F306 件③: 委托改绑 = 撤旧 + 签新(继承范围)+ 接入指引; Owner-only, 写入只经门两跳
            confirm = bool(getattr(args, "confirm", False))
            token_role = str(getattr(args, "token_role", None) or "owner").strip()
            # AIPOS-F316 件①(返工 F-2): rebind 同样接受 --full-project-authority(与 --ops 互斥; 不给 = 继承旧委托 ops, 零回归)
            ops_raw, conflict = _ops_or_full_authority()
            if conflict:
                return _emit({"ok": False, "code": "USAGE", "error": conflict}, conflict, codes["usage"])
            rebind_args = {
                "from_delegation": str(getattr(args, "from_delegation", "") or getattr(args, "delegation_id", "") or ""),
                "to_instance": str(getattr(args, "to_instance", "") or ""),
                "projects": _parse_csv_or_list(getattr(args, "projects", None)) or None,
                "allowed_ops": ops_raw or None,
                "expires_at": getattr(args, "expires_at", None),
                "owner_intent_ref": str(getattr(args, "owner_intent_ref", "") or ""),
                "no_revoke_old": bool(getattr(args, "no_revoke_old", False)),
            }
            if confirm:
                gate_args = {**{k: v for k, v in rebind_args.items() if v not in (None, "", [])}, "lang": lang}
                report = gate_two_phase(
                    "lybra_owner_delegation_rebind_dry_run", gate_args, connection_json=connection_json, token_role=token_role, lang=lang,
                    home_root=discovery_home, workspace_root=discovery_ws,
                )
                return _emit_gate(report)
            # 预演 = 本地零写入(非 Owner 一律 REBIND_REQUIRES_OWNER, 预演也不放行: 顾问不得自改绑)
            res = rebind_delegation(home, issuer_role=token_role, dry_run=True, lang=lang, **rebind_args)
            rc = codes["ok"] if res.get("ok") else codes["refused"]
            text = "\n".join(part for part in (str(res.get("message") or res.get("code") or ""), str(res.get("handoff") or "")) if part)
            return _emit(res, text, rc)

        if sub == "list":
            items = list_delegations(
                home,
                delegate_instance=getattr(args, "delegate", None),
                status=getattr(args, "status", None),
            )
            payload = {"ok": True, "home_root": str(home), "count": len(items), "delegations": items}
            if json_out:
                print(json.dumps(_strip_internal(payload), ensure_ascii=False, indent=2))
                return codes["ok"]
            if not items:
                print(delegation_text("list_empty", lang=lang))
            else:
                for it in items:
                    print(
                        f"{it.get('delegation_id')}  status={it.get('status')}  "
                        f"delegate={it.get('delegate_instance')}  projects={','.join(it.get('projects') or [])}  "
                        f"rev=r{int(it.get('revision') or 1):04d}"
                    )
            return codes["ok"]

        if sub == "show":
            did = str(getattr(args, "id", None) or getattr(args, "delegation_id", None) or "").strip()
            rec = show_delegation(home, did, include_revisions=True)
            if rec is None:
                res = {
                    "ok": False,
                    "code": "DELEGATION_NOT_FOUND",
                    "message": delegation_text("DELEGATION_NOT_FOUND", lang=lang, delegate=did or "(empty)"),
                }
                return _emit(res, res["message"], codes["refused"])
            payload = {"ok": True, "delegation": rec}
            if json_out:
                print(json.dumps(_strip_internal(payload), ensure_ascii=False, indent=2))
            else:
                print(
                    f"{rec.get('delegation_id')}  status={rec.get('status')}  "
                    f"delegate={rec.get('delegate_instance')}  projects={','.join(rec.get('projects') or [])}  "
                    f"ops={','.join(rec.get('allowed_ops') or [])}  rev=r{int(rec.get('revision') or 1):04d}"
                )
            return codes["ok"]

        if sub == "revoke":
            did = str(getattr(args, "id", None) or getattr(args, "delegation_id", None) or "").strip()
            dry_run = bool(getattr(args, "dry_run", False))
            res = revoke_delegation(
                home,
                delegation_id=did,
                reason=str(getattr(args, "reason", None) or "Owner revoked"),
                revoked_by=str(getattr(args, "actor", None) or "owner"),
                dry_run=dry_run,
                lang=lang,
            )
            rc = codes["ok"] if res.get("ok") else codes["refused"]
            return _emit(res, str(res.get("message") or res.get("code")), rc)

        print("lybra owner delegate: requires issue | list | show | revoke", file=sys.stderr)
        return codes["usage"]

    if action == "confirm":
        cid = str(getattr(args, "challenge_id", "") or "").strip()
        confirm = bool(getattr(args, "confirm", False))
        dry_run = bool(getattr(args, "dry_run", False))
        token_role = str(getattr(args, "token_role", None) or "owner").strip()
        if confirm:
            # 挑战确认 = 授权写入 → 门两跳; lybra-advisor 凭据在门侧被拒 CHALLENGE_CONFIRM_REQUIRES_OWNER
            report = gate_two_phase(
                "lybra_owner_challenge_confirm_dry_run",
                {"challenge_id": cid, "lang": lang},
                connection_json=connection_json,
                token_role=token_role,
                lang=lang,
                home_root=discovery_home,
                workspace_root=discovery_ws,
            )
            return _emit_gate(report)
        # 预演 = 本地零写入(只按 --token-role 预判; 真正的凭据核定在门)
        res = confirm_challenge(
            home,
            challenge_id=cid,
            confirmer_role=token_role,
            confirmer_actor=str(getattr(args, "actor", None) or "owner"),
            dry_run=True,
            lang=lang,
        )
        rc = codes["ok"] if res.get("ok") else codes["refused"]
        return _emit(res, str(res.get("message") or res.get("code")), rc)

    if action == "challenge":
        sub = str(getattr(args, "challenge_action", "") or "")
        if sub == "list":
            items = list_challenges(
                home,
                status=getattr(args, "status", None),
                delegate_actor=getattr(args, "delegate", None),
            )
            payload = {"ok": True, "home_root": str(home), "count": len(items), "challenges": items}
            if json_out:
                print(json.dumps(_strip_internal(payload), ensure_ascii=False, indent=2))
                return codes["ok"]
            if not items:
                print(delegation_text("challenges_empty", lang=lang))
            else:
                for it in items:
                    # 返工 F-2: challenge list 展示所属委托 / 基线修订 / 受托人
                    base = _rec_base_revision(it)
                    print(
                        f"{it.get('challenge_id')}  status={it.get('status')}  "
                        f"op={it.get('op')}  project={it.get('project')}  delegate={it.get('delegate_actor')}  "
                        f"delegation={it.get('delegation_id') or '-'}  "
                        f"base={f'r{base:04d}' if base is not None else '-'}"
                    )
            return codes["ok"]
        print("lybra owner challenge: requires list", file=sys.stderr)
        return codes["usage"]

    return codes["usage"]
