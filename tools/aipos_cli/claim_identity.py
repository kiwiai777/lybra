"""AIPOS-F308: 已认领任务的有效认领身份(effective claim identity)单源推导 + 官方只追加补正引擎 + 裸角色名判据。

背景(2026-12-14 实撞): 卡面 claimed_by / agent_instance 被写成裸角色名 `executor`(非实例名), kickoff 取 claimer / 卡面身份 charter 拉不出,
交回 / finalize / 裁决的账务动词 actor 推导分叉(有的读 claim 记录, 有的回落卡面), 补正只能改卡面(改不动原认领记录)。

本模块 = 唯一实现(声明 enums.schema claim_identity / verbs.schema verbs.lybra_queue_fix_claim_identity):
  - bare_role_name / claim_instance_refusal: 裸角色名(无点且解析到角色类)绝不是实例名, 认领入口与发卡入口同判据;
  - effective_claim_identity: kickoff / return / finalize / close / verdict 共用的有效认领身份推导,
    basis 前者优先: correction(本轮最新 claim_identity_correction, claim_id 须等于本轮最新认领记录) > claim_record > card;
  - fix_claim_identity: `lybra queue fix-claim-identity` 的全部判定与写入(只追加不可变记录, 原认领记录 / 卡面 / 分支 / 工作树一字节不动)。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

VERB = "lybra_queue_fix_claim_identity"
VERB_DECLARED_CLI = "lybra queue fix-claim-identity"
RECORD_KIND = "claim_identity_corrections"
RECORD_TYPE = "claim_identity_correction"
EVENT_TYPE = "cli_queue_fix_claim_identity"
OPERATION = "queue_fix_claim_identity"
SURFACE = "cli"
CORRECTION_PREFIX = "corr_"
BASIS_CORRECTION = "correction"
BASIS_CLAIM_RECORD = "claim_record"
BASIS_CARD = "card"
CODE_BARE_ROLE = "CLAIM_INSTANCE_INVALID"
CODE_PUBLISH_BARE_ROLE = "PUBLISH_AGENT_INSTANCE_INVALID"
_SINGLE_LINE = re.compile(r"[\r\n]")
# 卡面 / 认领记录里的身份字段读取序(声明 transitions record_authenticity.submission_identity.claim_record_fields 同序)
_CLAIM_RECORD_FIELDS = ("agent_instance", "canonical_agent_instance", "actor")
_CARD_FIELDS = ("claimed_by", "agent_instance", "assigned_to")


def claim_identity_declaration() -> dict[str, Any]:
    """enums.schema claim_identity 块(有效身份 basis / 记录 / 裸角色名判据的唯一声明)。"""
    from tools.schema_loader import load_schema

    decl = (load_schema("enums").get("claim_identity") or {})
    if not isinstance(decl, dict) or not decl.get("single_implementation"):
        raise ValueError("enums.schema.json claim_identity 未声明(AIPOS-F308)")
    return decl


def fix_claim_identity_declaration() -> dict[str, Any]:
    """verbs.schema verbs.lybra_queue_fix_claim_identity 声明(参数 / 错误码 / 退出码 / 文案)。"""
    from tools.schema_loader import load_schema
    from tools.schema_loader import SchemaLoadError

    decl = (load_schema("verbs").get("verbs") or {}).get(VERB)
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{VERB} 未声明(AIPOS-F308)")
    return decl


def fix_claim_identity_texts(lang: str | None = None) -> dict[str, Any]:
    """动词文案(缺省语言 = i18n 缺省; 与 bind_target._bind_target_texts 同一取法)。"""
    from tools.aipos_cli.i18n import surface_texts

    return dict(surface_texts(fix_claim_identity_declaration()["texts"], lang, where=f"verbs.{VERB}.texts"))


def bare_role_name(name: Any, governance_root: Path | str | None = None) -> tuple[bool, str]:
    """裸角色名判据(唯一实现): 名字无点(不是 roles.schema naming.template 三段实例名)且本身就是角色名(roles.schema 内建角色, 或门注册表
    connection.json 自定义角色; custom_roles.resolve_role_to_class 唯一解析)→ (True, 角色类); 否则 (False, "")。
    实例前缀(exec / audit / ops…)不是角色名: `exec` / `agent-01` 这类无点但非角色名的名字不在本判据内(由接入登记判)。
    注册表读不出 = RoleRegistryReadError 照抛(调用方 fail-closed)。"""
    from tools.aipos_cli.custom_roles import resolve_role_to_class

    clean = str(name or "").strip()
    if not clean or "." in clean:
        return False, ""
    klass = resolve_role_to_class(clean, governance_root)
    if klass:
        return True, str(klass)
    return False, ""


def claim_instance_refusal(governance_root: Path | str, instance: Any, *, card_frontmatter: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """认领入口(lybra queue claim 的 agent_instance)身份核验: 裸角色名 → 拒(无条件, 任何项目都不许 `executor` 这种角色名冒充实例)。
    只核裸角色名(本卡件③); 实例是否已接入 = AIPOS-F143 接入门既有判定(enrollment.instance_enrollment), 不在此重复。
    返回 {"code", "message"} 或 None(放行)。角色注册表读不出 = 拒(fail-closed, 原因入 message)。"""
    from tools.aipos_cli.custom_roles import RoleRegistryReadError

    root = Path(governance_root)
    name = str(instance or "").strip()
    if not name:
        return None
    try:
        is_bare, role_class = bare_role_name(name, root)
    except (RoleRegistryReadError, ValueError, OSError) as exc:
        return {"code": CODE_BARE_ROLE, "message": f"AIPOS-F308 认领实例身份不可判(角色注册表读不出, fail-closed): {exc}"}
    if is_bare:
        return {"code": CODE_BARE_ROLE, "message": bare_role_message(name, role_class)}
    return None


def bare_role_message(name: str, role_class: str) -> str:
    """裸角色名拒因原文(认领入口 / 发卡入口共用; 出口点名补正动词)。"""
    from tools.schema_loader import get_role_naming_template

    return (f"AIPOS-F308 {CODE_BARE_ROLE}: {name!r} 是裸角色名(角色类 {role_class}), 不是实例名——认领实例 / 发卡 agent_instance 须写本项目"
            f"已接入实例的完整实例名(roles.schema naming.template {get_role_naming_template()})。出口: 发卡侧把 assigned_to / agent_instance 改写为"
            f"已接入实例后重发; 已认领错名的卡由 Owner 流程补正: lybra queue fix-claim-identity --task-id <ID> --target-instance <已接入实例> "
            f"--reason <原因> --actor <Owner 实例> --dry-run(核对后 --confirm)")


_SEAL_FIELDS = ("correction_id", "task_id", "original_claim_id", "original_instance", "target_instance", "actor", "request_id", "reason",
                "corrected_at", "project", "authorization_kind", "authorization_ref", "authorization_path", "authorization_sha256",
                "worktree_path", "worktree_branch")


def compute_correction_seal(fields: dict[str, Any]) -> str:
    """补正记录封印(声明 enums claim_identity.record.seal_domain): 关键字段排序 JSON 的 SHA-256; 读入复核同一函数。"""
    domain = str(claim_identity_declaration().get("record", {}).get("seal_domain") or "")
    if not domain:
        raise ValueError("enums.schema.json claim_identity.record.seal_domain 未声明")
    payload = {key: str(fields.get(key) or "") for key in _SEAL_FIELDS}
    canonical = domain + "|" + json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _valid_iso(value: Any) -> bool:
    from datetime import datetime

    text = str(value or "").strip()
    if not text:
        return False
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def correction_authenticity_problem(fm: dict[str, Any] | None, filename: str) -> str:
    """门生补正记录真实性判据(transitions record_authenticity.gate_markers.claim_identity_correction): 文件名前缀 corr_、record_type /
    correction_id(= 文件名 stem)/ corrected_at / event_type / surface / operation 逐项相等、evidence_chain_seal = 封印重算。返回问题描述, "" = 真实。"""
    if not isinstance(fm, dict):
        return "frontmatter 读不出"
    if not filename.startswith(CORRECTION_PREFIX) or not filename.endswith(".md"):
        return "文件名无门生前缀 corr_"
    if str(fm.get("record_type") or "").strip() != RECORD_TYPE:
        return "record_type 不是 claim_identity_correction"
    cid = str(fm.get("correction_id") or "").strip()
    if cid != filename[:-3] or not cid.startswith(CORRECTION_PREFIX):
        return "correction_id 与文件名不符"
    if not _valid_iso(fm.get("corrected_at")):
        return "corrected_at 缺或非 ISO 时刻"
    for key, expected in (("event_type", EVENT_TYPE), ("surface", SURFACE), ("operation", OPERATION)):
        if str(fm.get(key) or "").strip() != expected:
            return f"{key} != {expected}"
    for key in ("task_id", "original_claim_id", "target_instance", "original_instance"):
        if not str(fm.get(key) or "").strip():
            return f"{key} 缺"
    try:
        expected_seal = compute_correction_seal(fm)
    except (ValueError, OSError) as exc:
        return f"封印不可重算({exc})"
    if str(fm.get("evidence_chain_seal") or "").strip() != expected_seal:
        return "evidence_chain_seal 与封印重算不符"
    return ""


def read_claim_identity_corrections(governance_root: Path | str, task_id: str, *, floor: tuple[str, int] | None = None,
                                    in_round_only: bool = True) -> list[dict[str, Any]]:
    """该卡补正记录目录下的全部文件(新→旧: 文件名时刻降序, 同刻按写入时刻), 每项 = 记录 frontmatter + _path / _forged / _problem / _in_round。
    目录内任何非门生(前缀 / 标记 / 封印任一不符)文件都列 为 forged(调用方 fail-closed), 读不出 frontmatter 同样按 forged。只读。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError
    from tools.aipos_cli.next_resolver import in_round, record_stamp
    from tools.aipos_cli.record_writer import record_dir

    directory = record_dir(Path(governance_root), RECORD_KIND, task_id)
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or not path.is_file():
            continue
        problem = "" if path.suffix == ".md" and not path.is_symlink() else "非 .md 普通文件或符号链接"
        fm: dict[str, Any] = {}
        if not problem:
            try:
                from tools.aipos_cli.frontmatter import require_frontmatter

                fm = dict(require_frontmatter(path)[0])
            except (FrontmatterReadError, OSError, ValueError) as exc:
                problem = f"frontmatter 读不出({exc})"
        if not problem:
            problem = correction_authenticity_problem(fm, path.name)
        items.append({**fm, "_path": path, "_forged": bool(problem), "_problem": problem,
                      "_in_round": in_round(path, floor) if floor is not None or in_round_only else True,
                      "_stamp": record_stamp(path) or ""})
    items.sort(key=lambda item: (item["_stamp"], item["_path"].stat().st_mtime_ns), reverse=True)
    return items


def _first(fields: dict[str, Any], keys: tuple[str, ...]) -> tuple[str, str]:
    for key in keys:
        value = str(fields.get(key) or "").strip()
        if value:
            return value, key
    return "", ""


def effective_claim_identity(governance_root: Path | str | None, task_id: str, card_frontmatter: dict[str, Any] | None = None, *,
                             records: dict[str, Any] | None = None, allow_card_fallback: bool = False) -> dict[str, Any]:
    """已认领任务的有效认领身份(唯一推导; kickoff / return / finalize / close / verdict 同读)。

    basis 前者优先(声明 enums claim_identity.basis):
      correction    = 本轮最新、门生真实、original_claim_id == 本轮最新认领记录 claim_id 的补正记录的 target_instance;
      claim_record  = 本轮最新门生 claim 记录的 agent_instance / canonical_agent_instance / actor(序同声明);
      card          = 卡面 claimed_by / agent_instance / assigned_to —— 只读派生(kickoff)允许回落(allow_card_fallback=True);
                      账务动词(return / finalize / close / verdict)禁回落(缺省 False: instance="")。
    返回 {instance, source, basis, original_claim_id, original_instance, claim_record_path, correction_id, correction_path,
          correction, stale_corrections, forged}。伪造 / 过期补正不参与判定但列出(forged = 无门生标记或封印不符的文件路径)。
    records = next_resolver._read_task_records 结果(可选; 带最新认领记录 / 轮界 / 补正记录时不再读盘)。卡 / 记录读不出 = 上抛(fail-closed)。"""
    from tools.aipos_cli.next_resolver import _read_task_records, round_floor

    root = Path(governance_root).expanduser().resolve() if governance_root else None
    tid = str(task_id or "").strip()
    fm = dict(card_frontmatter or {})
    recs: dict[str, Any] = {}
    if isinstance(records, dict) and "latest_claim" in records:
        recs = dict(records)
    elif root is not None and tid:
        recs = dict(_read_task_records(root, tid))
    latest_claim = dict(recs.get("latest_claim") or {})
    claim_id = str(latest_claim.get("claim_id") or "").strip()
    original_instance, _claim_key = _first(latest_claim, _CLAIM_RECORD_FIELDS)
    claim_path = recs.get("latest_claim_path")
    corrections = recs.get("claim_identity_corrections")
    if corrections is None and root is not None and tid:
        floor = recs["round_floor"] if "round_floor" in recs else round_floor(root, tid)
        corrections = read_claim_identity_corrections(root, tid, floor=floor)
    items = [dict(item) for item in (corrections or [])]
    result: dict[str, Any] = {
        "instance": "", "source": "", "basis": None,
        "original_claim_id": claim_id, "original_instance": original_instance,
        "claim_record_path": str(claim_path) if claim_path else None,
        "correction_id": "", "correction_path": None, "correction": None,
        "stale_corrections": [], "forged": [str(item.get("_path")) for item in items if item.get("_forged")],
    }
    live = [item for item in items if not item.get("_forged")]
    matched = next((item for item in live if item.get("_in_round", True) and str(item.get("original_claim_id") or "").strip() == claim_id
                    and (not tid or str(item.get("task_id") or "").strip() == tid)), None)
    result["stale_corrections"] = [str(item.get("correction_id") or "") for item in live if item is not matched]
    if matched is not None:
        path = Path(str(matched.get("_path")))
        result.update(instance=str(matched.get("target_instance") or "").strip(), source=f"{BASIS_CORRECTION}:{path.name}",
                      basis=BASIS_CORRECTION, correction_id=str(matched.get("correction_id") or ""),
                      correction_path=str(path), correction=matched)
        return result
    if original_instance:
        result.update(instance=original_instance, source=f"{BASIS_CLAIM_RECORD}:{Path(str(claim_path)).name if claim_path else '(记录)'}",
                      basis=BASIS_CLAIM_RECORD)
        return result
    if allow_card_fallback:
        instance, key = _first(fm, _CARD_FIELDS)
        if instance:
            result.update(instance=instance, source=f"{BASIS_CARD}:{key}", basis=BASIS_CARD)
    return result



def _owner_authorization(root: Path, *, actor: str, project: str, connection_json: str | Path | None, token_role: str | None) -> dict[str, Any] | None:
    """Owner 凭据路径: --token-role owner 且 connection.json 里 actor 实例的条目确为 owner 角色(非 retired、有 token 值; 只按名引用, 不回显),
    且 actor 解析为 Owner 角色类(roles.schema roles[].role_class == owner_delegation.owner_role_class)。不成立 = None(转信封路径)。"""
    from tools.aipos_cli.custom_roles import resolve_instance_role_class
    from tools.aipos_cli.owner_delegation import is_owner_credential
    from tools.aipos_cli.token_resolver import TokenResolutionError, load_connection_tokens, select_token_entry

    if str(token_role or "").strip() != "owner":
        return None
    try:
        parsed = resolve_instance_role_class(actor, root, required=True)
        if not is_owner_credential(role=parsed[1]):
            return None
        from tools.aipos_cli.enrollment import _governance_connection

        path = Path(connection_json) if connection_json else _governance_connection(root)  # 既有原语, 不另拼 .lybra 路径(AIPOS-F106 件④)
        entry = select_token_entry(load_connection_tokens(path), role="owner", agent_instance=actor, project=project or None)
    except (TokenResolutionError, ValueError, OSError):
        return None
    if str(entry.get("role") or "").strip() != "owner" or str(entry.get("agent_instance") or "").strip() != actor:
        return None
    return {"authorization_kind": "owner_credential", "authorization_ref": f"owner:{actor}", "authorization_path": str(path),
            "authorization_sha256": ""}


def _caller_authorization(root: Path, *, actor: str, project: str, task_id: str, card_fm: dict[str, Any], envelope: str | None, now: Any,
                          token_role: str | None, connection_json: str | Path | None, texts: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """调用方授权(Owner 凭据, 或经门 Owner 授权流程: 本项目授权 / 信封经 artifact_ingest._verify_target_binding_actor 唯一判定)。
    返回 (授权记录字段, 拒因); 两者皆空 = 未授权(调用方按 CLAIM_IDENTITY_UNAUTHORIZED 拒, 零写入)。"""
    from tools.aipos_cli.artifact_ingest import _verify_target_binding_actor

    owner = _owner_authorization(root, actor=actor, project=project, connection_json=connection_json, token_role=token_role)
    if owner is not None:
        return owner, None
    bridge = {"err_cross_project": str(texts["err_actor_cross_project"]), "err_unauthorized": str(texts["err_unauthorized"])}
    auth, error = _verify_target_binding_actor(root, actor=actor, project_name=project, task_id=task_id, card_fm=card_fm, envelope=envelope,
                                               now=now, texts=bridge)
    if auth is None:
        return None, str(error or texts["err_unauthorized"]).format(actor=actor, project=project or "(unknown)", task_id=task_id)
    return auth, None


def _original_scope_problem(root: Path, *, claim: dict[str, Any], target: str, role_name: str, card_fm: dict[str, Any], task_id: str, project: str,
                            now: Any) -> tuple[str, dict[str, Any]]:
    """目标实例是否仍在原认领所依据的授权范围内(autonomy_policy.select_envelope 唯一判定; 原认领 owner_policy_ref 无授权引用 = 不适用)。

    AIPOS-F308R P0: 原认领引用**项目授权**(project_authorization)时, 执行 / 审计实例不是车道 drivers(车道登记的是驱动方 advisor / audit 派发实例),
    按目标实例判会让所有真实授权卡误拒 CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE。故:
      - 授权有效性(撤销 / 未生效 / 到期 / 项目)与车道 + 任务类型覆盖按**驱动方身份**判(驱动方 = claim 记录 submitted_by → 卡面派发顾问
        card_dispatch_advisor: created_by → draft_created_by; 驱动方身份集合 = autonomy_policy.driver_envelope_identities 唯一构造);
      - 目标实例主机(实例名 host 段, 与 autonomy_policy.card_host 同一解析)须 ∈ 授权 hosts(hosts 非空且不含 * 时); 越界 = 拒。
    原认领引用旧信封(owner_autonomy_policy): 目标实例或驱动方身份被覆盖即可(信封 agent_or_role 写驱动方, 原按目标判同样误拒)。
    驱动方身份不可推导 / 不可判 = 拒(fail-closed)。返回 (问题描述, 视图)。"""
    from tools.aipos_cli.autonomy_policy import driver_envelope_identities, is_authorization_id, policies_dir, select_envelope
    from tools.aipos_cli.custom_roles import RoleRegistryReadError, UnknownRoleClass, resolve_instance_role_class
    from tools.aipos_cli.enrollment import card_dispatch_advisor
    from tools.aipos_cli.handoff_takeover import seat_identities
    from tools.aipos_cli.naming_profile import parse_instance_name

    ref = str(claim.get("owner_policy_ref") or "").strip()
    view: dict[str, Any] = {"policy_ref": ref or None, "applicable": False}
    envelope_file = (policies_dir(root) / f"{ref}.md").is_file() if ref else False
    if not ref or not (envelope_file or is_authorization_id(root, ref)):
        return "", view
    view["applicable"] = True
    task_obj = {"task_id": task_id, "task_mode": str(card_fm.get("task_mode") or ""), "project": project,
                "reviewed_task_id": str(card_fm.get("reviewed_task_id") or ""), "lane": card_fm.get("lane") if isinstance(card_fm.get("lane"), dict) else {}}
    target_identities: list[tuple[str, str, str | None]] = [(target, target, role_name)]
    driver = next((str(value or "").strip() for value in (claim.get("submitted_by"), card_dispatch_advisor(card_fm)) if str(value or "").strip()), "")
    view["driver"] = driver or None
    driver_identities: list[tuple[str, str, str | None]] = []
    if driver:
        try:
            driver_identities = (driver_envelope_identities(driver, *resolve_instance_role_class(driver, root, required=True))
                                 + seat_identities(root, actor=driver, task_id=task_id))  # AIPOS-F353: 受托的总顾问代认领的卡
        except (RoleRegistryReadError, UnknownRoleClass, ValueError, OSError) as exc:
            return f"原认领授权 {ref} 的驱动方 {driver!r} 身份不可判(fail-closed): {exc}", view
    if envelope_file:
        view["ref_kind"] = "owner_autonomy_policy"  # 原认领引用的授权类型(不进记录 / 封印; 封印字段 authorization_kind 取调用方授权 auth)
        policy, reasons = select_envelope(root, identities=target_identities + driver_identities, task=task_obj, policy_id=ref, now=now)
        if policy is None:
            view["reasons"] = [str(r) for r in reasons]
            return "; ".join(str(r) for r in reasons) or "原认领信封不覆盖目标实例", view
        view["policy_id"] = str(policy.get("policy_id") or "")
        return "", view
    view["ref_kind"] = "project_authorization"
    if not driver_identities:
        return f"原认领依据项目授权 {ref}, 但驱动方身份不可推导(claim 记录无 submitted_by, 卡面无 created_by / draft_created_by)", view
    policy, reasons = select_envelope(root, identities=driver_identities, task=task_obj, policy_id=ref, now=now)
    if policy is None:
        view["judged_by"] = "driver"
        view["reasons"] = [str(r) for r in reasons]
        return "; ".join(str(r) for r in reasons) or "原认领授权已失效或不覆盖本卡车道", view
    view["judged_by"] = "driver"
    view["policy_id"] = str(policy.get("policy_id") or policy.get("authorization_id") or "")
    hosts = [str(h).strip() for h in (policy.get("hosts") or []) if str(h).strip()]
    target_host = str((parse_instance_name(target) or {}).get("host") or "").strip()
    view["hosts"], view["target_host"] = hosts, target_host
    if hosts and "*" not in hosts and target_host not in hosts:
        return f"目标实例 {target} 的主机 {target_host or '(不可解析)'} 不在原认领授权 {ref} 的 hosts {hosts} 内", view
    return "", view


def _worktree_binding(root: Path, task_id: str, card_fm: dict[str, Any]) -> dict[str, Any]:
    """原分支与工作树的只读核验视图(不建、不改、不 checkout): 路径 / 是否存在 / 当前分支或 detached / HEAD; 卡不建工作树 = needs_worktree False。"""
    import subprocess

    from tools.aipos_cli.next_resolver import card_branch_name, card_workstation_view

    try:
        view = card_workstation_view(root, task_id, card_fm)
    except (ValueError, OSError) as exc:
        return {"needs_worktree": None, "path": None, "branch": None, "state": f"不可推导({exc})"}
    if not view.get("worktree_path"):
        return {"needs_worktree": False, "path": None, "branch": None, "state": "卡不建工作树" if not view.get("worktree_refusal") else "路径不可推导"}
    path = Path(str(view["worktree_path"]))
    branch = card_branch_name(task_id)
    state = "missing"
    head = None
    if path.is_dir() and (path / ".git").exists():
        def _git(*args: str) -> str:
            try:
                return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=20, check=False).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                return ""
        current = _git("symbolic-ref", "--short", "--quiet", "HEAD")
        head = _git("rev-parse", "HEAD") or None
        state = "branch_match" if current == branch else ("detached" if not current else f"branch_mismatch:{current}")
    return {"needs_worktree": True, "path": str(path), "exists": path.is_dir(), "branch": branch, "head": head, "state": state}


def _credential_like(text: str) -> bool:
    """原因里疑似凭据(长 hex / base64 串、Bearer、token=、带口令连接串)→ 拒写入(报告与记录不写明文凭据, AIPOS-F242 同口径)。"""
    return bool(re.search(r"(?i)bearer\s+\S+|(?:token|secret|password|passwd|api[_-]?key)\s*[:=]\s*\S+|://[^/\s:]+:[^@\s]+@|[A-Fa-f0-9]{32,}", text))


def fix_claim_identity(governance_root: Path | str, *, task_id: str, target_instance: str, reason: str, actor: str, request_id: str | None = None,
                       owner_authorization_ref: str | None = None, token_role: str | None = None, connection_json: str | Path | None = None,
                       dry_run: bool = True, lang: str | None = None, now: Any = None) -> dict[str, Any]:
    """`lybra queue fix-claim-identity` 唯一实现(声明 verbs.lybra_queue_fix_claim_identity): 全部 fail-closed 校验通过后只追加不可变
    claim_identity_correction 记录(预演零写入; 同 request_id 同目标重放 = 幂等; 同 request_id 不同目标 = 冲突拒; 目标已生效 = 零写入)。
    校验序: 治理根 / 参数 / 卡存在且 claimed / 跨项目 / loop 在途 / 目标实例(合模板、非裸角色名、已接入、角色类、执行模式、原授权范围)/
    调用方授权 / 伪造记录 / request_id 冲突。原认领记录、卡面、分支、工作树一字节不动。落账由 CLI 薄壳经 governance_commit 完成。"""
    import contextlib

    from tools.aipos_cli.clock import judged_now, utc_now
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.task_loader import AmbiguousTaskCard
    from tools.aipos_cli.next_resolver import _find_task_in_queue
    from tools.aipos_cli.verb_contract import declared_exit_code
    from tools.aipos_cli.workspace_config import exclusive_flock, read_project_json

    effective_lang = str(lang or "").strip() or resolve_language()
    texts = fix_claim_identity_texts(effective_lang)
    root = Path(governance_root)
    eval_now = now or judged_now(utc_now)
    actor_str = str(actor or "").strip()
    target = str(target_instance or "").strip()
    request = str(request_id or "").strip()
    base: dict[str, Any] = {
        "task_id": task_id, "actor": actor_str or None, "dry_run": bool(dry_run), "wrote": False, "idempotent_replay": False,
        "already_effective": False, "target_instance": target, "original": None, "effective": None, "role": None, "authorization": None,
        "auth_scope": None, "worktree": None, "correction_id": None, "record_path": None, "reason_text": str(reason or "").strip(),
    }

    def refuse(code: str, message: str, *, exit_key: str = "rejected") -> dict[str, Any]:
        return {**base, "ok": False, "verdict": "BLOCK", "error_code": code, "reason": message, "reasons": [message],
                "exit_key": exit_key, "exit_code": declared_exit_code(VERB, exit_key)}

    if not actor_str:
        return refuse("CLAIM_IDENTITY_REASON_REQUIRED", str(texts["err_actor_required"]), exit_key="usage")
    reason_text = str(reason or "").strip()
    if not reason_text or _SINGLE_LINE.search(reason_text):
        return refuse("CLAIM_IDENTITY_REASON_REQUIRED", str(texts["err_reason_required"]), exit_key="usage")
    if _credential_like(reason_text):
        return refuse("CLAIM_IDENTITY_REASON_REQUIRED", str(texts["err_reason_required"]) + "(原因里疑似凭据, 不写记录)", exit_key="usage")
    if not (root / "project.json").is_file():
        return refuse("CLAIM_IDENTITY_GOVERNANCE_UNRESOLVED", str(texts["err_governance_unresolved"]).format(detail=f"{root}/project.json 不存在"),
                      exit_key="not_found")
    try:
        card_path, queue_state = _find_task_in_queue(root, task_id)
    except AmbiguousTaskCard as exc:
        return refuse("CLAIM_IDENTITY_CARD_NOT_CLAIMED", str(texts["err_card_not_claimed"]).format(task_id=task_id, status=f"多义: {exc}"), exit_key="not_found")
    if card_path is None:
        return refuse("CLAIM_IDENTITY_CARD_NOT_CLAIMED", str(texts["err_card_not_claimed"]).format(task_id=task_id, status="(不存在)"), exit_key="not_found")
    with contextlib.ExitStack() as stack:
        if not dry_run:
            handle = stack.enter_context(open(card_path, "r", encoding="utf-8"))
            stack.enter_context(exclusive_flock(handle))
        try:
            card_fm = dict(require_frontmatter(card_path)[0])
        except (FrontmatterReadError, OSError, ValueError) as exc:
            return refuse("CLAIM_IDENTITY_CARD_NOT_CLAIMED", f"{task_id}: 卡 frontmatter 读不出({exc})")
        project = str(read_project_json(root).get("project") or "").strip()
        card_project = str(card_fm.get("project") or "").strip()
        if not project or (card_project and card_project != project):
            return refuse("CLAIM_IDENTITY_CROSS_PROJECT", str(texts["err_cross_project"]).format(task_id=task_id, card_project=card_project or "(缺)",
                                                                                                 project=project or "(缺)"))
        if queue_state != "claimed":
            return refuse("CLAIM_IDENTITY_CARD_NOT_CLAIMED", str(texts["err_card_not_claimed"]).format(task_id=task_id, status=queue_state))
        return _fix_claim_identity_checked(root, card_path, card_fm, task_id=task_id, target=target, reason=reason_text, actor=actor_str, request=request,
                                           envelope=str(owner_authorization_ref or "").strip() or None, token_role=token_role,
                                           connection_json=connection_json, dry_run=bool(dry_run), project=project, now=eval_now, texts=texts,
                                           base=base, refuse=refuse)


def _fix_claim_identity_checked(root: Path, card_path: Path, card_fm: dict[str, Any], *, task_id: str, target: str, reason: str, actor: str,
                                request: str, envelope: str | None, token_role: str | None, connection_json: str | Path | None, dry_run: bool,
                                project: str, now: Any, texts: dict[str, Any], base: dict[str, Any], refuse: Any) -> dict[str, Any]:
    """fix_claim_identity 的判定主体(卡已定位且 claimed、项目一致之后)。"""
    from tools.aipos_cli.audit_derivation import is_audit_card
    from tools.aipos_cli.custom_roles import RoleRegistryReadError, UnknownRoleClass, resolve_instance_role_class
    from tools.aipos_cli.enrollment import instance_enrollment
    from tools.aipos_cli.execution_division import _strict_refusal
    from tools.aipos_cli.frontmatter import FrontmatterReadError
    from tools.aipos_cli.loop_run_record import LoopRunRecordError, card_in_transit
    from tools.aipos_cli.naming_profile import parse_instance_name
    from tools.aipos_cli.next_resolver import _read_task_records
    from tools.schema_loader import SchemaLoadError

    try:
        transit = card_in_transit(root, task_id)
    except (LoopRunRecordError, SchemaLoadError, OSError, ValueError) as exc:
        return refuse("CLAIM_IDENTITY_LOOP_ACTIVE", f"{task_id}: 在途判定读不出({exc}), fail-closed")
    if transit.get("in_transit"):
        live = ", ".join(f"{item.get('kind')}:{item.get('run_id') or item.get('pid') or ''}" for item in transit.get("live") or [])
        return refuse("CLAIM_IDENTITY_LOOP_ACTIVE", str(texts["err_loop_active"]).format(task_id=task_id, detail=live or "在途"))
    try:
        records = _read_task_records(root, task_id)
    except (FrontmatterReadError, ValueError, OSError) as exc:
        return refuse("CLAIM_IDENTITY_CARD_NOT_CLAIMED", f"{task_id}: 认领记录读不出({exc})")
    corrections = list(records.get("claim_identity_corrections") or [])
    forged = [str(item.get("_path")) for item in corrections if item.get("_forged")]
    if forged:
        return refuse("CLAIM_IDENTITY_FORGED_RECORD", str(texts["err_forged_record"]).format(paths=", ".join(forged)))
    current = effective_claim_identity(root, task_id, card_fm, records=records)
    base["original"] = {"claim_id": current["original_claim_id"], "instance": current["original_instance"], "path": current["claim_record_path"]}
    base["effective"] = {"instance": current["instance"], "source": current["source"], "basis": current["basis"]}
    try:
        is_bare, _role_class = bare_role_name(target, root)
        if is_bare:  # 裸角色名: 与发卡 / 认领门同一码(CLAIM_INSTANCE_INVALID), 比形不合更具体
            return refuse("CLAIM_INSTANCE_INVALID", bare_role_message(target, _role_class))
        if not parse_instance_name(target):
            return refuse("CLAIM_IDENTITY_TARGET_INVALID", str(texts["err_target_invalid"]).format(instance=target or "(空)"))
        card_class = "auditor" if is_audit_card(task_id, card_fm) else "executor"
        role_name, role_class = resolve_instance_role_class(target, root, required=True)
        status = instance_enrollment(root, target)
    except (RoleRegistryReadError, UnknownRoleClass, ValueError, OSError) as exc:
        return refuse("CLAIM_IDENTITY_INSTANCE_NOT_ENROLLED", f"{target}: 实例身份不可判(接入登记 / 注册表读不出, fail-closed): {exc}")
    base["role"] = {"name": role_name, "class": role_class}
    if not status["enrolled"]:
        return refuse("CLAIM_IDENTITY_INSTANCE_NOT_ENROLLED", str(texts["err_instance_not_enrolled"]).format(instance=target))
    base["role"]["enrolled_via"] = str(status.get("via") or "")
    if role_class != card_class:
        return refuse("CLAIM_IDENTITY_ROLE_MISMATCH", str(texts["err_role_mismatch"]).format(instance=target, role_class=role_class, card_class=card_class))
    try:
        division = _strict_refusal(root, card_fm, stage="return", actor=target)
    except (ValueError, OSError) as exc:
        return refuse("CLAIM_IDENTITY_EXECUTION_MODE_MISMATCH", f"{target}: 执行模式不可判(fail-closed): {exc}")
    if division is not None and division.get("code") != "EXECUTOR_TASK_MODE_UNKNOWN":
        return refuse("CLAIM_IDENTITY_EXECUTION_MODE_MISMATCH", str(texts["err_execution_mode_mismatch"]).format(instance=target, detail=division.get("message")))
    claim = dict(records.get("latest_claim") or {})
    scope_problem, scope_view = _original_scope_problem(root, claim=claim, target=target, role_name=role_name, card_fm=card_fm, task_id=task_id,
                                                        project=project, now=now)
    base["auth_scope"] = scope_view
    if scope_problem:
        return refuse("CLAIM_IDENTITY_OUT_OF_AUTH_SCOPE", str(texts["err_out_of_auth_scope"]).format(instance=target, detail=scope_problem))
    return _fix_claim_identity_authorized(root, card_path, card_fm, records=records, current=current, task_id=task_id, target=target, reason=reason,
                                          actor=actor, request=request, envelope=envelope, token_role=token_role, connection_json=connection_json,
                                          dry_run=dry_run, project=project, now=now, texts=texts, base=base, refuse=refuse)


def _fix_claim_identity_authorized(root: Path, card_path: Path, card_fm: dict[str, Any], *, records: dict[str, Any], current: dict[str, Any],
                                   task_id: str, target: str, reason: str, actor: str, request: str, envelope: str | None, token_role: str | None,
                                   connection_json: str | Path | None, dry_run: bool, project: str, now: Any, texts: dict[str, Any],
                                   base: dict[str, Any], refuse: Any) -> dict[str, Any]:
    """调用方授权 → request_id 冲突 / 幂等重放 / 目标已生效 → 预演视图或追加记录(只追加, 不改任何既有字节)。"""
    from tools.aipos_cli.record_writer import record_dir, render_markdown
    from tools.aipos_cli.verb_contract import declared_exit_code

    auth, auth_error = _caller_authorization(root, actor=actor, project=project, task_id=task_id, card_fm=card_fm, envelope=envelope, now=now,
                                             token_role=token_role, connection_json=connection_json, texts=texts)
    if auth is None:
        return refuse("CLAIM_IDENTITY_UNAUTHORIZED", str(auth_error or ""), exit_key="unauthorized")
    base["authorization"] = auth
    base["worktree"] = _worktree_binding(root, task_id, card_fm)
    corrections = [item for item in (records.get("claim_identity_corrections") or []) if not item.get("_forged")]
    same_request = [item for item in corrections if request and str(item.get("request_id") or "").strip() == request]
    if same_request and any(str(item.get("target_instance") or "").strip() != target for item in same_request):
        return refuse("CLAIM_IDENTITY_REQUEST_CONFLICT", str(texts["err_request_conflict"]).format(
            request_id=request, existing=str(same_request[0].get("target_instance") or ""), instance=target))
    if same_request:
        hit = same_request[0]
        return {**base, "ok": True, "verdict": "PASS", "idempotent_replay": True, "wrote": False, "correction_id": str(hit.get("correction_id") or ""),
                "record_path": str(hit.get("_path") or ""), "reason": str(texts["status_replayed"]), "exit_key": "ok", "exit_code": declared_exit_code(VERB, "ok")}
    if current["basis"] == BASIS_CORRECTION and current["instance"] == target:
        return {**base, "ok": True, "verdict": "PASS", "already_effective": True, "wrote": False, "correction_id": current["correction_id"],
                "record_path": current["correction_path"], "reason": str(texts["status_already_effective"]), "exit_key": "ok",
                "exit_code": declared_exit_code(VERB, "ok")}
    if current["instance"] == target and current["basis"] == BASIS_CLAIM_RECORD:
        return {**base, "ok": True, "verdict": "PASS", "already_effective": True, "wrote": False, "reason": str(texts["status_already_effective"]),
                "exit_key": "ok", "exit_code": declared_exit_code(VERB, "ok")}
    if dry_run:
        return {**base, "ok": True, "verdict": "PASS", "wrote": False, "reason": str(texts["status_preview"]), "exit_key": "ok",
                "exit_code": declared_exit_code(VERB, "ok"), "preview_record_dir": str(record_dir(root, RECORD_KIND, task_id))}
    card_rel = card_path.resolve().relative_to(root.resolve()).as_posix()
    frontmatter: dict[str, Any] = {
        "record_type": RECORD_TYPE, "event_type": EVENT_TYPE, "task_id": task_id, "task_path": card_rel, "surface": SURFACE, "operation": OPERATION,
        "actor": actor, "request_id": request, "reason": reason, "original_claim_id": current["original_claim_id"],
        "original_instance": current["original_instance"], "target_instance": target, "project": project, "role_name": base["role"]["name"],
        "role_class": base["role"]["class"], "authorization_kind": auth["authorization_kind"], "authorization_ref": auth["authorization_ref"],
        "authorization_path": auth["authorization_path"], "authorization_sha256": auth["authorization_sha256"],
        "worktree_path": str((base["worktree"] or {}).get("path") or ""), "worktree_branch": str((base["worktree"] or {}).get("branch") or ""),
        "worktree_state": str((base["worktree"] or {}).get("state") or ""),
    }
    record_path, correction_id, seal = _write_immutable_correction(record_dir(root, RECORD_KIND, task_id), frontmatter=frontmatter, now=now)
    verified = read_claim_identity_corrections(root, task_id, in_round_only=False)
    match = next((item for item in verified if str(item.get("correction_id") or "") == correction_id and not item.get("_forged")), None)
    if match is None:
        return {**base, "ok": False, "verdict": "BLOCK", "wrote": True, "correction_id": correction_id, "record_path": str(record_path),
                "error_code": "CLAIM_IDENTITY_FORGED_RECORD", "reason": "写入后回读核验失败", "reasons": ["写入后回读核验失败"],
                "exit_key": "rejected", "exit_code": declared_exit_code(VERB, "rejected")}
    return {**base, "ok": True, "verdict": "PASS", "wrote": True, "correction_id": correction_id, "record_path": str(record_path), "seal": seal,
            "reason": str(texts["status_written"]), "exit_key": "ok", "exit_code": declared_exit_code(VERB, "ok")}


def _write_immutable_correction(target_dir: Path, *, frontmatter: dict[str, Any], now: Any) -> tuple[Path, str, str]:
    """只追加不可变补正记录(tmp + O_EXCL + fsync + os.link, 撞名换 short 重试; 式样同 artifact_ingest._write_immutable_target_binding)。
    永不覆盖既有文件。"""
    from tools.aipos_cli.clock import file_slug, iso_z
    from tools.aipos_cli.record_writer import render_markdown

    target_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = file_slug("compact", now)
    corrected_at = iso_z(now)
    short = secrets.token_hex(4)
    for attempt in range(8):
        cid = f"{CORRECTION_PREFIX}{ts_slug}_{short}"
        fm = {**frontmatter, "correction_id": cid, "corrected_at": corrected_at}
        fm["evidence_chain_seal"] = compute_correction_seal(fm)
        content = render_markdown(fm, _correction_body(fm)).encode("utf-8")
        target = target_dir / f"{cid}.md"
        tmp = target_dir / f".{cid}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(str(tmp), str(target))
            return target, cid, str(fm["evidence_chain_seal"])
        except FileExistsError:
            short = secrets.token_hex(4)
            if attempt == 7:
                raise
        finally:
            if tmp.exists():
                tmp.unlink()
    raise OSError(f"Failed to allocate unique claim_identity_correction record in {target_dir}")


def _correction_body(fm: dict[str, Any]) -> str:
    return (f"# Claim Identity Correction: {fm['correction_id']}\n\n"
            f"## Summary\n\n"
            f"- Task `{fm['task_id']}` was claimed under instance `{fm['original_instance'] or '(unknown)'}` (claim `{fm['original_claim_id'] or '(none)'}`).\n"
            f"- Effective claim identity is corrected to `{fm['target_instance']}` by `{fm['actor']}` through the `{SURFACE}` CLI correction surface.\n"
            f"- Reason: {fm['reason']}\n\n"
            f"## Boundary\n\n"
            f"This record is append-only provenance. It does not alter the original claim record, the task card, the card branch or the worktree.\n")


def _render_fix_claim_identity(result: dict[str, Any], lang: str) -> str:
    """非 JSON 输出: 状态行 + 原认领 / 当前有效 / 目标 / 角色 / 授权 / 工作树绑定 / 记录 / 落账(标签读动词文案, zh / en 同占位集)。"""
    texts = fix_claim_identity_texts(lang)
    lines = [f"[{result.get('verdict')}] {result.get('reason')}"]
    if result.get("error_code"):
        lines.append(f"error_code: {result['error_code']}")
    original, effective = result.get("original") or {}, result.get("effective") or {}
    if original:
        lines.append(str(texts["lbl_original"]).format(instance=original.get("instance") or texts["lbl_none"], claim_id=original.get("claim_id") or "-",
                                                       path=original.get("path") or "-"))
    if effective:
        lines.append(str(texts["lbl_effective"]).format(instance=effective.get("instance") or texts["lbl_none"], basis=effective.get("basis") or "-"))
    lines.append(str(texts["lbl_target"]).format(instance=result.get("target_instance") or "-"))
    role = result.get("role") or {}
    if role:
        lines.append(str(texts["lbl_role"]).format(name=role.get("name"), **{"class": role.get("class")}, card_class=role.get("card_class")))
    auth = result.get("authorization") or {}
    if auth:
        lines.append(str(texts["lbl_auth"]).format(kind=auth.get("authorization_kind"), ref=auth.get("authorization_ref")))
    worktree = result.get("worktree") or {}
    if worktree:
        lines.append(str(texts["lbl_worktree"]).format(path=worktree.get("path") or "-", branch=worktree.get("branch") or "-", state=worktree.get("state")))
    if result.get("record_path"):
        lines.append(str(texts["lbl_record"]).format(path=result["record_path"], correction_id=result.get("correction_id")))
    landing = result.get("landing") or {}
    if landing:
        status = texts["lbl_landed"] if landing.get("landed") else texts["lbl_landing_pending"]
        lines.append(str(texts["lbl_landing"]).format(status=status, line=landing.get("line") or ""))
    return "\n".join(lines)


def run_fix_claim_identity_cli(args: Any) -> int:
    """`lybra queue fix-claim-identity` CLI 薄壳: 语言 / 治理根 / 凭据文件(只按名解析角色, 不回显)→ 唯一实现 fix_claim_identity → 写出后落账
    (aipos_cli._land_queue_entry, command=queue_writers; 与 block / amend 等 CLI 队列写同一落账口)。"""
    import json as _json
    import sys

    from tools.aipos_cli.aipos_cli import _cli_language, _emit_landing, _find_repo_root_for_args, _land_queue_entry
    from tools.aipos_cli.verb_contract import declared_exit_code

    lang = _cli_language(args, VERB_DECLARED_CLI)
    if lang is None:
        return declared_exit_code(VERB, "usage")
    json_mode = bool(getattr(args, "json", False))
    dry_run = not bool(getattr(args, "confirm", False))
    try:
        root = Path(_find_repo_root_for_args(args))
    except FileNotFoundError as exc:
        payload = {"ok": False, "verdict": "BLOCK", "task_id": getattr(args, "task_id", ""), "actor": getattr(args, "actor", "") or None, "dry_run": dry_run,
                   "wrote": False, "error_code": "CLAIM_IDENTITY_GOVERNANCE_UNRESOLVED", "reason": f"治理根不可解析: {exc}", "reasons": [str(exc)],
                   "exit_key": "not_found", "exit_code": declared_exit_code(VERB, "not_found")}
        print(_json.dumps(payload, indent=2, ensure_ascii=False) if json_mode else _render_fix_claim_identity(payload, lang),
              file=sys.stderr)
        return int(payload["exit_code"])
    connection_json = getattr(args, "connection_json", None) or None
    token_role = str(getattr(args, "token_role", "") or "").strip() or None
    if connection_json is None:
        from tools.aipos_cli.enrollment import _governance_connection

        default_conn = _governance_connection(root)  # 既有原语, 不另拼 .lybra 路径(AIPOS-F106 件④)
        connection_json = str(default_conn) if default_conn.is_file() else None
    if token_role is None and connection_json:
        # 凭据只按名引用: 按调用方实例挑条目取其 role 字段(不读 token 值上屏); 挑不出 = 不走 Owner 凭据路径
        from tools.aipos_cli.token_resolver import TokenResolutionError, load_connection_tokens, select_token_entry

        try:
            entry = select_token_entry(load_connection_tokens(connection_json), agent_instance=str(args.actor or "").strip(), allow_retired=True)
            token_role = str(entry.get("role") or "").strip() or None
        except (TokenResolutionError, ValueError, OSError):
            token_role = None
    result = fix_claim_identity(root, task_id=str(getattr(args, "task_id", "") or "").strip(), target_instance=getattr(args, "target_instance", "") or "",
                                reason=getattr(args, "reason", "") or "", actor=getattr(args, "actor", "") or "", request_id=getattr(args, "request_id", None),
                                owner_authorization_ref=getattr(args, "owner_authorization_ref", None), token_role=token_role,
                                connection_json=connection_json, dry_run=dry_run, lang=lang)
    exit_code = int(result.get("exit_code") or 0)
    if result.get("wrote") and result.get("record_path"):
        try:
            rel = Path(str(result["record_path"])).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = str(result["record_path"])
        landing = _land_queue_entry(root, result, actor=str(args.actor or "").strip(), subcommand="fix-claim-identity",
                                    task_id=str(args.task_id or "").strip(), written=[rel])
        if json_mode:
            print(_json.dumps(result, indent=2, ensure_ascii=False, default=str))  # stdout 只出 JSON(落账结果在 result["landing"])
        else:
            print(_render_fix_claim_identity(result, lang))
        landing_exit = _emit_landing(landing) if not json_mode else (0 if landing is None or landing["landed"] else int(landing["exit_code"]))
        return max(exit_code, landing_exit)
    if json_mode:
        print(_json.dumps(result, indent=2, ensure_ascii=False, default=str))
    else:
        print(_render_fix_claim_identity(result, lang), file=sys.stdout if result.get("ok") else sys.stderr)
    return exit_code
