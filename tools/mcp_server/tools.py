from __future__ import annotations

import functools
import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from tools.aipos_cli.clock import file_slug, iso_z, utc_now
from tools.aipos_cli.record_writer import record_dir
from pathlib import Path
from typing import Any, Callable, Iterator

from tools.aipos_cli.board_adapter import (
    _resolve_active_project_for,
    amend_task,
    audit_dispatch_task,
    audit_verdict_task,
    bench_audit_submit,
    adopt_task,
    attach_landing,
    claim_task,
    close_task,
    converge_r_cards,
    create_draft,
    execute_dry_run,
    get_context_pack_preview,
    get_preview,
    get_queue,
    get_validate,
    land_after_write,
    load_task_snapshot,
    mark_concluded_outcome_choices,
    mark_concluded_task,
    publish_draft,
    queue_write_paths,
    record_owner_decision,
    return_task,
    submit_external_intake,
    withdraw_task,
)
from tools.aipos_cli.autonomy_policy import (
    AUTONOMY_MODE_PREAUTHORIZED,
    AUTONOMY_MODE_SUPERVISED,
    QUOTA_MODE_OBSERVE,
    authorization_quota_mode,
    authorization_superseded_policies,
    driver_envelope_identities,
    is_authorization,
    envelope_quota_state,
    envelope_subject,
    load_policy,
    match_claim_envelope,
    trace_envelope,
)
from tools.aipos_cli.agent_profiles import load_agent_profiles, registry_available, resolve_instance_id
from tools.aipos_cli.controlled_execute import get_dry_run, land_once, landing_state
from tools.aipos_cli.records import find_records_for_task, load_records
from tools.aipos_cli.task_loader import find_repo_root, find_task_by_id, one_card_scope
from tools.aipos_cli.workspace_config import _project_candidates, has_workspace_queue, resolve_home_root
from tools.schema_loader import get_enum_values, get_role_scopes, load_schema
from tools.schema_constants import RecordType, Verdict


READ_ONLY_NOTICE = "Lybra MCP exposes read tools by default. Write tools are visible only with scoped capability."
CAPABILITY_ENV_VAR = "LYBRA_CAPABILITY_TOKEN"
REQUEST_CAPABILITY: ContextVar[dict[str, Any] | None] = ContextVar("lybra_mcp_request_capability", default=None)

# AIPOS-F23: enroll-code 两阶段 dry-run token 存储(内存 + TTL 600s)。
# 轻量专用存储: 发码不属于 controlled_execute 队列操作面, 不入其 plan/snapshot 机制。
_ENROLL_CODE_DRY_RUNS: dict[str, dict[str, Any]] = {}
# AIPOS-F101 件②: 门工具的操作 scope(intake_submit / owner_decision_record / draft_publish / draft_submit / queue_claim /
# queue_return / audit_dispatch / audit_verdict / queue_close / queue_withdraw / queue_amend / task_progress / queue_rework /
# bench_audit_* / owner_confirm)唯一声明在 schema/verbs.schema.json verbs[<工具名>](required_scope / also_requires_scope /
# conditional_scope / scope_waiver / visibility, 语义见该文件 scope_contract)。原此处 16 个 *_SCOPE 常量(第二来源)删除;
# 执法 / 可见性 / verb_contract 一律经下方 _verb_scope* 读声明。owner_confirm 仍是 Owner-only 确认 scope(AIPOS-197): dry-run
# 持操作 scope, confirm 另索 owner_confirm(also_requires_scope), 执行体 token 不持有 → 不能自确认。
DISCIPLINE_DOC_REF = "AIPOS-109 MCP-native discipline"
SUPERVISED_CLAIM_DOC_REF = "AIPOS-165 Supervised MCP Explicit Claim Protocol"
OWNER_CONFIRMATION_TOKEN = "OWNER_CONFIRMED"
FORBIDDEN_QUEUE_CLAIM_FIELDS = {
    "api_key",
    "auto_pick",
    "auto_select",
    "background_worker",
    "batch",
    "bearer_token",
    "credential",
    "credentials",
    "delegated_policy",
    "llm_raw_prompt",
    "llm_raw_response",
    "policy_budget",
    "raw_prompt",
    "raw_response",
    "standing_policy",
    "token",
}
FORBIDDEN_QUEUE_RETURN_FIELDS = {
    *FORBIDDEN_QUEUE_CLAIM_FIELDS,
    "audit_dispatch",
    "audit_pass",
    "audit_verdict",
    "finalize",
    "finalize_approval",
    "lease_activation",
    "lease_writer",
    "raw_transcript",
}
FORBIDDEN_AUDIT_FIELDS = {
    *FORBIDDEN_QUEUE_RETURN_FIELDS,
    "accepted_work_unblock",
    "audit_pass_override",
    "auto_dispatch",
    "auto_verdict",
    "finalize_after_pass",
    "launch_auditor",
    "runtime",
    "scheduler",
    "worker",
}


# AIPOS-294: Request-level project routing context. When set, _repo_root() resolves to
# this project's workspace instead of using the process-global binding.
REQUEST_PROJECT: ContextVar[str | None] = ContextVar("lybra_mcp_request_project", default=None)


def _reload_token_registry() -> str | None:
    """FIX-2: 热重载 token registry(从 connection.json 重新加载)。
    
    调用 http_sse 模块的全局 server 实例来重载凭据源。
    AIPOS-F115 件③: 失败返回拒因字符串(成功/无在跑门 = None), 调用方据此进 warnings(原调用方 except Exception: pass 吞)。
    """
    import sys
    from pathlib import Path
    
    # Debug: 写日志文件
    debug_log = Path("/tmp/reload_debug.log")
    try:
        with debug_log.open("a") as f:
            f.write(f"\n=== _reload_token_registry called ===\n")
            f.flush()
        
        from tools.mcp_server import http_sse
        with debug_log.open("a") as f:
            f.write(f"_CURRENT_SERVER exists: {http_sse._CURRENT_SERVER is not None}\n")
            f.flush()
        
        print(f"[tools.py] _reload_token_registry called, _CURRENT_SERVER={http_sse._CURRENT_SERVER is not None}", file=sys.stderr)
        if http_sse._CURRENT_SERVER is not None:
            http_sse._CURRENT_SERVER.reload_token_registry()
            with debug_log.open("a") as f:
                f.write(f"reload_token_registry() completed\n")
                f.flush()
            print(f"[tools.py] Token registry reload complete", file=sys.stderr)
        else:
            with debug_log.open("a") as f:
                f.write(f"WARNING: _CURRENT_SERVER is None\n")
                f.flush()
            print(f"[tools.py] Warning: _CURRENT_SERVER is None, cannot reload", file=sys.stderr)
    except Exception as exc:
        import logging
        import traceback
        with debug_log.open("a") as f:
            f.write(f"EXCEPTION: {exc}\n")
            traceback.print_exc(file=f)
            f.flush()
        logging.warning(f"_reload_token_registry failed: {exc}")
        print(f"[tools.py] _reload_token_registry exception: {exc}", file=sys.stderr)
        return f"TOKEN_REGISTRY_RELOAD_FAILED: 凭据热重载失败({exc}); 出口: lybra serve reload 或重启门后新凭据才生效"
    return None


class RequestProjectUnresolved(Exception):
    """AIPOS-F280 件③: 本请求没有可解析的目标项目(凭据项目域通配值 "*" 不是项目名)。dispatch_tool 转为结构化 PROJECT_SCOPE_DENIED
    (PROJECT_AMBIGUOUS 类拒因 + 出口), 不再是门内部错误。刻意不继承 ValueError / OSError: 各动词按项目解析失败的窄 except 不吞它。"""


def _wildcard_project_value() -> str:
    """凭据项目域的通配值(roles.schema project_scope_semantics.owner_explicit_target.wildcard.value; 读不出 = SchemaLoadError 上抛)。"""
    from tools.project_resolution import owner_explicit_target_declaration
    from tools.schema_loader import SchemaLoadError

    value = str(((owner_explicit_target_declaration().get("wildcard") or {}).get("value")) or "")
    if not value:
        raise SchemaLoadError("roles.schema project_scope_semantics.owner_explicit_target.wildcard.value 未声明(AIPOS-F280)")
    return value


def _owner_voice(value: Any) -> str:
    """AIPOS-F280: 门侧出声的双语渲染值(i18n.Localized)按门进程的用户语言(i18n.resolve_language 唯一解析)取一种; 普通 str 原样。
    语言设置非法 = 用缺省语言并在门日志出声(不吞, 也不让拒因变门内部错误)。AIPOS-F282: 实现收口 i18n.voice(推导核 / 搬卡执行器同调)。"""
    from tools.aipos_cli.i18n import voice

    return voice(value, where="tools.py")


def _target_exit_text() -> str:
    """缺显式目标项目时的出口(owner_texts.enroll_issuance.target_exit, 按用户语言)。"""
    from tools.aipos_cli.i18n import owner_text

    return _owner_voice(owner_text("enroll_issuance", "target_exit"))


def _request_project_unresolved_detail(project: str) -> str:
    from tools.aipos_cli.i18n import owner_text

    projects = _capability_token().get("projects")
    listing = list(projects) if isinstance(projects, list) else []
    return (_owner_voice(owner_text("enroll_issuance", "wildcard_target", wildcard=project, projects=str(listing)))
            + ". " + _target_exit_text())


def _repo_root() -> Path:
    """Resolve workspace root for the current request.
    
    AIPOS-294: Request-level routing — if REQUEST_PROJECT is set (from tool argument or
    capability default), resolve <home>/<project>; otherwise fall back to find_repo_root()
    (legacy/env-based resolution for backward compatibility).
    """
    project = REQUEST_PROJECT.get()
    if project:
        # AIPOS-F280 件③: 请求项目是凭据通配值("*", 单项目推断或显式传入)= 不是项目名, 不当项目根解析(原抛门内部错误);
        # 给 PROJECT_AMBIGUOUS 类拒因与「加 --project」出口(dispatch_tool 转结构化 PROJECT_SCOPE_DENIED)
        if project == _wildcard_project_value():
            raise RequestProjectUnresolved(_request_project_unresolved_detail(project))
        # Request specifies a project -> resolve via home model
        from tools.aipos_cli.workspace_config import resolve_home_root, resolve_project_root
        home = resolve_home_root()
        return resolve_project_root(home, project)
    # Legacy: process-level workspace resolution (LYBRA_WORKSPACE_ROOT or upward search)
    return find_repo_root()


def _resolve_queue_workspace(args: dict[str, Any] | None) -> Path:
    """AIPOS-F42-fix1: Resolve workspace root for queue verbs with projects_enforced validation.
    
    Resolution order:
    1. Explicit workspace_root from args (if provided) → validate against token projects scope
    2. Token project scope → resolved via _repo_root()
    3. Never silently fall back to gate's own workspace
    
    AIPOS-F42-fix1 (F-1): When workspace_root is explicit AND token has projects scope,
    validate that the target workspace's project is authorized. Prevents cross-project
    leakage (e.g., lybra-scoped token accessing chris-huibojin workspace).
    
    AIPOS-F52: 显式 workspace_root 解析项目时从 project.json 读取，不读全局 active_project。
    """
    if args and args.get("workspace_root"):
        explicit = Path(str(args["workspace_root"]).strip()).expanduser().resolve()
        if not explicit.exists():
            # If explicit workspace_root does not exist, error with guidance
            raise ValueError(
                f"workspace_root does not exist: {explicit}. "
                f"Check the path and ensure the workspace is accessible."
            )
        
        # AIPOS-F42-fix1 (F-1): Validate projects_enforced when workspace is explicit
        token = _capability_token()
        projects = token.get("projects")
        if projects:  # Token has project scope → validate
            # Resolve the target project from the explicit workspace
            try:
                target_project = _resolve_active_project_for(explicit, None)
            except (ValueError, FileNotFoundError, OSError) as exc:
                raise ValueError(
                    f"Cannot resolve project for workspace_root {explicit}: {exc}. "
                    f"Ensure the workspace contains a valid project configuration."
                )
            
            # Check if target_project is in token's authorized projects
            # AIPOS-F274: 判定收口到唯一执法点 ProjectEnforcer(显式 workspace_root = 显式目标; Owner 角色类对 home 根内已注册项目放宽)
            from tools.project_resolution import ProjectEnforcer

            allowed, why = ProjectEnforcer.check_project_scope(token, target_project, explicit=True, target_root=explicit)
            if not allowed:
                token_projects = list(projects) if isinstance(projects, list) else []
                raise ValueError(
                    f"PROJECT_SCOPE_DENIED: Token is scoped to projects {token_projects}, "
                    f"but workspace_root resolves to project '{target_project}'. "
                    f"Use a token authorized for '{target_project}' or operate within an authorized workspace."
                    + (f" ({why})" if why else "")
                )
        
        return explicit
    
    # Fall back to token project scope resolution
    result = _repo_root()
    return result


def _json_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True)


# AIPOS-CONN-LOOP-2 ②: 从 transitions.schema 生成 next_action
_TRANSITIONS_CACHE: dict[str, Any] | None = None

def _load_transitions_schema() -> dict[str, Any]:
    """加载 transitions.schema.json（带缓存）。"""
    global _TRANSITIONS_CACHE
    if _TRANSITIONS_CACHE is not None:
        return _TRANSITIONS_CACHE
    try:
        _TRANSITIONS_CACHE = load_schema("transitions")
        return _TRANSITIONS_CACHE
    except Exception:
        return {}

def _generate_next_action(current_state: str, task_mode: str, operation: str) -> dict[str, Any] | None:
    """根据当前态×task_mode 从 transitions.schema 生成 next_action。
    
    Args:
        current_state: 当前队列状态（pending/claimed/returned/completed）
        task_mode: 任务模式（code/docs/governance/config）
        operation: 当前操作（claim/return/audit/finalize/close）
    
    Returns:
        {verb: str, params_hint: str, auth_note: str} 或 None
    """
    schema = _load_transitions_schema()
    if not schema:
        return None
    
    # 根据当前操作决定下一步
    # N1 claim -> N2 execute (报 started)
    if operation == RecordType.CLAIM and current_state == "claimed":
        return {
            "verb": "lybra_task_progress",
            "params_hint": "event_type=started, 开始执行任务",
            "auth_note": "executor 使用 task_progress scope 自报进度",
        }
    
    # N2 execute (completed) -> N3 return
    if operation == "task_progress" and current_state == "claimed":
        return {
            "verb": "lybra_queue_return_dry_run",
            "params_hint": "autonomy_mode=Supervised, 携带 result_summary 和 artifact_refs",
            "auth_note": "executor 使用 queue_return scope 归还工作；328机制：executor持dry_run_token自行confirm, owner_confirmation_token为参数字面量OWNER_CONFIRMED",
            "reminder": "⚠️ 干完必发completed信号(lybra_task_progress event_type=completed), 否则不会自动return",
        }
    
    # N3 return dry-run -> return confirm
    if operation == "return_dry_run" and current_state == "claimed":
        return {
            "verb": "lybra_queue_return_confirm",
            "params_hint": "dry_run_token=<from_dry_run>, owner_confirmation_token=OWNER_CONFIRMED",
            "auth_note": "328机制：executor持dry_run_token自行confirm, owner_confirmation_token为参数字面量OWNER_CONFIRMED（非秘密，公开常量）",
        }
    
    # N3 return confirm -> N4 audit (独立审计模式: code / validation) 或 N6 close (docs/governance/config)
    # AIPOS-F196: 是否独立审计读声明(enums.schema task_mode.independent_audit, 唯一读取口 next_resolver.task_mode_independent_audit)
    from tools.aipos_cli.next_resolver import task_mode_independent_audit

    if operation == "return_confirm" and current_state == "returned":
        if task_mode_independent_audit(task_mode):
            return {
                "verb": "lybra_audit_dispatch",
                "params_hint": "等待 owner/advisor 派审；auditor 认领 R 卡后执行独立审计",
                "auth_note": "audit_dispatch 需要 owner_dispatch scope（advisor角色）",
            }
        else:
            return {
                "verb": "lybra_queue_close",
                "params_hint": "非 code 任务跳过 N4/N5，advisor review 后直接 close",
                "auth_note": "close 操作需要 queue_close scope",
            }
    
    # N4 audit verdict -> N5 finalize: 有裁决即走过独立审计, 凡独立审计的卡都经 N5(AIPOS-F211 件①: 原 task_mode == "code" 字面退役——
    # 固定候选验证卡 / 治理根产出清单卡同走 N5 却拿不到提示; 合不合并由 finalize 按唯一判据 next_resolver.card_needs_worktree 判)
    if operation == RecordType.AUDIT_VERDICT:
        return {
            "verb": "lybra_finalize",
            "params_hint": ("写产品仓的卡: 合并卡分支到产品仓，push，deploy（如适用）; 固定候选 / 治理根产出清单卡: 不合并, "
                            "只写 finalization 记录（N5 无合入）"),
            "auth_note": "finalize 需要 audit verdict PASS 前置（FND-14 gate 强制）",
        }
    
    # N5 finalize -> N6 close
    if operation == "finalize":
        return {
            "verb": "lybra_queue_close",
            "params_hint": "创建 closure record，更新治理文档，push 治理仓",
            "auth_note": "close 操作需要 queue_close scope；N6 包含完整治理对账",
        }
    
    return None


def _load_envelope_guard_declaration(error_code: str | None) -> dict[str, Any] | None:
    """Load envelope guard declaration from transitions.schema.json by error_code.
    AIPOS-F9: returns the guard declaration including next_step, or None if not found."""
    if not error_code:
        return None
    try:
        schema_path = Path("schema/transitions.schema.json")
        if not schema_path.exists():
            return None
        with open(schema_path, "r", encoding="utf-8") as f:
            schema = json.load(f)
        envelope_guards = schema.get("envelope_guards", {}).get("guards", {})
        for guard_name, guard_def in envelope_guards.items():
            if isinstance(guard_def, dict) and guard_def.get("error_code") == error_code:
                return guard_def
        return None
    except Exception:
        return None


def _tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    capability = REQUEST_CAPABILITY.get()
    if isinstance(capability, dict) and capability.get("source") == "service_v0" and isinstance(payload, dict):
        payload = dict(payload)
        # AIPOS-347/R4B-1: scope_basis echoes the REAL-TIME resolved scopes from the
        # roles registry (schema/roles.schema.json), not the token's baked-in
        # `operations` snapshot. The minted operations are echoed separately as
        # `minted_scopes` for debugging/audit.
        _role = str(capability.get("role") or "").strip()
        _role_class = str(capability.get("role_class") or "").strip() or None
        _resolved_scopes = get_role_scopes(_role, role_class=_role_class) if _role else list(capability.get("operations") or [])
        scope_basis: dict[str, Any] = {
            "mode": "service_v0",
            "token_ref": capability.get("token_ref"),
            "role": capability.get("role"),
            "scopes": _resolved_scopes,
            "mcp_endpoint_ref": "local_service_mcp",
        }
        # Echo the minted (baked) operations for audit/debugging — informational only.
        _minted = list(capability.get("operations") or [])
        if _minted and _minted != _resolved_scopes:
            scope_basis["minted_scopes"] = _minted
        # AIPOS-228/229: echo the `projects` dimension + its enforcement marker — ONLY when the
        # capability carries it, so a token without `projects` keeps a byte-identical scope_basis.
        # As of Slice 5 the project gate ENFORCES it at the dispatch choke-point.
        if capability.get("projects"):
            scope_basis["projects"] = list(capability.get("projects") or [])
            scope_basis["projects_enforced"] = True
        payload.setdefault("scope_basis", scope_basis)
        
        # AIPOS-CONN-LOOP-2 ②: 注入 next_action（从 transitions.schema 生成）
        # 从 payload 提取当前状态和操作
        operation = str(payload.get("operation") or "").strip()
        if operation and not is_error:
            # 从 payload 中提取状态信息
            data = payload.get("data") or {}
            task_state = str(data.get("task_state") or data.get("queue_state") or "").strip()
            task_mode = str(data.get("task_mode") or "").strip()
            
            # 如果是 return_confirm，状态从 claimed 转为 returned
            if operation == "queue_return" and payload.get("ok"):
                task_state = "returned"
            
            if task_state and operation:
                # 根据 operation 决定操作类型
                op_type = operation
                if "claim" in operation:
                    op_type = RecordType.CLAIM
                elif "return" in operation:
                    if "confirm" in operation:
                        op_type = "return_confirm"
                    else:
                        op_type = "return_dry_run"
                elif "audit" in operation:
                    op_type = RecordType.AUDIT_VERDICT
                elif "finalize" in operation:
                    op_type = "finalize"
                elif "close" in operation:
                    op_type = "close"
                
                next_action = _generate_next_action(task_state, task_mode, op_type)
                if next_action:
                    payload["next_action"] = next_action
    return {
        "content": [{"type": "text", "text": _json_text(payload)}],
        "structuredContent": payload,
        "isError": is_error,
    }


def _teaching_error(
    error_code: str,
    message: str,
    suggested_next_action: str,
    *,
    doc_ref: str = DISCIPLINE_DOC_REF,
    verb_name: str | None = None,
    example_args: dict[str, Any] | None = None,
    severity: str = "needs_human",
) -> dict[str, Any]:
    """Teaching error with optional verb parameter shape (AIPOS-R6E ⑧)
    
    Args:
        error_code: Error code
        message: Human-readable error message
        suggested_next_action: What to do next
        doc_ref: Documentation reference
        verb_name: Optional verb name to include parameter shape
        example_args: Optional copyable example arguments
        severity: AIPOS-F4 严重级(auto_recoverable/needs_human/bug)——渲染层只读此值映射, 禁现场定级
    """
    details: dict[str, Any] = {
        "suggested_next_action": suggested_next_action,
        "doc_ref": doc_ref,
    }
    
    # AIPOS-R6E ⑧: 错误报文自带参数shape+可抄示例
    if verb_name:
        # 从 verbs.schema.json 加载参数定义(简化版:仅包含常见动词)
        param_shape = _get_verb_param_shape(verb_name)
        if param_shape:
            details["parameter_shape"] = param_shape
    
    if example_args:
        details["copyable_example"] = example_args
    
    return _tool_result(
        {
            "ok": False,
            "verdict": Verdict.BLOCK,
            "operation": "mcp_write_tool",
            "error_code": error_code,
            "message": message,
            "severity": severity,
            "suggested_next_action": suggested_next_action,
            "doc_ref": doc_ref,
            "errors": [
                {
                    "category": error_code,
                    "message": message,
                    "severity": severity,
                    "details": details,
                }
            ],
        },
        is_error=True,
    )


def _get_verb_param_shape(verb_name: str) -> dict[str, Any] | None:
    """AIPOS-R6E ⑧: 从 verbs.schema.json 获取动词参数shape
    
    简化实现:硬编码常见动词的必填参数。完整实现应从 schema 动态加载。
    """
    # 常见动词的必填参数(简化版)
    verb_shapes = {
        "lybra_queue_amend_dry_run": {
            "required": ["task_id", "amendments", "amendment_reason", "actor"],
            "example": {
                "task_id": "TASK-123",
                "amendments": {"title": "Updated title"},
                "amendment_reason": "Clarify scope per owner feedback",
                "actor": "<实例>",
            }
        },
        "lybra_owner_decision_record": {
            "required": ["decision_id", "task_id", "decision_type", "decision", "rationale", "actor"],
            "example": {
                "decision_id": "DEC-001",
                "task_id": "TASK-123",
                "decision_type": "scope_change",
                "decision": "approved",
                "rationale": "Aligns with project roadmap",
                "actor": "owner",
            }
        },
        "lybra_queue_return_dry_run": {
            "required": ["task_id", "actor", "agent_instance", "owner_policy_ref", "result_summary", "autonomy_mode"],
            "example": {
                "task_id": "TASK-123",
                "actor": "<实例>",
                "agent_instance": "<实例>",
                "owner_policy_ref": "<信封>",
                "result_summary": "Completed all deliverables",
                "autonomy_mode": "Supervised",
            }
        },
    }
    return verb_shapes.get(verb_name)


def _error_result(message: str, *, category: str = "VALIDATION_ERROR") -> dict[str, Any]:
    return _tool_result(
        {
            "ok": False,
            "verdict": Verdict.BLOCK,
            "operation": "mcp_tool_call",
            "safety_notice": READ_ONLY_NOTICE,
            "errors": [{"category": category, "message": message, "details": {}}],
        },
        is_error=True,
    )


def _capability_token() -> dict[str, Any]:
    request_capability = REQUEST_CAPABILITY.get()
    if isinstance(request_capability, dict):
        return request_capability
    raw = os.environ.get(CAPABILITY_ENV_VAR, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


@contextmanager
def request_capability_scope(capability: dict[str, Any] | None) -> Iterator[None]:
    token = REQUEST_CAPABILITY.set(capability if isinstance(capability, dict) else None)
    try:
        yield
    finally:
        REQUEST_CAPABILITY.reset(token)


@contextmanager
def request_project_scope(project: str | None) -> Iterator[None]:
    """AIPOS-294: Set request-level project for workspace routing."""
    token = REQUEST_PROJECT.set(project if project else None)
    try:
        yield
    finally:
        REQUEST_PROJECT.reset(token)


def _capability_has_scope(scope: str) -> bool:
    """AIPOS-347: scope resolved at call time from the roles registry, not from token snapshot.

    The token provides IDENTITY (role + token_ref + expires_at).  The SCOPE is looked up
    from the roles registry (schema/roles.schema.json, via schema_loader.get_role_scopes)
    based on the token's ``role`` field.  This is the single source of truth — same
    registry that ``serve rotate`` mints from (service_mode.ROLE_SPECS is built from it).

    Identity checks preserved (not weakened):
    - ``token_ref`` (or ``token_id``) must be present — proves the token was minted by the system
    - ``expires_at`` must be present and in the future — temporal validity

    Scope resolution (AIPOS-347):
    - If ``role`` is present and resolves in the registry → use registry scopes (real-time)
    - If ``role`` is absent → fall back to ``operations`` (backward compat for legacy tokens)

    This means: changing a role's scopes in the registry takes effect immediately for ALL
    existing tokens of that role — no re-minting required.  Old tokens with stale
    ``operations`` but a valid ``role`` get the CURRENT role scopes, not their baked ones.
    Tokens without ``role`` (legacy) still use their baked ``operations``.
    """
    token = _capability_token()
    # --- Identity checks (unchanged) ---
    if not bool(token.get("token_ref") or token.get("token_id")):
        return False
    expires_at_raw = str(token.get("expires_at") or "").strip()
    if not expires_at_raw:
        return False
    try:
        expires_at = datetime.fromisoformat(expires_at_raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= utc_now():
        return False
    # --- AIPOS-347: scope from the roles registry at call time ---
    role = str(token.get("role") or "").strip()
    if role:
        # AIPOS-352: custom roles carry role_class for scope resolution
        role_class = str(token.get("role_class") or "").strip() or None
        role_scopes = get_role_scopes(role, role_class=role_class)
        if role_scopes:
            # Role resolved in registry -> real-time scope resolution
            return scope in role_scopes
        # Role present but NOT in registry -> fail-closed (unknown role denied)
        return False
    # --- Backward compat: no role field → fall back to baked operations ---
    operations = token.get("operations")
    if not isinstance(operations, list) or scope not in operations:
        return False
    return True


def _scope_denied_result_for(scope: str, label: str) -> dict[str, Any]:
    # AIPOS-330 S4: Actionable rejection — say who holds this scope.
    # AIPOS-F44A ④: Enhanced to explicitly state "this step requires X role"
    from tools.aipos_cli.verb_contract import who_holds_scope
    holders = who_holds_scope(scope)
    holders_text = ", ".join(holders) if holders else "(no role currently holds this scope)"
    return _teaching_error(
        "SCOPE_DENIED",
        f"Connection capability does not include '{scope}'; {label} are not available. "
        f"This step requires one of these roles: {holders_text}.",
        (
            f"Bearer transport auth may still be valid, but scoped mutation tools stay hidden until "
            f"LYBRA_CAPABILITY_TOKEN contains operations: [\"{scope}\"]. "
            f"This operation requires one of these roles: {holders_text}. "
            f"If you need this capability, switch to a token with the required role or ask your advisor to delegate the command. "
            f"If you are the auditor and the scope is 'audit_verdict', your token DOES hold it — "
            f"the 'owner' in 'owner_confirmation_token' is a parameter name, not a scope requirement. "
            f"Run `lybra mcp doctor` to inspect redacted effective scopes."
        ),
        doc_ref="AIPOS-109 capability token scope-gated tool visibility; AIPOS-330 S4 actionable rejection; AIPOS-F44A error guidance",
    )


# --- AIPOS-229 (Slice 5): token project ENFORCEMENT -------------------------------------------
# The project gate is a NEW pre-check ADDED IN FRONT of the operation-scope (★A1) gate at the
# single dispatch choke-point (dispatch_tool). It can ONLY deny (narrow); it never bypasses or
# weakens ★A1 and never grants an operation a role lacks. PROJECT_SCOPE_DENIED is a denial, not a
# new operation class. PROJECT_SCOPE_DENIED is a denial category, NOT a mintable operation scope,
# so there is deliberately no *_SCOPE constant for it (it is never granted to a role).


def _project_scope_denied_result(detail: str) -> dict[str, Any]:
    return _teaching_error(
        "PROJECT_SCOPE_DENIED",
        f"Connection capability is project-scoped and does not authorize this project: {detail}",
        (
            "This local role token carries a `projects` scope that does not include the active "
            "project. Rotate a token scoped to this project (`lybra serve rotate --project <name>`) "
            "or operate within an authorized project."
        ),
        doc_ref="AIPOS-229 token project enforcement",
    )


def _project_gate_denied(*, explicit: bool = False) -> dict[str, Any] | None:
    """The project gate (AIPOS-229, AIPOS-294, AIPOS-FND-17). Returns a PROJECT_SCOPE_DENIED result to BLOCK,
    or None to fall through to the operation-scope (★A1) gate.

    AIPOS-FND-17: When REQUEST_PROJECT is set (from explicit arg, default_project, or single-project
    inference), validates against that project. Otherwise falls back to resolving active_project
    from the workspace (legacy behavior).

    R-ii ordering (back-compat critical):
      1. `projects` ABSENT -> return None (allow); do NOT resolve active_project at all.
      2. `projects` PRESENT -> resolve active_project; resolution failure -> fail-closed deny
         (reachable ONLY in this branch); else membership test.
    """
    token = _capability_token()
    projects = token.get("projects")
    if not projects:
        return None
    
    # AIPOS-FND-17: Determine which project to validate
    request_project = REQUEST_PROJECT.get()
    if request_project:
        # Request-level routing: validate the explicitly routed project
        target_project = request_project
    else:
        # Legacy path: resolve active_project from the workspace
        # Note: _repo_root() here will use find_repo_root() since REQUEST_PROJECT is None
        try:
            target_project = _resolve_active_project_for(_repo_root(), None)
        except (ValueError, FileNotFoundError, OSError) as exc:
            # AIPOS-FND-17: Improved error message with actionable guidance
            token_projects = list(projects) if isinstance(projects, list) else []
            default_project = str(token.get("default_project") or "").strip()
            guidance = "Pass 'project' argument in tool calls"
            if len(token_projects) == 1:
                guidance += f" (or your single-project token should auto-infer '{token_projects[0]}')"
            elif default_project:
                guidance += f" (or bind default_project='{default_project}' at connection level)"
            elif len(token_projects) > 1:
                guidance += f" or bind a default_project at token mint time. Authorized: {token_projects}"
            # AIPOS-F280 件③: 带「加 --project」出口(声明双语, 按用户语言)
            return _project_scope_denied_result(
                f"active project could not be resolved ({exc}). {guidance}. {_target_exit_text()}"
            )
    
    # Check authorization (AIPOS-F274: 显式 project 参数 = 显式目标, Owner 角色类对 home 根内已注册项目放宽; 判定唯一在 ProjectEnforcer)
    from tools.project_resolution import ProjectEnforcer

    allowed, why = ProjectEnforcer.check_project_scope(token, target_project, explicit=explicit and bool(request_project))
    if not allowed:
        token_projects = list(projects) if isinstance(projects, list) else []
        return _project_scope_denied_result(
            f"project '{target_project}' is not in the token's authorized projects {token_projects}. "
            f"Pass an authorized project explicitly or bind default_project at token mint time."
            + (f" ({why})" if why else "")
        )
    return None


def _resolve_request_project(arguments: dict[str, Any]) -> str | None:
    """AIPOS-FND-17: Resolve the target project for this request with inference.
    
    Priority (first match wins):
    1. Explicit `project` argument (per-call override)
    2. Token's `default_project` field (connection-level default)
    3. Single-project inference: if token.projects has exactly one entry, use it
    4. None (fall back to legacy path)
    
    This lets standard MCP clients (Claude Code) use single-gate without injecting
    project per-call. Single-project tokens (e.g., agency→kiwiaiagency) auto-route.
    Multi-project tokens can bind a default_project at mint time or pass explicit project.
    """
    # Priority 1: Explicit project argument
    explicit = str(arguments.get("project") or "").strip()
    if explicit:
        return explicit
    
    # Priority 2 & 3: Connection-level default or single-project inference
    token = _capability_token()
    
    # Priority 2: Token's default_project (connection-level binding)
    default_project = str(token.get("default_project") or "").strip()
    if default_project:
        return default_project
    
    # Priority 3: Single-project inference
    projects = token.get("projects")
    if isinstance(projects, list) and len(projects) == 1:
        single_project = str(projects[0]).strip()
        if single_project:
            return single_project
    
    # Priority 4: No inference possible, fall back to legacy
    return None


def dispatch_tool(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Single dispatch choke-point for every tools/call (AIPOS-229 R-i / R-α, AIPOS-294).

    AIPOS-294: Request-level project routing. Extract `project` from arguments (or infer from
    capability for single-project tokens), set REQUEST_PROJECT context, then route. The project
    gate runs HERE, before the handler — so it is structurally unavoidable for ALL tools (read +
    write), with ZERO exemptions. The handler's own operation-scope (★A1) check runs after,
    unchanged. Ordering: project routing -> project gate -> ★A1 -> controlled-execute.
    """
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise KeyError(name)
    
    # AIPOS-294: Extract request project from arguments or infer from capability
    args = arguments if isinstance(arguments, dict) else {}
    request_project = _resolve_request_project(args)
    
    # Set request project context and dispatch
    # AIPOS-F30: Single exception wrapper for all tools - programming errors must surface with full traceback
    try:
        with request_project_scope(request_project):
            # AIPOS-F274: 只有调用方自带的 project 参数算显式目标(default_project / 单项目推断不算)
            denied = _project_gate_denied(explicit=bool(str(args.get("project") or "").strip()))
            if denied is not None:
                return denied
            return handler(args)
    except RequestProjectUnresolved as exc:  # AIPOS-F280 件③: 无可解析目标项目 = 结构化拒因(非门内部错误)
        return _project_scope_denied_result(str(exc))
    except Exception as exc:
        import traceback
        import sys
        # Programming errors (UnboundLocalError, NameError, etc.) must surface with full traceback
        # to aid debugging. The error_type in response data helps distinguish programming bugs from runtime issues.
        exc_type = exc.__class__.__name__
        is_programming_error = isinstance(exc, (NameError, UnboundLocalError, AttributeError, TypeError))
        if is_programming_error:
            print(f"[dispatch_tool] PROGRAMMING ERROR in {name}: {exc_type}: {exc}", file=sys.stderr)
        else:
            print(f"[dispatch_tool] Internal error in {name}: {exc}", file=sys.stderr)
        print(f"[dispatch_tool] Full traceback follows:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        # Return structured error response (MCP tool result format)
        return {
            "content": [{"type": "text", "text": f"Internal tool error: {exc_type}: {exc}"}],
            "isError": True,
            "_meta": {"error_code": "INTERNAL_TOOL_ERROR", "error_type": exc_type},
        }


# ---------------------------------------------------------------------------
# AIPOS-F101 件②: 门工具 scope 唯一读取口 —— schema/verbs.schema.json verbs[<工具名>](scope_contract 语义)
# ---------------------------------------------------------------------------

_VERB_SCOPE_KEYS = ("required_scope", "also_requires_scope", "conditional_scope", "delegated_scope")


def _verb_declaration(verb_name: str) -> dict[str, Any]:
    """门工具的声明条目。未声明 / 缺 required_scope 或 visibility = SchemaLoadError(fail-closed, 禁回落代码里的猜测)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root

    decl = (load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get(verb_name)
    if not isinstance(decl, dict) or "required_scope" not in decl or "visibility" not in decl:
        raise SchemaLoadError(
            f"verbs.schema.json verbs.{verb_name} 未声明 required_scope/visibility(门工具 scope 唯一来源, AIPOS-F101 件②)"
        )
    return decl


def _verb_scope(verb_name: str, scope_key: str = "required_scope") -> str | None:
    """读声明的 scope: required_scope / also_requires_scope(字符串) / conditional_scope({scope, when})。null/缺 = 无。"""
    if scope_key not in _VERB_SCOPE_KEYS:
        raise ValueError(f"unknown scope key {scope_key!r}; expected one of {_VERB_SCOPE_KEYS}")
    value = _verb_declaration(verb_name).get(scope_key)
    if isinstance(value, dict):
        value = value.get("scope")
    return str(value) if value else None


def _verb_scope_waived(verb_name: str, args: dict[str, Any] | None) -> bool:
    """scope_waiver 声明 {param, equals}: 入参 param 去空白后等于 equals 时不索 required_scope(驱动方一阶段)。"""
    waiver = _verb_declaration(verb_name).get("scope_waiver")
    if not isinstance(waiver, dict) or args is None:
        return False
    return str(args.get(str(waiver.get("param") or "")) or "").strip() == str(waiver.get("equals") or "")


def _is_lybra_advisor_delegated_caller() -> bool:
    """AIPOS-F303 件③: 当前 token 是否为持 owner_delegated scope 的 lybra-advisor 角色。
    Owner token 永不返回 True（Owner 直签路径完全不变）。"""
    cap = _capability_token()
    role_cls = str(cap.get("role_class") or cap.get("role") or "").strip()
    if role_cls != "lybra-advisor":
        return False
    return _capability_has_scope("owner_delegated")


def _delegated_actor_id(cap: dict[str, Any] | None = None) -> str:
    c = cap if cap is not None else _capability_token()
    return str(c.get("agent_instance") or c.get("role") or "").strip()


def _delegation_teaching_error(check_res: dict[str, Any]) -> dict[str, Any]:
    code = str(check_res.get("code") or "DELEGATION_DENIED")
    msg = str(check_res.get("message") or code)
    extra: dict[str, Any] = {}
    if check_res.get("challenge_id"):
        extra["challenge_id"] = check_res["challenge_id"]
    if check_res.get("confirm_command"):
        extra["confirm_command"] = check_res["confirm_command"]
    if check_res.get("delegation_id"):
        extra["delegation_id"] = check_res["delegation_id"]
    if check_res.get("op"):
        extra["op"] = check_res["op"]
    # AIPOS-F330 件③: 同一受托方另有可直接放行的委托 = 原样带出, 并以它作下一步
    alternative_hint = str(check_res.get("alternative_delegation_hint") or "")
    if check_res.get("alternative_delegation_id"):
        extra["alternative_delegation_id"] = check_res["alternative_delegation_id"]
        extra["alternative_delegation_hint"] = alternative_hint
    next_step = alternative_hint or (
        f"Ask the Owner to confirm challenge {check_res['challenge_id']} via `{check_res.get('confirm_command')}`, then retry with challenge_id."
        if code == "TIER3_CHALLENGE_REQUIRED" and check_res.get("challenge_id")
        else "Check delegation status (lybra owner delegate list) or ask the Owner to issue/confirm."
    )
    err = _teaching_error(code, msg, next_step, doc_ref="AIPOS-F303 verbs.schema lybra_owner_delegation")
    if extra:
        try:
            content = err.get("content") or []
            if content and isinstance(content[0], dict) and content[0].get("text"):
                parsed = json.loads(content[0]["text"])
                parsed.update(extra)
                content[0]["text"] = json.dumps(parsed, ensure_ascii=False)
        except (ValueError, TypeError, KeyError):
            pass
        if isinstance(err.get("structuredContent"), dict):
            err["structuredContent"].update(extra)
    return err


def _infer_owner_decision_delegated_op(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    # AIPOS-F303A 返工 F-3: op 参数 = 完整 payload(不再只摘 action / authorization_id / zones_open), 摘要由库侧
    # normalize_challenge_params 规范化后绑定(hosts / lanes / drivers / harnesses / quota_mode 等任一变更 = CHALLENGE_PARAMS_MISMATCH)
    from tools.aipos_cli.owner_delegation import normalize_delegated_op

    pa = args.get("project_authorization")
    if isinstance(pa, dict):
        action = str(pa.get("action") or "grant").strip().lower()
        full_params = {"project_authorization": dict(pa)}
        op_map = {"grant": "grant_sign", "extend": "grant_extend", "upgrade": "grant_upgrade"}
        # AIPOS-F330 件①: 带禁区即升级的判定唯一在库侧
        return normalize_delegated_op(op_map.get(action, f"grant_{action}"), full_params), full_params
    ap = args.get("autonomy_policy")
    if isinstance(ap, dict):
        return "envelope_mint", {"autonomy_policy": dict(ap)}
    if args.get("branch_initialization"):
        return "branch_initialization", {"branch_initialization": True}
    return "inbox_decide", {"decision_type": str(args.get("decision_type") or "").strip()}


def _verb_scope_allowed(verb_name: str, scope_key: str = "required_scope", *, args: dict[str, Any] | None = None) -> bool:
    """当前 token 是否满足该门工具声明的 scope(声明为 null = 无需 scope)。args 给出时按 scope_waiver 判豁免(仅 required_scope)。"""
    scope = _verb_scope(verb_name, scope_key)
    if scope is None:
        return True
    if scope_key == "required_scope" and _verb_scope_waived(verb_name, args):
        return True
    if scope_key == "required_scope":
        # AIPOS-F303A: 声明 delegated_scope = 持该 scope 的 lybra-advisor(受 Owner 委托)可代行 required_scope(声明驱动, 禁写死 scope 词)
        delegated = _verb_scope(verb_name, "delegated_scope")
        if delegated and _is_lybra_advisor_delegated_caller() and _capability_has_scope(delegated):
            return True
    return _capability_has_scope(scope)


def _verb_scope_denied(verb_name: str, label: str, scope_key: str = "required_scope") -> dict[str, Any]:
    return _scope_denied_result_for(_verb_scope(verb_name, scope_key) or "", label)


def _verb_visible(verb_name: str) -> bool:
    """tools/list 可见性(声明 visibility): always / scope(持 required_scope) / hidden。"""
    visibility = _verb_declaration(verb_name)["visibility"]
    if visibility == "always":
        return True
    if visibility == "hidden":
        return False
    if visibility == "scope":
        scope = _verb_scope(verb_name)
        return scope is None or _verb_scope_allowed(verb_name)  # 含声明 delegated_scope 的受托顾问(AIPOS-F303A)
    from tools.schema_loader import SchemaLoadError

    raise SchemaLoadError(f"verbs.schema.json verbs.{verb_name}.visibility 非法: {visibility!r}(always/scope/hidden)")


def _confirmer_attribution() -> dict[str, Any]:
    """Non-secret identity of the token performing a confirm (AIPOS-197 / F-c12).

    Lets durable provenance distinguish an Owner-role confirmation from a
    non-Owner/agent self-confirmation. Never includes the raw token.
    """
    cap = _capability_token()
    # AIPOS-F73E 件②: submitted_by = 提交该动词的 token 角色实例(绑定 agent_instance 优先, 否则角色名); 只记不判,
    # actor 仍=认领实例(transitions record_authenticity.submission_identity 单一声明)
    submitted_by = str(cap.get("agent_instance") or cap.get("role") or "")
    return {
        "confirmer_role": str(cap.get("role") or "") or None,
        "confirmer_token_ref": str(cap.get("token_ref") or cap.get("token_id") or "") or None,
        "confirmer_token_fingerprint": str(cap.get("fingerprint") or "") or None,
        "submitted_by": submitted_by or None,
    }


def _check_actor_has_claim(task_id: str, actor: str, repo_root: Path) -> bool:
    """AIPOS-366: Check if the given actor has a valid claim record for the task.

    Returns True if there is at least one claim record in records/claims/<task_id>/
    for this actor, False otherwise.

    AIPOS-F311 件②: 本轮存在正式认领身份补正记录(claim_identity.effective_claim_identity basis=correction)时, 仅认可补正后
    target_instance——旧错误身份(原 claim 记录 actor)与无关身份一律拒; 无补正记录 = 原行为(逐条 claim 记录比对)不变。
    """
    try:
        from tools.aipos_cli.claim_identity import effective_claim_identity

        effective = effective_claim_identity(repo_root, task_id, None)
        if str(effective.get("basis") or "") == "correction":
            return bool(str(effective.get("instance") or "").strip()) and str(effective["instance"]).strip() == str(actor).strip()
        records = load_records(repo_root)
        task_records = find_records_for_task(records, task_id)
        claims = task_records.get("claims", [])
        
        # Check if any claim record matches the actor
        for claim in claims:
            claim_actor = claim.get("actor") or claim.get("claimed_by")
            if claim_actor and str(claim_actor).strip() == str(actor).strip():
                return True
        return False
    except Exception:
        # If we can't load records, fail closed (deny body access)
        return False


def _map_controlled_execute_error(response: dict[str, Any], *, dry_run_tool: str = "lybra_intake_submit_dry_run") -> dict[str, Any]:
    blocking = " ".join(str(item) for item in response.get("blocking_reasons", []))
    errors = response.get("errors") if isinstance(response.get("errors"), list) else []
    first_message = ""
    if errors and isinstance(errors[0], dict):
        first_message = str(errors[0].get("message") or "")
    text = f"{blocking} {first_message}".lower()
    if "expired" in text:
        return _teaching_error(
            "TOKEN_EXPIRED",
            "The dry_run_token expired before confirm.",
            f"Run {dry_run_tool} again and confirm with the new dry_run_token.",
        )
    if "snapshot mismatch" in text:
        return _teaching_error(
            "SNAPSHOT_MISMATCH",
            "The workspace state no longer matches the dry-run snapshot.",
            f"Run {dry_run_tool} again before confirming.",
        )
    return _teaching_error(
        "CONTROLLED_EXECUTE_REJECTED",
        first_message or blocking or "Controlled execute rejected the confirm request.",
        f"Inspect the dry-run response, then run {dry_run_tool} again if appropriate.",
    )


def _owner_policy_ref_required(error_fn: Any, operation: str, requested_mode: str) -> dict[str, Any]:
    """AIPOS-F90 件①(缺陷②): OWNER_POLICY_REF_REQUIRED 的唯一文案——如实带出请求的 autonomy_mode(PreAuthorized 时
    owner_policy_ref = 覆盖驱动方的信封 policy_id; Supervised 时 = Owner 批准/策略引用), 禁写死模式名误报。"""
    mode = str(requested_mode or "").strip() or "(未给出)"
    if mode == AUTONOMY_MODE_PREAUTHORIZED:
        hint = "Pass owner_policy_ref = the policy_id of the Owner-signed envelope (project.json paths.policies_root, default 5_tasks/policies/) covering the driver and this card; `lybra loop` derives it."
    else:
        hint = "Pass the Owner approval or policy reference authorizing this supervised action."
    return error_fn(
        "OWNER_POLICY_REF_REQUIRED",
        f"owner_policy_ref is required for MCP {operation} (requested autonomy_mode={mode}).",
        hint,
    )


def _queue_claim_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(
        error_code,
        message,
        suggested_next_action,
        doc_ref=SUPERVISED_CLAIM_DOC_REF,
    )


def _queue_return_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(
        error_code,
        message,
        suggested_next_action,
        doc_ref="AIPOS-168 Supervised MCP Work Return Path Protocol",
    )


def _audit_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(
        error_code,
        message,
        suggested_next_action,
        doc_ref="AIPOS-177 Audit Dispatch And Verdict Protocol",
    )


def _normalize_selector(args: dict[str, Any]) -> tuple[str | None, str | None, dict[str, Any] | None]:
    task_id = str(args.get("task_id") or "").strip()
    task_path = str(args.get("task_path") or args.get("path") or "").strip()
    if bool(task_id) == bool(task_path):
        return None, None, _queue_claim_error(
            "INVALID_TASK_SELECTOR",
            "Exactly one of task_id or task_path is required.",
            "Call lybra_queue_claim_dry_run with exactly one task selector.",
        )
    return task_id or None, task_path or None, None


def _forbidden_queue_claim_fields(args: dict[str, Any]) -> list[str]:
    return sorted(key for key in args if key in FORBIDDEN_QUEUE_CLAIM_FIELDS)


def _forbidden_queue_return_fields(args: dict[str, Any]) -> list[str]:
    return sorted(key for key in args if key in FORBIDDEN_QUEUE_RETURN_FIELDS)


def _forbidden_audit_fields(args: dict[str, Any]) -> list[str]:
    return sorted(key for key in args if key in FORBIDDEN_AUDIT_FIELDS)


def _resolve_claim_instance(agent_instance: str, repo_root: Path) -> dict[str, Any]:
    profiles = load_agent_profiles(repo_root)
    resolution = resolve_instance_id(agent_instance, profiles)
    reg_available = registry_available()
    return {
        "profiles": profiles,
        "resolution": resolution,
        "canonical_agent_instance": resolution.get("canonical_instance_id"),
        "registry_available": reg_available,
    }


def _claim_owner_reasons() -> list[str]:
    return [
        "MCP Supervised queue_claim requires explicit Owner confirmation for this dry-run preview",
    ]


def _return_owner_reasons() -> list[str]:
    return [
        "MCP Supervised queue_return requires explicit Owner confirmation for this dry-run preview",
    ]


def _audit_dispatch_owner_reasons() -> list[str]:
    return [
        "MCP Supervised audit_dispatch requires explicit Owner confirmation for this dry-run preview",
    ]


def _audit_verdict_owner_reasons() -> list[str]:
    return [
        "MCP Supervised audit_verdict requires explicit Owner confirmation for this dry-run preview",
    ]


def _reported_tokens_value(args: dict[str, Any]) -> int | None:
    # AIPOS-250 (capability ledger): agent-REPORTED token count. Coerce to int or drop —
    # the gate records it as-reported, never measures or verifies it (disclosure #15).
    raw = args.get("reported_tokens")
    if isinstance(raw, bool) or raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _coerce_int_or_none(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _agent_runtime_value(args: dict[str, Any]) -> dict[str, Any] | None:
    # AIPOS-261 (capability ledger, additive): agent-REPORTED runtime bundle for a
    # return — {harness, model_self_reported, tokens_in, tokens_out}. The gate records
    # it as-reported, never measures or verifies it (same disclosure caliber as
    # actual_model/reported_tokens). Returns None when the caller sent nothing usable,
    # so old records simply lack the key (popup shows 未记录).
    raw = args.get("agent_runtime")
    if not isinstance(raw, dict):
        return None
    harness = str(raw.get("harness") or "").strip() or None
    model_self_reported = str(raw.get("model_self_reported") or "").strip() or None
    # AIPOS-F90 件②: 产品(artifact ingest)按会话记录定位器填写的运行时模型/出处/自报不一致标记——原样记录
    model = str(raw.get("model") or "").strip() or None
    model_source = str(raw.get("model_source") or "").strip() or None
    model_mismatch = raw.get("model_mismatch") if isinstance(raw.get("model_mismatch"), bool) else None
    tokens_in = _coerce_int_or_none(raw.get("tokens_in"))
    tokens_out = _coerce_int_or_none(raw.get("tokens_out"))
    bundle: dict[str, Any] = {}
    if harness:
        bundle["harness"] = harness
    if model:
        bundle["model"] = model
    if model_source:
        bundle["model_source"] = model_source
    if model_mismatch is not None:
        bundle["model_mismatch"] = model_mismatch
    if model_self_reported:
        bundle["model_self_reported"] = model_self_reported
    if tokens_in is not None:
        bundle["tokens_in"] = tokens_in
    if tokens_out is not None:
        bundle["tokens_out"] = tokens_out
    return bundle or None


def _claim_metadata(
    args: dict[str, Any],
    *,
    canonical_agent_instance: str,
    resolution_label: str = "unregistered",
    reg_available: bool = True,
    autonomy_mode: str = "Supervised",
    owner_policy_ref: str | None = None,
    owner_confirmation_required: bool = True,
    owner_confirmation_reasons: list[str] | None = None,
    binding_status: str | None = None,
) -> dict[str, Any]:
    return {
        "surface": "mcp",
        "operation": "queue_claim",
        # AIPOS-250: read the mode from the caller (Supervised default; PreAuthorized only when
        # the gate has confirmed a matching active envelope). Never trust a raw client-supplied
        # PreAuthorized — the gate sets this after a structural match.
        "autonomy_mode": str(autonomy_mode or "Supervised").strip() or "Supervised",
        "owner_policy_ref": str(owner_policy_ref if owner_policy_ref is not None else args.get("owner_policy_ref") or "").strip(),
        "agent_instance": str(args.get("agent_instance") or "").strip(),
        "canonical_agent_instance": canonical_agent_instance,
        # AIPOS-219 P5: FLAT bounded-map provenance marker (depth-1, readable on bare python)
        "identity_provenance": {
            "resolution": resolution_label,
            "registry_available": reg_available,
            # AIPOS-250B: informational binding status (binding_absent/binding_mismatch when
            # PreAuthorized falls back Supervised due to token identity gate).
            **(({"binding_status": binding_status} if binding_status else {})),
        },
        "runtime_profile": str(args.get("runtime_profile") or "").strip() or None,
        "active_session_id": str(args.get("active_session_id") or "").strip() or None,
        "context_bundle_ack": str(args.get("context_bundle_ack") or "").strip() or None,
        "claim_reason": str(args.get("claim_reason") or "").strip() or None,
        # AIPOS-250 (capability ledger): agent-reported, not gate-measured.
        "actual_model": str(args.get("actual_model") or "").strip() or None,
        "reported_tokens": _reported_tokens_value(args),
        "with_records_requested": bool(args.get("with_records", True)),
        "owner_confirmation_required": bool(owner_confirmation_required),
        "owner_confirmation_reasons": list(owner_confirmation_reasons) if owner_confirmation_reasons is not None else _claim_owner_reasons(),
        "lease_path": "claim_only",
        "lease_status": "proposed",
    }


def _return_metadata(
    args: dict[str, Any],
    *,
    canonical_agent_instance: str,
    resolution_label: str = "unregistered",
    reg_available: bool = True,
) -> dict[str, Any]:
    return {
        "surface": "mcp",
        "operation": "queue_return",
        "autonomy_mode": "Supervised",
        "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
        "agent_instance": str(args.get("agent_instance") or "").strip(),
        "canonical_agent_instance": canonical_agent_instance,
        # AIPOS-219 P5: FLAT bounded-map provenance marker (depth-1, readable on bare python)
        "identity_provenance": {
            "resolution": resolution_label,
            "registry_available": reg_available,
        },
        "claim_id": str(args.get("claim_id") or "").strip() or None,
        "active_session_id": str(args.get("active_session_id") or "").strip() or None,
        "return_reason": str(args.get("return_reason") or "").strip() or None,
        # AIPOS-250 (capability ledger): agent-reported, not gate-measured (disclosure #15).
        "actual_model": str(args.get("actual_model") or "").strip() or None,
        "reported_tokens": _reported_tokens_value(args),
        # AIPOS-261 (additive): optional agent-reported runtime bundle
        # {harness, model_self_reported, tokens_in, tokens_out}. Recorded as-reported,
        # never verified; absent → None (old records show 未记录 in the popup).
        "agent_runtime": _agent_runtime_value(args),
        # AIPOS-C1 大项B: derived from stage_contract — executor self-confirm → false
        "owner_confirmation_required": False,
        "owner_confirmation_reasons": [],
        "lease_path": "claim_only",
        "lease_status": "proposed",
        # AIPOS-F51: pass owner_confirmation_token through so dry_run self-check
        # waiver is reachable at the same stage as the判据 (not only at confirm).
        "owner_confirmation_token": str(args.get("owner_confirmation_token") or "").strip() or None,
    }


def _decorate_queue_claim_dry_run(response: dict[str, Any], *, args: dict[str, Any], canonical_agent_instance: str, envelope_error_info: dict[str, Any] | None = None) -> dict[str, Any]:
    data = response.get("data")
    if not isinstance(data, dict):
        data = {}
        response["data"] = data
    data.setdefault("mcp_claim", _claim_metadata(args, canonical_agent_instance=canonical_agent_instance))
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["agent_instance"] = str(args.get("agent_instance") or "").strip()
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = str(args.get("owner_policy_ref") or "").strip()
    # AIPOS-F9: attach envelope_error if PreAuthorized mode fell back to Supervised
    if envelope_error_info:
        response["envelope_error"] = envelope_error_info
    response["claim_policy"] = (
        data.get("updated_frontmatter", {}).get("claim_policy")
        if isinstance(data.get("updated_frontmatter"), dict)
        else None
    )
    response["claim_match_basis"] = response.get("actor_match")
    response["lease_preview"] = {
        "lease_path": "claim_only",
        "lease_status": "proposed",
        "active_lease_written": False,
        "next_required_action": "separate explicit lease activation before execution",
    }
    response["planned_records"] = []
    # AIPOS-C1 大项B: owner_confirmation_required derived from stage_contract.self_confirm_allowed.
    # Since AIPOS-328 allows executor self-confirm, owner_confirmation_required=false
    # (Owner doesn't need to participate; executor uses OWNER_CONFIRMED literal).
    response["owner_confirmation_required"] = False
    response["owner_confirmation_reasons"] = []
    response["owner_confirmation_token_required"] = OWNER_CONFIRMATION_TOKEN
    response["dry_run_token"] = response.get("dry_run_token") or response.get("dry_run_id")
    response["expires_at"] = response.get("dry_run_expires_at")
    response["confirmation_preview"] = {
        "envelope_version": "aipos-170.claim.v1",
        "operation": "queue_claim",
        "surface": "mcp",
        "autonomy_mode": "Supervised",
        "client_hint": "AIPOS-328: executor自行confirm。使用 lybra_queue_claim_confirm 带上 dry_run_token 与 owner_confirmation_token='OWNER_CONFIRMED'(字面常量,非秘密)。Owner不需参与此步骤。",
        "review_checklist": [
            "Verify task selector and planned pending-to-claimed move.",
            "Verify actor, agent_instance, canonical_agent_instance, and owner_policy_ref.",
            "Verify lease_status remains proposed and no worker is launched.",
            "PreAuthorized模式:直接复制confirm.arguments执行;Supervised模式才需Owner审批。",
        ],
        "task": {
            "task_id": response.get("data", {}).get("task_id") if isinstance(response.get("data"), dict) else args.get("task_id"),
            "task_path": response.get("data", {}).get("source_path") if isinstance(response.get("data"), dict) else args.get("task_path"),
            "current_status": "pending",
        },
        "actor": {
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "canonical_agent_instance": canonical_agent_instance,
        },
        "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
        "lease": response["lease_preview"],
        "preview": {
            "planned_writes": response.get("planned_writes", []),
            "planned_moves": response.get("planned_moves", []),
            "planned_records": [],
            "blocking_reasons": response.get("blocking_reasons", []),
            "warnings": response.get("warnings", []),
        },
        "confirm": {
            "tool_name": "lybra_queue_claim_confirm",
            "required_owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
            "arguments": {
                "dry_run_token": response.get("dry_run_token"),
                "actor": str(args.get("actor") or "").strip(),
                "agent_instance": str(args.get("agent_instance") or "").strip(),
                "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
                "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
            },
            "dry_run_token": response.get("dry_run_token"),
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "canonical_agent_instance": canonical_agent_instance,
            "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
        },
        "copyable_confirm_arguments": {
            "dry_run_token": response.get("dry_run_token"),
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
            "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
        },
    }
    return response


def _decorate_queue_return_dry_run(response: dict[str, Any], *, args: dict[str, Any], canonical_agent_instance: str) -> dict[str, Any]:
    data = response.setdefault("data", {})
    if isinstance(data, dict):
        data.setdefault("mcp_return", _return_metadata(args, canonical_agent_instance=canonical_agent_instance))
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["agent_instance"] = str(args.get("agent_instance") or "").strip()
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = str(args.get("owner_policy_ref") or "").strip()
    response["executor_status"] = "completed"
    response["audit_readiness"] = "ready"
    response["audit_status"] = "pending"
    response["lease_preview"] = {
        "lease_path": "claim_only",
        "lease_status": "proposed",
        "active_lease_written": False,
    }
    response["planned_records"] = []
    # AIPOS-C1 大项B: owner_confirmation_required derived from stage_contract.self_confirm_allowed.
    # AIPOS-328: executor self-confirm → owner_confirmation_required=false
    response["owner_confirmation_required"] = False
    response["owner_confirmation_reasons"] = []
    response["owner_confirmation_token_required"] = OWNER_CONFIRMATION_TOKEN
    response["dry_run_token"] = response.get("dry_run_token") or response.get("dry_run_id")
    response["expires_at"] = response.get("dry_run_expires_at")
    response["confirmation_preview"] = {
        "envelope_version": "aipos-168.v1",
        "operation": "queue_return",
        "surface": "mcp",
        "autonomy_mode": "Supervised",
        "client_hint": "AIPOS-328: executor自行confirm。使用 lybra_queue_return_confirm 带上 dry_run_token 与 owner_confirmation_token='OWNER_CONFIRMED'(字面常量,非秘密)。Owner不需参与此步骤。",
        "review_checklist": [
            "Verify returned work evidence is normalized and non-secret.",
            "Verify actor, agent_instance, canonical_agent_instance, and owner_policy_ref.",
            "Verify executor_status is completed and audit_readiness is ready.",
            "Verify lease_status remains proposed; no audit dispatch, audit PASS, or finalize occurs.",
            "328机制:直接复制confirm.arguments执行,无需等待Owner。",
        ],
        "task": {
            "task_id": response.get("data", {}).get("task_id") if isinstance(response.get("data"), dict) else args.get("task_id"),
            "task_path": response.get("data", {}).get("source_path") if isinstance(response.get("data"), dict) else args.get("task_path"),
            "current_status": "claimed",
        },
        "actor": {
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "canonical_agent_instance": canonical_agent_instance,
        },
        "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
        "return": response.get("return_preview"),
        "lease": response["lease_preview"],
        "preview": {
            "planned_writes": response.get("planned_writes", []),
            "planned_moves": response.get("planned_moves", []),
            "planned_records": [],
            "blocking_reasons": response.get("blocking_reasons", []),
            "warnings": response.get("warnings", []),
        },
        "confirm": {
            "tool_name": "lybra_queue_return_confirm",
            "required_owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
            "arguments": {
                "dry_run_token": response.get("dry_run_token"),
                "actor": str(args.get("actor") or "").strip(),
                "agent_instance": str(args.get("agent_instance") or "").strip(),
                "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
                "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
            },
            "dry_run_token": response.get("dry_run_token"),
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "canonical_agent_instance": canonical_agent_instance,
            "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
        },
        "copyable_confirm_arguments": {
            "dry_run_token": response.get("dry_run_token"),
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
            "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
        },
    }
    return response


def _decorate_audit_dry_run(response: dict[str, Any], *, args: dict[str, Any], canonical_agent_instance: str, operation: str) -> dict[str, Any]:
    confirm_tool = "lybra_audit_dispatch_confirm" if operation == RecordType.AUDIT_DISPATCH else "lybra_audit_verdict_confirm"
    owner_reasons = _audit_dispatch_owner_reasons() if operation == RecordType.AUDIT_DISPATCH else _audit_verdict_owner_reasons()
    data = response.get("data") if isinstance(response.get("data"), dict) else {}
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["agent_instance"] = str(args.get("agent_instance") or "").strip()
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = str(args.get("owner_policy_ref") or "").strip()
    response["reviewed_executor_instance"] = data.get("reviewed_executor_instance")
    response["reviewed_return_record_ref"] = data.get("reviewed_return_record_ref")
    response["audit_dispatch_record_ref"] = data.get("audit_dispatch_record_ref")
    response["verdict"] = response.get("verdict")
    blocking_text = " ".join(str(item) for item in response.get("blocking_reasons", []))
    if response.get("verdict") == Verdict.BLOCK and not response.get("error_code"):
        if "INDEPENDENCE_FAILED" in blocking_text:
            response["error_code"] = "INDEPENDENCE_FAILED"
        elif "MISSING_RETURN_RECORD" in blocking_text:
            response["error_code"] = "MISSING_RETURN_RECORD"
        elif "MISSING_AUDIT_DISPATCH_RECORD" in blocking_text:
            response["error_code"] = "MISSING_AUDIT_DISPATCH_RECORD"
        elif "MISSING_AUDIT_SESSION_RECORD" in blocking_text:
            response["error_code"] = "MISSING_AUDIT_SESSION_RECORD"
        else:
            response["error_code"] = "AUDIT_ACTION_BLOCKED"
    response["lease_preview"] = {
        "lease_path": "claim_only",
        "lease_status": "proposed",
        "active_lease_written": False,
    }
    # AIPOS-C1 大项B: owner_confirmation_required derived from stage_contract.self_confirm_allowed.
    # AIPOS-328: advisor/auditor self-confirm → owner_confirmation_required=false
    response["owner_confirmation_required"] = False
    response["owner_confirmation_reasons"] = []
    response["owner_confirmation_token_required"] = OWNER_CONFIRMATION_TOKEN
    response["dry_run_token"] = response.get("dry_run_token") or response.get("dry_run_id")
    response["expires_at"] = response.get("dry_run_expires_at")
    response["confirmation_preview"] = {
        "envelope_version": f"aipos-177.{operation}.v1",
        "operation": operation,
        "surface": "mcp",
        "autonomy_mode": "Supervised",
        "client_hint": "AIPOS-328: advisor/auditor自行confirm。使用对应confirm工具(lybra_audit_dispatch_confirm/lybra_audit_verdict_confirm)带上 dry_run_token 与 owner_confirmation_token='OWNER_CONFIRMED'(字面常量,非秘密)。Owner不需参与此步骤。",
        "review_checklist": [
            "Verify actor, agent_instance, canonical_agent_instance, and owner_policy_ref.",
            "Verify this action does not activate leases, finalize, or unblock accepted work.",
            "Verify auditor distinctness and provenance links.",
            "328机制:直接复制confirm.arguments执行,无需等待Owner。",
        ],
        "preview": {
            "planned_writes": response.get("planned_writes", []),
            "planned_moves": response.get("planned_moves", []),
            "blocking_reasons": response.get("blocking_reasons", []),
            "warnings": response.get("warnings", []),
            "data": {
                "reviewed_executor_instance": data.get("reviewed_executor_instance"),
                "reviewed_return_record_ref": data.get("reviewed_return_record_ref"),
                "audit_dispatch_record_ref": data.get("audit_dispatch_record_ref"),
                "audit_task_id": data.get("audit_task_id"),
                "verdict": data.get("verdict"),
            },
        },
        "confirm": {
            "tool_name": confirm_tool,
            "required_owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
            "arguments": {
                "dry_run_token": response.get("dry_run_token"),
                "actor": str(args.get("actor") or "").strip(),
                "agent_instance": str(args.get("agent_instance") or "").strip(),
                "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
                "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
            },
            "dry_run_token": response.get("dry_run_token"),
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "canonical_agent_instance": canonical_agent_instance,
            "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
        },
        "copyable_confirm_arguments": {
            "dry_run_token": response.get("dry_run_token"),
            "actor": str(args.get("actor") or "").strip(),
            "agent_instance": str(args.get("agent_instance") or "").strip(),
            "owner_policy_ref": str(args.get("owner_policy_ref") or "").strip(),
            "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
        },
    }
    return response


def _map_owner_decision_dry_run_error(response: dict[str, Any]) -> dict[str, Any]:
    blocking = " ".join(str(item) for item in response.get("blocking_reasons", []))
    if "owner_approval_evidence" in blocking:
        return _teaching_error(
            "MISSING_OWNER_APPROVAL_EVIDENCE",
            "owner_decision_record requires structured owner_approval_evidence.",
            "Add an AIPOS-110 owner_approval_evidence envelope, then call lybra_owner_decision_record_dry_run again.",
            doc_ref="AIPOS-110 Owner Approval Evidence; AIPOS-111 Owner Decision Record; AIPOS-112 writer",
        )
    if "scope" in blocking.lower() or "must match" in blocking:
        return _teaching_error(
            "DECISION_SCOPE_MISMATCH",
            "The decision record scope does not match its evidence or capability scope.",
            "Align applies_to, owner_approval_evidence, and capability_scope, then call lybra_owner_decision_record_dry_run again.",
            doc_ref="AIPOS-111 Owner Decision Record; AIPOS-112 writer",
        )
    return _teaching_error(
        "INVALID_OWNER_DECISION_RECORD",
        blocking or "owner_decision_record dry-run was rejected.",
        "Inspect blocking_reasons, fix the payload, then call lybra_owner_decision_record_dry_run again.",
        doc_ref="AIPOS-111 Owner Decision Record; AIPOS-112 writer",
    )


def _queue_card(repo_root: Path, task_id: str, request_id: str) -> dict[str, Any]:
    """AIPOS-F338: lybra_queue_list for one card (reads that card only): its state and claimer and, with a request id, what became of that
    request (controlled_execute.landing_state)."""
    from tools.aipos_cli.claim_identity import effective_claim_identity

    data: dict[str, Any] = {"tasks": []}
    with one_card_scope():
        card = find_task_by_id(task_id, repo_root)[0]
        if card is not None:
            claimer = effective_claim_identity(repo_root, task_id, card["metadata"], allow_card_fallback=True)["instance"]
            data["tasks"].append({"task_id": task_id, "queue_state": card["queue_state"], "metadata": {"claimed_by": claimer}})
    if request_id:
        data["action"] = landing_state(repo_root, task_id, request_id)
    return _tool_result({"ok": True, "operation": "get_queue", "data": data})


def lybra_queue_list(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """List queue tasks with project and instance scope filtering.
    
    AIPOS-R1 scope铁律: 按调用者token的(project, instance)返回任务。
    单项目token=该项目;多项目token=显式project参数或推断。
    绝不返回home-root全项目视图。
    
    AIPOS-F50 大项B: 口径统一——workspace_root 或治理根可解析时以其为准并与 token 域求交集,
    与 claim 走同样的 _resolve_queue_workspace 逻辑（而非仅看 token 域）。
    """
    args = arguments or {}
    
    # AIPOS-F50 大项B: 与 claim 走同样的 workspace 寻址
    # _resolve_queue_workspace: 显式 workspace_root + token 域验证, 或 token 项目域推导
    repo_root = _resolve_queue_workspace(args)
    
    # AIPOS-R1: 从token提取project和instance scope
    token = _capability_token()
    projects = token.get("projects")
    agent_instance = token.get("agent_instance")
    
    # 解析实际项目（与 workspace 寻址一致）
    project_scope: str | None = None
    try:
        project_scope = _resolve_active_project_for(repo_root, None)
    except (ValueError, FileNotFoundError, OSError):
        # 无法解析项目时，回退到 token 单项目推断（保持向后兼容）
        if projects and isinstance(projects, list) and len(projects) == 1:
            project_scope = str(projects[0])
    
    # AIPOS-F50: workspace 解析出的项目必须在 token 的 projects 域内（_resolve_queue_workspace 已校验）
    # 这里仅确保 project_scope 非空
    if not project_scope:
        if projects and isinstance(projects, list):
            if len(projects) == 1:
                project_scope = str(projects[0])
            elif len(projects) > 1:
                explicit_project = args.get("project")
                if explicit_project:
                    project_scope = str(explicit_project)
                else:
                    default_project = token.get("default_project")
                    if default_project:
                        project_scope = str(default_project)
                    else:
                        raise ValueError(
                            f"Multi-project token (projects={projects}) requires explicit 'project' argument "
                            f"or 'default_project' in token. Cannot infer project scope."
                        )
    
    if str(args.get("task_id") or "").strip():
        return _queue_card(repo_root, str(args["task_id"]).strip(), str(args.get("request_id") or "").strip())

    # Instance scope用于held检查(在classify时使用)
    instance_scope = str(agent_instance) if agent_instance else None
    
    return _tool_result(get_queue(
        repo_root=repo_root,
        project_scope=project_scope,
        instance_scope=instance_scope,
    ))


def lybra_project_status(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-242 (Slice D): the gate's OWN project view — read-only self-report.

    The single source of truth for the project view is the GATE, not the client (F-o3-2 /
    F-o3-18): clients must not guess the home with their own env/defaults, and `/project switch`
    must verify against THIS report instead of optimistically claiming the gate followed. Zero
    write; reuses the exact resolution the enforcement path uses (`_resolve_active_project_for`)
    and the same "established project" criterion as the single-project fallback
    (`_project_candidates`: 5_tasks/queue + project.json). Registered like every other tool —
    project-gated at the dispatch choke-point, NO exemption (an out-of-scope active project
    denies this tool too; the standardized deny message names the resolved project, which IS the
    honest signal clients surface).
    """
    _ = arguments or {}
    home_root = resolve_home_root()
    active: str | None = None
    resolution_error: str | None = None
    dispatch_mode = "auto"
    try:
        active = _resolve_active_project_for(_repo_root(), None)
        from tools.aipos_cli.workspace_config import get_dispatch_mode
        dispatch_mode = get_dispatch_mode(_repo_root())
    except (ValueError, FileNotFoundError, OSError) as exc:
        resolution_error = str(exc)
    return _tool_result(
        {
            "ok": True,
            "source": "gate",
            "home_root": str(home_root),
            "active_project": active,
            "resolution_error": resolution_error,
            "projects": _project_candidates(home_root),
            "workspace_root": str(_repo_root()),
            "dispatch_mode": dispatch_mode,
        }
    )


def lybra_gate_version(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-369: report the gate's runtime version (git commit + VERSION file).

    Returns the git commit hash the gate is ACTUALLY running from (live runtime snapshot),
    not the working tree. Used by lybra-deploy to verify deployment took effect via HTTP
    endpoint probe (not in-process import). Read-only; no auth required (deployment health check).
    
    AIPOS-FND-8: Fixed to read deployment snapshot commit (from VERSION file or product repo),
    not workspace (治理仓) HEAD. Uses __file__ to locate actual loaded code (follows symlinks
    to .deploy/current), then reads VERSION from that root.
    """
    _ = arguments or {}
    import subprocess
    from pathlib import Path
    import re

    version_info: dict[str, Any] = {"ok": True, "source": "gate_runtime"}
    
    # Find the directory where THIS code is actually loaded from (follows symlinks)
    # Gate loads tools.mcp_server from .deploy/current (via symlink), not workspace
    code_file = Path(__file__).resolve()  # resolve() follows symlinks
    # Go up: tools.py -> mcp_server/ -> tools/ -> repo root
    code_root = code_file.parent.parent.parent
    version_info["runtime_directory"] = str(code_root)

    # Priority 1: Read VERSION file's git_commit field (deployment snapshot ground truth)
    version_file = code_root / "VERSION"
    if version_file.exists():
        try:
            version_content = version_file.read_text().strip()
            version_info["version_file"] = version_content
            
            # Parse YAML-like format: git_commit: <hash>
            match = re.search(r'^git_commit:\s*([a-f0-9]{40})\s*$', version_content, re.MULTILINE)
            if match:
                commit = match.group(1)
                version_info["git_commit"] = commit
                version_info["git_commit_short"] = commit[:7]
                version_info["source"] = "VERSION_file"
            
            # AIPOS-R6S 大项B③: 自曝 deployment_provenance + 授权引用
            prov = re.search(r'^deployment_provenance:\s*(\S+)\s*$', version_content, re.MULTILINE)
            if prov:
                version_info["deployment_provenance"] = prov.group(1).strip()
            auth_type = re.search(r'^authorization_type:\s*(\S+)\s*$', version_content, re.MULTILINE)
            if auth_type:
                version_info["authorization_type"] = auth_type.group(1).strip()
            auth_ref = re.search(r'^authorization_ref:\s*(.+?)\s*$', version_content, re.MULTILINE)
            if auth_ref:
                version_info["authorization_ref"] = auth_ref.group(1).strip()
        except Exception as e:
            version_info["version_file_error"] = str(e)

    # Priority 2: Fallback to git in code root (non-deployed / dev mode)
    # Use code_root (product repo), NOT workspace, to avoid reading 治理仓 HEAD
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=code_root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            commit = result.stdout.strip()
            version_info["git_commit"] = commit
            version_info["git_commit_short"] = commit[:7]
            version_info["source"] = "git_code_root"
        else:
            version_info["git_error"] = result.stderr.strip()
    except Exception as e:
        version_info["git_error"] = str(e)

    return _tool_result(version_info)


def _gate_runtime_root() -> Path:
    """AIPOS-C4B: gate 自身的运行时快照根 (.deploy/current, 经 symlink 解析)。

    与 lybra_gate_version 同源: tools.py 被加载自 .deploy/current,
    __file__.resolve() 跟随 symlink 得到真实快照目录, 分发清单/文件内容从此读。
    """
    return Path(__file__).resolve().parent.parent.parent


def lybra_distribution_manifest(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-C4B 大项A②: 分发清单拉取面(gate 被动, 只读)。

    返回调用者角色(token 的 role)应得的分发清单: 每个分发物的文件列表 + sha256 哈希
    + 源 commit。工位侧 `lybra sync` 据此对比本地 _distributed 并只拉差异。

    红线: 本动词被动、只读, 不发治理内容, 不做任何推送。范围按角色 scope ——
    只返回调用者自己的角色清单, 不信任参数里的 role。
    """
    _ = arguments or {}
    cap = _capability_token()
    role = str(cap.get("role") or "").strip()
    if not role:
        return _error_result("lybra_distribution_manifest: cannot resolve caller role", category="SCOPE_ERROR")

    # AIPOS-F26 大项C: pass role_class to support custom role class expansion
    role_class = str(cap.get("role_class") or "").strip() or None

    from tools.distribution_manifest import build_role_manifest, get_product_commit
    root = _gate_runtime_root()
    try:
        role_manifest = build_role_manifest(root, role, role_class=role_class)
    except FileNotFoundError as e:
        return _error_result(f"distribution source missing in gate runtime: {e}", category="DISTRIBUTION_ERROR")
    except ValueError as e:
        return _error_result(f"distribution manifest build failed: {e}", category="DISTRIBUTION_ERROR")

    payload = {
        "ok": True,
        "manifest_version": 1,
        "product_commit": get_product_commit(root),
        "role": role,
        "harness": role_manifest["harness"],
        "distributions": role_manifest["distributions"],
    }
    return _tool_result(payload)


def lybra_distribution_fetch(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-C4B 大项A②: 分发文件内容拉取(gate 被动, 只读)。

    按 distribution_id + 文件相对路径返回 base64 内容。路径经分发清单校验,
    越界(path traversal / 非清单内文件)即拒。工位发起 pull; 本动词零推送。
    """
    args = arguments or {}
    cap = _capability_token()
    role = str(cap.get("role") or "").strip()
    if not role:
        return _error_result("lybra_distribution_fetch: cannot resolve caller role", category="SCOPE_ERROR")

    distribution_id = str(args.get("distribution_id") or "").strip()
    paths = args.get("paths")
    if not distribution_id or not isinstance(paths, list) or not paths:
        return _error_result("lybra_distribution_fetch requires distribution_id + paths[]")

    from tools.distribution_manifest import build_role_manifest
    import base64
    root = _gate_runtime_root()
    # AIPOS-F26 大项C: pass role_class to support custom role class expansion
    role_class = str(cap.get("role_class") or "").strip() or None
    try:
        role_manifest = build_role_manifest(root, role, role_class=role_class)
    except (FileNotFoundError, ValueError) as e:
        return _error_result(f"distribution manifest build failed: {e}", category="DISTRIBUTION_ERROR")

    dist = next((d for d in role_manifest["distributions"] if d["distribution_id"] == distribution_id), None)
    if dist is None:
        return _error_result(f"distribution_id not in role manifest: {distribution_id}", category="DISTRIBUTION_ERROR")

    # 合法路径集合(白名单): 只允许清单内声明的文件
    allowed: dict[str, str] = {}
    for f in dist["files"]:
        allowed[f["path"]] = f["sha256"]

    src_root = (root / dist["source_path"]).resolve()
    if dist.get("source_is_file"):
        # 文件型分发物(charter/schema): source_path 就是文件本身, 读面是它的父目录
        src_root = src_root.parent
    files: list[dict[str, Any]] = []
    for rel in paths:
        rel_s = str(rel)
        if rel_s not in allowed:
            return _error_result(f"path not in manifest for {distribution_id}: {rel_s}", category="DISTRIBUTION_ERROR")
        abs_path = (src_root / rel_s).resolve()
        # path traversal 防护: 解析后必须仍在源目录内
        if not str(abs_path).startswith(str(src_root) + "/") or not abs_path.is_file():
            return _error_result(f"path escapes distribution source: {rel_s}", category="DISTRIBUTION_ERROR")
        content = abs_path.read_bytes()
        files.append({"path": rel_s, "content_b64": base64.b64encode(content).decode("ascii")})

    return _tool_result({"ok": True, "distribution_id": distribution_id, "files": files})


def lybra_validate(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    _ = arguments or {}
    return _tool_result(get_validate(repo_root=_repo_root()))


def lybra_task_preview(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    task_id = args.get("task_id")
    path = args.get("path")
    include_body = bool(args.get("include_body", False))
    if bool(str(task_id or "").strip()) == bool(str(path or "").strip()):
        return _error_result("Exactly one of task_id or path is required")
    if include_body and not _verb_scope_allowed("lybra_task_preview", "conditional_scope"):
        return _verb_scope_denied("lybra_task_preview", "lybra_task_preview with include_body", "conditional_scope")
    
    # AIPOS-366: claim-before-work gate — body requires a valid claim record
    if include_body:
        # Determine actor: explicit arg, or infer from capability token
        actor = str(args.get("actor")).strip() if args.get("actor") else None
        if not actor:
            cap = _capability_token()
            actor = str(cap.get("agent_instance") or cap.get("role") or "").strip() or None
        
        if actor and task_id:
            # task_id is the primary selector; if path is used, we'd need to resolve it to task_id first
            resolved_task_id = str(task_id).strip() if task_id else None
            if resolved_task_id and not _check_actor_has_claim(resolved_task_id, actor, _repo_root()):
                return _tool_result(
                    {
                        "ok": False,
                        "verdict": Verdict.BLOCK,
                        "error_code": "CLAIM_REQUIRED",
                        "operation": "lybra_task_preview",
                        "message": (
                            f"Task body access requires a valid claim record for actor '{actor}' on task '{resolved_task_id}'. "
                            "Claim the task first using the claim workflow before requesting include_body=true."
                        ),
                        "doc_ref": "AIPOS-366 claim-before-work hard enforcement",
                        "suggested_next_action": "Claim the task before requesting body content.",
                    },
                    is_error=True,
                )
    
    response = get_preview(
        task_id=str(task_id).strip() if task_id else None,
        path=str(path).strip() if path else None,
        actor=str(args.get("actor")).strip() if args.get("actor") else None,
        repo_root=_repo_root(),
        include_body=include_body,
    )
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_return_content(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-320: read-only tool that returns the RETURN.md body for a task card.
    Path is strictly confined to the declared Return location <project.json paths.return_root>/<task_id>/ within the gate
    workspace (AIPOS-F89 件① H9: 唯一推导 next_resolver._return_artifact_path, 禁写死 task_cards/<ID>/RETURN.md).
    Requires queue_claim scope (held by executor and auditor tokens)."""
    if not _verb_scope_allowed("lybra_return_content"):
        return _verb_scope_denied("lybra_return_content", "lybra_return_content")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _error_result("task_id is required", category="VALIDATION_ERROR")
    # Path escape prevention: task_id must not contain path separators or traversal
    if "/" in task_id or "\\" in task_id or ".." in task_id:
        return _error_result(
            f"task_id contains invalid characters for path construction: {task_id!r}",
            category="PATH_ESCAPE_BLOCKED",
        )
    repo_root = _repo_root()
    from tools.aipos_cli.next_resolver import _return_artifact_path
    from tools.schema_loader import SchemaLoadError

    try:
        return_body_path = _return_artifact_path(repo_root, task_id)
    except (SchemaLoadError, OSError, ValueError) as exc:
        return _error_result(f"Return 落点声明读取失败(project.json paths.return_root): {exc}", category="RETURN_LOCATION_UNDECLARED")
    return_body_rel = str(return_body_path)
    # Double-check path confinement after resolution
    try:
        return_body_rel = return_body_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return _error_result(
            f"return_body path escapes workspace: {return_body_rel}",
            category="PATH_ESCAPE_BLOCKED",
        )
    if not return_body_path.is_file():
        return _error_result(
            f"No RETURN.md found for task {task_id} at {return_body_rel}. "
            "The task may not have been returned yet, or the return did not include a return_body.",
            category="RETURN_CONTENT_NOT_FOUND",
        )
    content = return_body_path.read_text(encoding="utf-8")
    return _tool_result(
        {
            "ok": True,
            "verdict": Verdict.PASS,
            "operation": "return_content",
            "task_id": task_id,
            "return_body_path": return_body_rel,
            "return_body": content,
            "return_body_size": len(content),
        },
        is_error=False,
    )


def lybra_context_pack_build(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    path = str(args.get("path") or "").strip()
    orchestration_id = str(args.get("orchestration_id") or "").strip()
    if sum(bool(value) for value in (task_id, path, orchestration_id)) != 1:
        return _error_result("Exactly one of task_id, path, or orchestration_id is required")
    response = get_context_pack_preview(
        task_id=task_id or None,
        path=path or None,
        orchestration_id=orchestration_id or None,
        repo_root=_repo_root(),
    )
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_intake_submit_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_intake_submit_dry_run"):
        return _verb_scope_denied("lybra_intake_submit_dry_run", "intake submit tools")
    args = arguments or {}
    response = submit_external_intake(args, dry_run=True, repo_root=_repo_root(), actor=str(args.get("actor") or "mcp.client"))
    text = " ".join(str(item) for item in response.get("blocking_reasons", []))
    if response.get("verdict") == Verdict.BLOCK and "Invalid source_tag format" in text:
        return _teaching_error(
            "INVALID_SOURCE",
            "source_tag is invalid for external intake.",
            "Use a lowercase registered source_tag from external_intake_registry.md, then call lybra_intake_submit_dry_run again.",
            doc_ref="AIPOS-106 External Intake Registry Protocol; AIPOS-107 source_tag field",
        )
    return _tool_result(response, is_error=not bool(response.get("ok", False)) or response.get("verdict") == Verdict.BLOCK)


def lybra_intake_submit_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_intake_submit_confirm"):
        return _verb_scope_denied("lybra_intake_submit_confirm", "intake submit tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _teaching_error(
            "MISSING_DRY_RUN_TOKEN",
            "lybra_intake_submit_confirm requires dry_run_token from a prior dry-run response.",
            "Call lybra_intake_submit_dry_run first, then pass its dry_run_token to lybra_intake_submit_confirm.",
        )
    response = execute_dry_run(
        dry_run_token,
        str(args.get("actor") or "mcp.client"),
        owner_confirmation_token=str(args.get("owner_confirmation_token") or "") or None,
        repo_root=_repo_root(),
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_intake_submit_dry_run")
    return _tool_result(response, is_error=False)


# ---------------------------------------------------------------------------
# AIPOS-F303A: Owner 委托门动词(`lybra owner delegate issue --confirm` / `lybra owner confirm --confirm` 薄壳两跳)。
# 授权类写入只经门: 门按 token 核定 Owner 凭据(owner 类 + owner_confirm scope, is_owner_credential)后调
# tools/aipos_cli/owner_delegation 单一实现; 撤销 / list / show 不设门动词(本地离线, 急停不依赖门)。
# dry-run token 存储(内存 + TTL 600s, 与 _ENROLL_CODE_DRY_RUNS 同形制), 绑定调用方身份, confirm 用存下的已校验入参重跑
# (scope 在 confirm 时重判: 中途撤销注册表 scope 即失效)。
# ---------------------------------------------------------------------------

_OWNER_DELEGATION_DRY_RUNS: dict[str, dict[str, Any]] = {}
_OWNER_DELEGATION_DRY_RUN_TTL_SECONDS = 600
_OWNER_DELEGATION_CONFIRM_KNOWN_ARGS = frozenset({"dry_run_token", "owner_confirmation_token", "workspace_root"})
_OWNER_DELEGATION_LANGS = frozenset({"zh", "en"})


def _owner_delegation_lang(args: dict[str, Any], default: str = "zh") -> str:
    """CLI --lang 透传(仅 zh / en; 其它值回落 zh), 只影响门应答 message 的语种, 不影响判定。"""
    lang = str(args.get("lang") or default).strip().lower()
    return lang if lang in _OWNER_DELEGATION_LANGS else "zh"
_OWNER_DELEGATION_ISSUE_KNOWN_ARGS = frozenset(
    {
        "delegate_instance",
        "projects",
        "allowed_ops",
        "expires_at",
        "owner_intent_ref",
        "delegation_id",
        "challenge_id",
        "actor",
        "lang",
        "workspace_root",
    }
)
_OWNER_CHALLENGE_CONFIRM_KNOWN_ARGS = frozenset({"challenge_id", "actor", "lang", "workspace_root"})
# AIPOS-F306 件③: rebind 对(Owner-only; 顾问自改绑 = REBIND_REQUIRES_OWNER 门侧拒, 不建 dry-run 令牌)
_OWNER_DELEGATION_REBIND_KNOWN_ARGS = frozenset(
    {"from_delegation", "to_instance", "projects", "allowed_ops", "expires_at", "owner_intent_ref", "no_revoke_old", "actor", "lang", "workspace_root"}
)


def _owner_delegation_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _owner_delegation_prune(now: datetime | None = None) -> None:
    cutoff = iso_z(now or utc_now())
    for token in [t for t, rec in _OWNER_DELEGATION_DRY_RUNS.items() if str(rec.get("expires_at") or "") <= cutoff]:
        _OWNER_DELEGATION_DRY_RUNS.pop(token, None)


def _owner_delegation_caller_binding() -> str:
    """调用方身份绑定串(非秘密): role_class|role|token_ref|agent_instance。"""
    cap = _capability_token()
    return "|".join(
        [
            str(cap.get("role_class") or cap.get("role") or ""),
            str(cap.get("role") or ""),
            str(cap.get("token_ref") or cap.get("token_id") or ""),
            _delegated_actor_id(cap),
        ]
    )


def _owner_delegation_capability() -> dict[str, Any]:
    """门侧核定的调用方能力(role / role_class / 注册表实时 scope / 实例), 交核心实现 is_owner_credential 判定。"""
    cap = _capability_token()
    role = str(cap.get("role") or "").strip()
    role_class = str(cap.get("role_class") or "").strip() or None
    try:
        scopes = list(get_role_scopes(role, role_class=role_class) or [])
    except Exception:  # 注册表不可读 = fail-closed
        scopes = []
    return {"role": role, "role_class": role_class or role, "scopes": scopes, "agent_instance": _delegated_actor_id(cap)}


def _owner_delegation_owner_only(verb: str, code: str, *, label: str) -> dict[str, Any] | None:
    """Owner 凭据闸(先于 scope 判): lybra-advisor / 其它角色 = 专用拒因码(CHALLENGE_CONFIRM_REQUIRES_OWNER)。"""
    from tools.aipos_cli.owner_delegation import delegation_text, is_owner_credential

    cap = _owner_delegation_capability()
    if is_owner_credential(capability=cap):
        return None
    if not _is_lybra_advisor_delegated_caller() and not _verb_scope_allowed(verb):
        return _verb_scope_denied(verb, label)
    return _teaching_error(
        code,
        delegation_text(code, role=str(cap.get("role_class") or cap.get("role") or "unknown")),
        "Ask the Owner to run this step with the Owner credential (lybra owner ...); lybra-advisor never holds owner_confirm.",
        doc_ref="AIPOS-F303A verbs.schema lybra_owner_delegation",
        verb_name=verb,
    )


def _owner_delegation_issue_gate(verb: str, issue_args: dict[str, Any] | None) -> tuple[bool, dict[str, Any] | None]:
    """issue 对的凭据闸: Owner 凭据 = 签发 / 修订全量; 持 owner_delegated 的 lybra-advisor 只能就 delegation_id 指向自己名下的
    委托申请扩权(Tier3 delegation_expand 挑战 → Owner 确认 → 带 challenge_id 重跑); 其它 = DELEGATION_ISSUE_REQUIRES_OWNER。
    issue_args=None 为取令牌前的预判(受托顾问留到取回已存入参后再判)。返回 (is_owner, 错误)。"""
    from tools.aipos_cli.owner_delegation import delegation_text, is_owner_credential, show_delegation

    cap = _owner_delegation_capability()
    if is_owner_credential(capability=cap):
        return True, None
    if not _verb_scope_allowed(verb):
        return False, _verb_scope_denied(verb, "Owner delegation issue tools")
    delegated = _is_lybra_advisor_delegated_caller()
    if delegated and issue_args is None:
        return False, None
    if (
        delegated
        and str((issue_args or {}).get("delegation_id") or "").strip()
        and str((issue_args or {}).get("delegate_instance") or "").strip() == _delegated_actor_id()
    ):
        # AIPOS-F303A 返工 F-2: delegation_id 指向的既有委托必须属于调用方(禁接管别的顾问名下的委托); 不匹配 = 直接拒, 不建挑战。
        # 委托不存在 / 已撤销交核心实现按同一真相返回(DELEGATION_NOT_FOUND / DELEGATION_REVOKED)
        did = str((issue_args or {}).get("delegation_id") or "").strip()
        existing = show_delegation(resolve_home_root(), did, include_revisions=False)
        if existing is not None and str(existing.get("delegate_instance") or "") != _delegated_actor_id():
            return False, _teaching_error(
                "DELEGATION_EXPAND_SELF_ONLY",
                delegation_text("DELEGATION_EXPAND_SELF_ONLY", delegation_id=did),
                "An advisor may only request expansion of a delegation whose delegate_instance is itself; "
                "the Owner issues / expands other advisors' delegations directly.",
                doc_ref="AIPOS-F303A verbs.schema lybra_owner_delegation",
                verb_name=verb,
            )
        return False, None
    return False, _teaching_error(
        "DELEGATION_ISSUE_REQUIRES_OWNER",
        delegation_text("DELEGATION_ISSUE_REQUIRES_OWNER", role=str(cap.get("role_class") or cap.get("role") or "unknown")),
        "Ask the Owner to issue the delegation (Owner credential); an advisor may only request expansion of its own delegation "
        "(pass delegation_id and its own delegate_instance).",
        doc_ref="AIPOS-F303A verbs.schema lybra_owner_delegation",
        verb_name=verb,
    )


def _owner_delegation_challenge_gate(verb: str, _issue_args: dict[str, Any] | None) -> tuple[bool, dict[str, Any] | None]:
    """challenge confirm 对的凭据闸: 只认 Owner 凭据(两跳同一凭据), lybra-advisor 自确认 = CHALLENGE_CONFIRM_REQUIRES_OWNER(验收 d)。"""
    from tools.aipos_cli.owner_delegation import is_owner_credential

    if is_owner_credential(capability=_owner_delegation_capability()):
        return True, None
    return False, _owner_delegation_owner_only(verb, "CHALLENGE_CONFIRM_REQUIRES_OWNER", label="Owner challenge confirm tools")


def _owner_delegation_store(kind: str, args: dict[str, Any]) -> tuple[str, str]:
    now = utc_now()
    token = f"owndeleg_{os.urandom(16).hex()}"
    expires_at = iso_z(now + timedelta(seconds=_OWNER_DELEGATION_DRY_RUN_TTL_SECONDS))
    _OWNER_DELEGATION_DRY_RUNS[token] = {
        "kind": kind,
        "args": dict(args),
        "binding": _owner_delegation_caller_binding(),
        "created_at": iso_z(now),
        "expires_at": expires_at,
    }
    _owner_delegation_prune(now)
    return token, expires_at


def _owner_delegation_take(kind: str, dry_run_token: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """取回(并一次性消费)未过期、同种类、同调用方身份绑定的 dry-run 记录; 任一不符 = (None, teaching error)。"""
    rec = _OWNER_DELEGATION_DRY_RUNS.get(dry_run_token)
    if rec is None or str(rec.get("kind") or "") != kind:
        return None, _teaching_error(
            "STALE_DRY_RUN",
            f"dry_run_token not found or expired: {dry_run_token[:16]}...",
            "Run the dry_run verb again and confirm with the new dry_run_token (TTL = 600s, in-memory, single use).",
        )
    _OWNER_DELEGATION_DRY_RUNS.pop(dry_run_token, None)
    if str(rec.get("expires_at") or "") <= iso_z(utc_now()):
        return None, _teaching_error(
            "TOKEN_EXPIRED",
            "The dry_run_token expired before confirm.",
            "Run the dry_run verb again and confirm with the new dry_run_token.",
        )
    if str(rec.get("binding") or "") != _owner_delegation_caller_binding():
        return None, _teaching_error(
            "DRY_RUN_CALLER_MISMATCH",
            "The dry_run_token was issued to a different credential than the one confirming.",
            "Each credential confirms its own dry_run; run the dry_run verb again with the confirming credential.",
        )
    return rec, None


def _owner_delegation_confirm_gate(
    verb: str, args: dict[str, Any], *, kind: str, known: frozenset[str], gate_fn: Callable[..., tuple[bool, dict[str, Any] | None]]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """confirm 类动词公共闸: 未知参 → 凭据预判(gate_fn(verb, None)) → 令牌(一次性取回) → OWNER_CONFIRMED 字面 → 凭据全判(gate_fn(verb, 已存入参))。
    返回 (记录, 错误)。"""
    unknown = sorted(set(args) - known)
    if unknown:
        return None, _teaching_error(
            "UNKNOWN_PARAMETER",
            f"{verb} received unknown parameter(s): {', '.join(unknown)}. Known: {', '.join(sorted(known))}.",
            "Retry with only the known parameters (issue parameters belong to the dry_run stage).",
        )
    _, denied = gate_fn(verb, None)
    if denied is not None:
        return None, denied
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return None, _teaching_error(
            "MISSING_DRY_RUN_TOKEN",
            f"{verb} requires dry_run_token from the dry_run stage; run the dry_run first and pass its token.",
            "Run the dry_run verb, then confirm with the returned dry_run_token and owner_confirmation_token='OWNER_CONFIRMED'.",
        )
    if str(args.get("owner_confirmation_token") or "").strip() != OWNER_CONFIRMATION_TOKEN:
        return None, _teaching_error(
            "OWNER_CONFIRMATION_REQUIRED",
            f"{verb} requires owner_confirmation_token='{OWNER_CONFIRMATION_TOKEN}' (AIPOS-328).",
            "Re-run the dry_run, then confirm with owner_confirmation_token='OWNER_CONFIRMED' and the dry_run_token.",
        )
    rec, err = _owner_delegation_take(kind, dry_run_token)
    if err is not None:
        return None, err
    _, denied = gate_fn(verb, dict(rec.get("args") or {}))
    if denied is not None:
        return None, denied
    return rec, None


def _owner_delegation_issue_args(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "delegate_instance": str(args.get("delegate_instance") or "").strip(),
        "projects": _owner_delegation_list(args.get("projects")),
        "allowed_ops": _owner_delegation_list(args.get("allowed_ops")) or None,
        "expires_at": str(args.get("expires_at") or "").strip() or None,
        "owner_intent_ref": str(args.get("owner_intent_ref") or "").strip(),
        "delegation_id": str(args.get("delegation_id") or "").strip() or None,
        "challenge_id": str(args.get("challenge_id") or "").strip() or None,
    }


def lybra_owner_delegation_issue_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F303A: Owner delegation issue / expand (gate dry-run; Owner credential verified gate-side)."""
    args = arguments or {}
    unknown = sorted(set(args) - _OWNER_DELEGATION_ISSUE_KNOWN_ARGS)
    if unknown:
        return _teaching_error(
            "UNKNOWN_PARAMETER",
            f"lybra_owner_delegation_issue_dry_run received unknown parameter(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(_OWNER_DELEGATION_ISSUE_KNOWN_ARGS))}.",
            "Retry with only the known parameters (home_root is the gate's own; never client-supplied).",
        )
    issue_args = _owner_delegation_issue_args(args)
    is_owner, denied = _owner_delegation_issue_gate("lybra_owner_delegation_issue_dry_run", issue_args)
    if denied is not None:
        return denied
    from tools.aipos_cli.owner_delegation import issue_delegation

    cap = _owner_delegation_capability()
    # Owner 直签永不触发 Tier3(不造挑战); 受托顾问扩权 = 预演即造挑战(门侧落 _lybra/challenges, 同参待确认复用)
    preview = issue_delegation(
        resolve_home_root(),
        issuer_role=str(cap.get("role") or ""),
        issuer_capability=cap,
        issuer_instance=_delegated_actor_id(),
        dry_run=True,
        create_challenge_on_tier3=not is_owner,
        lang=_owner_delegation_lang(args),
        **issue_args,
    )
    if not preview.get("ok"):
        return _delegation_teaching_error(preview)
    token, expires_at = _owner_delegation_store("issue", {**issue_args, "lang": _owner_delegation_lang(args)})
    return _tool_result(
        {
            "ok": True,
            "operation": "lybra_owner_delegation_issue_dry_run",
            "dry_run": True,
            "wrote": False,
            "home_root": str(resolve_home_root()),
            "preview": preview.get("preview"),
            "delegation_id": preview.get("delegation_id"),
            "revision": preview.get("revision"),
            "coexisting_delegations": preview.get("coexisting_delegations"),
            "message": preview.get("message"),
            "dry_run_token": token,
            "dry_run_expires_at": expires_at,
            "client_hint": (
                "AIPOS-F303A: the gate verified an Owner credential. confirm = lybra_owner_delegation_issue_confirm with "
                "dry_run_token and owner_confirmation_token='OWNER_CONFIRMED' (a literal constant, not a secret)."
            ),
        }
    )


def lybra_owner_delegation_issue_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F303A: confirm Owner delegation issue / expand — writes the append-only revision via the single implementation."""
    args = arguments or {}
    rec, err = _owner_delegation_confirm_gate(
        "lybra_owner_delegation_issue_confirm",
        args,
        kind="issue",
        known=_OWNER_DELEGATION_CONFIRM_KNOWN_ARGS,
        gate_fn=_owner_delegation_issue_gate,
    )
    if err is not None:
        return err
    from tools.aipos_cli.owner_delegation import issue_delegation

    cap = _owner_delegation_capability()
    result = issue_delegation(
        resolve_home_root(),
        issuer_role=str(cap.get("role") or ""),
        issuer_capability=cap,
        issuer_instance=_delegated_actor_id(),
        dry_run=False,
        create_challenge_on_tier3=False,
        lang=_owner_delegation_lang(rec.get("args") or {}),
        **{k: v for k, v in dict(rec.get("args") or {}).items() if k != "lang"},
    )
    if not result.get("ok"):
        return _delegation_teaching_error(result)
    result.update({"operation": "lybra_owner_delegation_issue_confirm", "home_root": str(resolve_home_root()), "via": "gate"})
    return _tool_result(result)


def lybra_owner_challenge_confirm_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F303A: Owner-only confirmation of a Tier3 one-time challenge (gate dry-run)."""
    args = arguments or {}
    unknown = sorted(set(args) - _OWNER_CHALLENGE_CONFIRM_KNOWN_ARGS)
    if unknown:
        return _teaching_error(
            "UNKNOWN_PARAMETER",
            f"lybra_owner_challenge_confirm_dry_run received unknown parameter(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(_OWNER_CHALLENGE_CONFIRM_KNOWN_ARGS))}.",
            "Retry with only the known parameters.",
        )
    denied = _owner_delegation_owner_only(
        "lybra_owner_challenge_confirm_dry_run", "CHALLENGE_CONFIRM_REQUIRES_OWNER", label="Owner challenge confirm tools"
    )
    if denied is not None:
        return denied
    from tools.aipos_cli.owner_delegation import confirm_challenge

    challenge_id = str(args.get("challenge_id") or "").strip()
    cap = _owner_delegation_capability()
    preview = confirm_challenge(
        resolve_home_root(),
        challenge_id=challenge_id,
        confirmer_role=str(cap.get("role") or ""),
        confirmer_capability=cap,
        confirmer_actor=_delegated_actor_id(),
        dry_run=True,
        lang=_owner_delegation_lang(args),
    )
    if not preview.get("ok"):
        return _delegation_teaching_error(preview)
    token, expires_at = _owner_delegation_store("challenge_confirm", {"challenge_id": challenge_id, "lang": _owner_delegation_lang(args)})
    return _tool_result(
        {
            "ok": True,
            "operation": "lybra_owner_challenge_confirm_dry_run",
            "dry_run": True,
            "wrote": False,
            "home_root": str(resolve_home_root()),
            "challenge_id": challenge_id,
            "challenge": preview.get("challenge"),
            # 返工 F-2/F-3: 预演顶层直出 delegation_id / 受托人 / 基线修订 / 扩权前后差异(或关键参数), Owner 不必翻 challenge 对象
            "delegation_id": preview.get("delegation_id"),
            "delegate_instance": preview.get("delegate_instance"),
            "base_revision": preview.get("base_revision"),
            "diff": preview.get("diff"),
            "params": preview.get("params"),
            "message": preview.get("message"),
            "dry_run_token": token,
            "dry_run_expires_at": expires_at,
            "client_hint": (
                "AIPOS-F303A: confirm = lybra_owner_challenge_confirm_confirm with dry_run_token and "
                "owner_confirmation_token='OWNER_CONFIRMED' (a literal constant, not a secret)."
            ),
        }
    )


def lybra_owner_challenge_confirm_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F303A: confirm a Tier3 challenge — Owner credential only; writes the challenge state (one-time, consumed on use)."""
    args = arguments or {}
    rec, err = _owner_delegation_confirm_gate(
        "lybra_owner_challenge_confirm_confirm",
        args,
        kind="challenge_confirm",
        known=_OWNER_DELEGATION_CONFIRM_KNOWN_ARGS,
        gate_fn=_owner_delegation_challenge_gate,
    )
    if err is not None:
        return err
    from tools.aipos_cli.owner_delegation import confirm_challenge

    cap = _owner_delegation_capability()
    result = confirm_challenge(
        resolve_home_root(),
        challenge_id=str(rec["args"].get("challenge_id") or ""),
        confirmer_role=str(cap.get("role") or ""),
        confirmer_capability=cap,
        confirmer_actor=_delegated_actor_id(),
        dry_run=False,
        lang=_owner_delegation_lang(rec.get("args") or {}),
    )
    if not result.get("ok"):
        return _delegation_teaching_error(result)
    result.update({"operation": "lybra_owner_challenge_confirm_confirm", "home_root": str(resolve_home_root()), "via": "gate"})
    return _tool_result(result)


def _owner_delegation_rebind_gate(verb: str, _rebind_args: dict[str, Any] | None) -> tuple[bool, dict[str, Any] | None]:
    """rebind 对的凭据闸: 只认 Owner 凭据(两跳同一凭据), lybra-advisor 自改绑 = REBIND_REQUIRES_OWNER(fail-closed)。"""
    from tools.aipos_cli.owner_delegation import is_owner_credential

    if is_owner_credential(capability=_owner_delegation_capability()):
        return True, None
    return False, _owner_delegation_owner_only(verb, "REBIND_REQUIRES_OWNER", label="Owner delegation rebind tools")


def _owner_delegation_rebind_args(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "from_delegation": str(args.get("from_delegation") or "").strip(),
        "to_instance": str(args.get("to_instance") or "").strip(),
        "projects": _owner_delegation_list(args.get("projects")) or None,
        "allowed_ops": _owner_delegation_list(args.get("allowed_ops")) or None,
        "expires_at": str(args.get("expires_at") or "").strip() or None,
        "owner_intent_ref": str(args.get("owner_intent_ref") or "").strip(),
        "no_revoke_old": bool(args.get("no_revoke_old", False)),
    }


def lybra_owner_delegation_rebind_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F306 件③: Owner delegation rebind (gate dry-run; Owner credential verified gate-side; zero writes)."""
    args = arguments or {}
    unknown = sorted(set(args) - _OWNER_DELEGATION_REBIND_KNOWN_ARGS)
    if unknown:
        return _teaching_error(
            "UNKNOWN_PARAMETER",
            f"lybra_owner_delegation_rebind_dry_run received unknown parameter(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(_OWNER_DELEGATION_REBIND_KNOWN_ARGS))}.",
            "Retry with only the known parameters (home_root is the gate's own; never client-supplied).",
        )
    rebind_args = _owner_delegation_rebind_args(args)
    _, denied = _owner_delegation_rebind_gate("lybra_owner_delegation_rebind_dry_run", rebind_args)
    if denied is not None:
        return denied
    from tools.aipos_cli.owner_delegation import rebind_delegation

    cap = _owner_delegation_capability()
    preview = rebind_delegation(
        resolve_home_root(),
        issuer_role=str(cap.get("role") or ""),
        issuer_capability=cap,
        dry_run=True,
        lang=_owner_delegation_lang(args),
        **rebind_args,
    )
    if not preview.get("ok"):
        return _delegation_teaching_error(preview)
    token, expires_at = _owner_delegation_store("rebind", {**rebind_args, "lang": _owner_delegation_lang(args)})
    return _tool_result(
        {
            "ok": True,
            "operation": "lybra_owner_delegation_rebind_dry_run",
            "dry_run": True,
            "wrote": False,
            "home_root": str(resolve_home_root()),
            "from_delegation": preview.get("from_delegation"),
            "to_instance": preview.get("to_instance"),
            "preview": preview.get("preview"),
            "coexisting_delegations": preview.get("coexisting_delegations"),
            "message": preview.get("message"),
            "handoff": preview.get("handoff"),
            "dry_run_token": token,
            "dry_run_expires_at": expires_at,
            "client_hint": (
                "AIPOS-F306: the gate verified an Owner credential. confirm = lybra_owner_delegation_rebind_confirm with "
                "dry_run_token and owner_confirmation_token='OWNER_CONFIRMED' (a literal constant, not a secret)."
            ),
        }
    )


def lybra_owner_delegation_rebind_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F306 件③: confirm Owner delegation rebind — revoke old + issue new (rebound_from) via the single implementation."""
    args = arguments or {}
    rec, err = _owner_delegation_confirm_gate(
        "lybra_owner_delegation_rebind_confirm",
        args,
        kind="rebind",
        known=_OWNER_DELEGATION_CONFIRM_KNOWN_ARGS,
        gate_fn=_owner_delegation_rebind_gate,
    )
    if err is not None:
        return err
    from tools.aipos_cli.owner_delegation import rebind_delegation

    cap = _owner_delegation_capability()
    result = rebind_delegation(
        resolve_home_root(),
        issuer_role=str(cap.get("role") or ""),
        issuer_capability=cap,
        dry_run=False,
        lang=_owner_delegation_lang(rec.get("args") or {}),
        **{k: v for k, v in dict(rec.get("args") or {}).items() if k != "lang"},
    )
    if not result.get("ok"):
        return _delegation_teaching_error(result)
    result.update({"operation": "lybra_owner_delegation_rebind_confirm", "home_root": str(resolve_home_root()), "via": "gate"})
    return _tool_result(result)


def lybra_owner_decision_record_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_owner_decision_record_dry_run"):
        return _verb_scope_denied("lybra_owner_decision_record_dry_run", "owner decision record tools")
    args = arguments or {}
    # AIPOS-F78B 件④b: 按入参 workspace_root 落盘(经 _resolve_queue_workspace 校验 token projects scope), 禁写进 token 默认工作区
    try:
        repo_root = _resolve_queue_workspace(args)
    except ValueError as exc:
        return _teaching_error("WORKSPACE_ROOT_INVALID", str(exc), "Pass a workspace_root the token is scoped to, or omit it.")
    # AIPOS-F274 件④: 跨项目签发追溯字段只由门算(凭据所属项目 / 目标项目), 客户端自带的同名字段丢弃(防伪造);
    # project = dispatch 路由键(已在 dispatch_tool 定目标并判项目域), 不进决策 payload(否则信封合成路径读它而确认重放读不到 = 快照不符)
    from tools.aipos_cli.owner_decision_writer import DELEGATION_TRACE_FIELDS, SCOPE_TRACE_FIELDS
    from tools.project_resolution import cross_project_trace

    raw_intent_ref = str(args.get("owner_intent_ref") or "").strip() or None
    raw_delegation_id = str(args.get("delegation_id") or "").strip() or None
    raw_challenge_id = str(args.get("challenge_id") or "").strip() or None
    args = {
        k: v
        for k, v in args.items()
        if k not in SCOPE_TRACE_FIELDS and k not in DELEGATION_TRACE_FIELDS and k not in ("project", "challenge_id")
    }
    try:
        target_project = _resolve_active_project_for(repo_root, None)
    except (ValueError, FileNotFoundError, OSError):
        target_project = None  # 目标根无可读项目声明 = 不可归属, 不写追溯(writer 自会按其声明拒或放)
    trace = cross_project_trace(_capability_token(), target_project) if target_project else None
    if trace:
        args.update(trace)
    deleg_meta: dict[str, Any] | None = None
    if _is_lybra_advisor_delegated_caller():
        from tools.aipos_cli.owner_delegation import check_delegated_op

        delegate = _delegated_actor_id()
        op_name, op_params = _infer_owner_decision_delegated_op(args)
        chk = check_delegated_op(
            resolve_home_root(),
            delegate,
            target_project or repo_root.name,
            op_name,
            op_params,
            owner_intent_ref=raw_intent_ref,
            delegation_id=raw_delegation_id,
            challenge_id=raw_challenge_id,
            consume_challenge=False,
            create_challenge_on_tier3=True,
        )
        if not chk.get("allowed"):
            return _delegation_teaching_error(chk)
        args.update(chk["trace"])
        # 如实记录 lybra-advisor 实际身份，绝不伪装为 owner
        args["decided_by_ref"] = delegate
        args["captured_by"] = delegate
        args["actor"] = delegate
        deleg_meta = {
            "delegate": delegate,
            "project": target_project or repo_root.name,
            "op": op_name,
            "params": op_params,
            "owner_intent_ref": chk["trace"]["owner_intent_ref"],
            "delegation_id": chk["trace"]["delegation_id"],
            "challenge_id": raw_challenge_id,
        }
    response = record_owner_decision(args, dry_run=True, repo_root=repo_root, actor=str(args.get("actor") or "mcp.client"))
    if deleg_meta is not None and response.get("dry_run_token"):
        tok_obj = get_dry_run(str(response["dry_run_token"]))
        if tok_obj is not None and isinstance(tok_obj.plan, dict):
            tok_obj.plan["_delegation_meta"] = deleg_meta
    if response.get("verdict") == Verdict.BLOCK:
        return _map_owner_decision_dry_run_error(response)
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_owner_decision_record_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_owner_decision_record_confirm"):
        return _verb_scope_denied("lybra_owner_decision_record_confirm", "owner decision record tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _teaching_error(
            "MISSING_DRY_RUN_TOKEN",
            "lybra_owner_decision_record_confirm requires dry_run_token from a prior dry-run response.",
            "Call lybra_owner_decision_record_dry_run first, then pass its dry_run_token to lybra_owner_decision_record_confirm.",
            doc_ref="AIPOS-109 MCP-native discipline; AIPOS-112 owner_decision_record writer",
        )
    owner_confirmation_token = str(args.get("owner_confirmation_token") or "") or None
    # AIPOS-250: when this owner decision GRANTS a PreAuthorized autonomy envelope, the confirm is
    # the ONE Owner hand-confirmation that arms the envelope (red line 1). Gate it exactly like the
    # other consequential confirms — additionally require the Owner-only owner_confirm scope AND the
    # explicit OWNER_CONFIRMED token, so an autonomy envelope can never be armed without the Owner.
    token = get_dry_run(dry_run_token)
    plan_data = token.plan.get("data") if token is not None and isinstance(token.plan, dict) else None
    deleg_meta = token.plan.get("_delegation_meta") if token is not None and isinstance(token.plan, dict) else None
    grants_policy = bool(plan_data.get("autonomy_policy_grant")) if isinstance(plan_data, dict) else False
    if _is_lybra_advisor_delegated_caller():
        if not isinstance(deleg_meta, dict):
            return _teaching_error(
                "DELEGATION_NOT_FOUND",
                "Delegated confirm requires a dry-run created under a verified delegation.",
                "Run lybra_owner_decision_record_dry_run with owner_intent_ref first.",
            )
        from tools.aipos_cli.owner_delegation import check_delegated_op

        chk = check_delegated_op(
            resolve_home_root(),
            _delegated_actor_id(),
            str(deleg_meta.get("project") or ""),
            str(deleg_meta.get("op") or ""),
            deleg_meta.get("params") if isinstance(deleg_meta.get("params"), dict) else {},
            owner_intent_ref=str(deleg_meta.get("owner_intent_ref") or ""),
            delegation_id=str(deleg_meta.get("delegation_id") or "") or None,
            challenge_id=str(deleg_meta.get("challenge_id") or "") or None,
            consume_challenge=True,
            create_challenge_on_tier3=False,
        )
        if not chk.get("allowed"):
            return _delegation_teaching_error(chk)
    elif grants_policy or bool((plan_data or {}).get("branch_initialization")):
        if not _verb_scope_allowed("lybra_owner_decision_record_confirm", "conditional_scope"):
            return _verb_scope_denied("lybra_owner_decision_record_confirm", "owner decision record autonomy-policy grant (Owner-only)", "conditional_scope")
        if owner_confirmation_token != OWNER_CONFIRMATION_TOKEN:
            return _teaching_error(
                "OWNER_CONFIRMATION_REQUIRED",
                "Arming a PreAuthorized autonomy envelope requires owner_confirmation_token: OWNER_CONFIRMED.",
                "Present the policy grant preview to the Owner, then retry confirm with owner_confirmation_token set to OWNER_CONFIRMED.",
            )
    # AIPOS-F78B 件④b: confirm 与 dry_run 同根(入参 workspace_root, token projects scope 校验)
    try:
        repo_root = _resolve_queue_workspace(args)
    except ValueError as exc:
        return _teaching_error("WORKSPACE_ROOT_INVALID", str(exc), "Pass the same workspace_root used at dry_run.")
    confirm_actor = _delegated_actor_id() if _is_lybra_advisor_delegated_caller() else str(args.get("actor") or "mcp.client")
    response = execute_dry_run(
        dry_run_token,
        confirm_actor,
        owner_confirmation_token=owner_confirmation_token,
        repo_root=repo_root,
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_owner_decision_record_dry_run")
    return _tool_result(response, is_error=False)


def _draft_publish_owner_reasons() -> list[str]:
    return ["Gated MCP draft_publish requires explicit Owner confirmation for this dry-run preview"]


def lybra_draft_publish_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    # AIPOS-204 / F-c4: gated publish surface. Visible with the draft_publish scope (the
    # planner / AI-authoring publisher).
    # AIPOS-342 (甲案): owner_confirmation_required set to False — publishing a card is NOT
    # a gate (Owner裁定 DL 05-10). The card lands in pending and waits for an agent to claim;
    # the real gates (envelope, red lines, audit, owner_verify, deploy) are unchanged.
    if not _verb_scope_allowed("lybra_draft_publish_dry_run"):
        return _verb_scope_denied("lybra_draft_publish_dry_run", "gated draft publish tools")
    args = arguments or {}
    path = str(args.get("path") or "").strip()
    if not path:
        return _teaching_error(
            "DRAFT_PATH_REQUIRED",
            "lybra_draft_publish_dry_run requires path (the draft to publish).",
            "Pass path to the draft under 5_tasks/drafts/, then review the preview before confirm.",
        )
    response = publish_draft(
        path,
        dry_run=True,
        repo_root=_repo_root(),
        actor=str(args.get("actor") or "mcp.client"),
        owner_confirmation_required_override=False,
        owner_confirmation_reasons_override=None,
    )
    return _tool_result(response, is_error=not bool(response.get("ok", False)) or response.get("verdict") == Verdict.BLOCK)


def lybra_draft_publish_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_draft_publish_confirm"):
        return _verb_scope_denied("lybra_draft_publish_confirm", "gated draft publish tools")
    # AIPOS-342 (甲案): owner_confirm scope check REMOVED from draft_publish_confirm.
    # Owner裁定 (DL 05-10): publishing a card is NOT a gate — the card lands in pending
    # and waits for an agent to claim; the real gates (envelope, red lines, independent
    # audit, owner_verify, deploy) are unchanged. Requiring Owner to confirm every
    # publish was proven unworkable. The planner (now holding draft_publish) can complete
    # the full publish flow without the Owner manually running a confirm command.
    # The owner_confirmation_token parameter is no longer required for draft_publish.
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _teaching_error(
            "MISSING_DRY_RUN_TOKEN",
            "lybra_draft_publish_confirm requires dry_run_token from a prior lybra_draft_publish_dry_run response.",
            "Call lybra_draft_publish_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    # AIPOS-342 (甲案): owner_confirmation_token is no longer required for draft_publish.
    # Publishing a card is NOT a gate (Owner裁定 DL 05-10). Pass empty token; execute_dry_run
    # will not require it because the dry-run plan has owner_confirmation_required=False.
    response = execute_dry_run(
        dry_run_token,
        str(args.get("actor") or "mcp.client"),
        owner_confirmation_token=None,
        repo_root=_repo_root(),
        confirmer=_confirmer_attribution(),
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_draft_publish_dry_run")
    response["surface"] = "mcp"
    response["provenance"] = {
        "event_type": "mcp_draft_publish",
        "actor": str(args.get("actor") or "mcp.client"),
        "surface": "mcp",
        "transport": "mcp",
        "result": response.get("verdict"),
        "dry_run_id": dry_run_token,
    }
    return _tool_result(response, is_error=False)


def lybra_draft_submit_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    # AIPOS-249 (planner slice): land a task-card DRAFT into 5_tasks/drafts/. Visible with the
    # draft_submit scope (the planner). Reuses the existing draft_create controlled-execute op —
    # the target path is DRAFTS_DIR / draft_slug(task_id).md (constant dir + regex-locked slug,
    # draft_validator.py), so the caller passes NO path field and CANNOT write outside drafts/.
    if not _verb_scope_allowed("lybra_draft_submit_dry_run"):
        return _verb_scope_denied("lybra_draft_submit_dry_run", "planner draft submit tools")
    args = arguments or {}
    response = create_draft(args, dry_run=True, repo_root=_repo_root(), actor=str(args.get("actor") or "mcp.client"))
    return _tool_result(response, is_error=not bool(response.get("ok", False)) or response.get("verdict") == Verdict.BLOCK)


def lybra_draft_submit_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    # AIPOS-249: submit confirm does NOT require owner_confirm — a draft is a PROPOSAL, not truth.
    # The Owner gate is at PUBLISH (drafts -> queue/pending = lybra_draft_publish, which the planner
    # lacks AND which requires owner_confirm). So a planner can fill the drafts zone autonomously,
    # but landing into truth is structurally Owner-gated.
    if not _verb_scope_allowed("lybra_draft_submit_confirm"):
        return _verb_scope_denied("lybra_draft_submit_confirm", "planner draft submit tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _teaching_error(
            "MISSING_DRY_RUN_TOKEN",
            "lybra_draft_submit_confirm requires dry_run_token from a prior lybra_draft_submit_dry_run response.",
            "Call lybra_draft_submit_dry_run first, review the rendered draft, then confirm with its dry_run_token.",
        )
    response = execute_dry_run(
        dry_run_token,
        str(args.get("actor") or "mcp.client"),
        owner_confirmation_token=None,
        repo_root=_repo_root(),
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_draft_submit_dry_run")
    return _tool_result(response, is_error=False)


def _driver_token_identity(cap: dict[str, Any]) -> str | None:
    """AIPOS-F78 前置零①: 请求 token 是否是声明的驱动方(roles.schema driver.role_class)。是 → 返回其角色类名(信封可按角色覆盖);
    否 → None。声明缺失 = 出声 + None(存量行为)。"""
    try:
        from tools.aipos_cli.two_phase_shell_factory import driver_role_class

        wanted = driver_role_class()
    except Exception as exc:  # SchemaLoadError: 声明缺, 出声不吞, 走存量身份门
        import sys

        print(f"Warning: roles.schema driver 声明读取失败, 信封身份门按卡实例判定: {exc}", file=sys.stderr)
        return None
    role = str(cap.get("role") or "").strip()
    role_class = str(cap.get("role_class") or "").strip() or role
    if role_class == wanted:
        return wanted
    return None


def _loop_envelope_allowed_verbs() -> set[str]:
    """AIPOS-F78B 件③: 信封授权的账务动词集合——唯一声明 verbs.schema lybra_loop.envelope.allowed_verbs(loop 与门同读)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    loop = (load_schema("verbs").get("verbs") or {}).get("lybra_loop") or {}
    verbs = (loop.get("envelope") or {}).get("allowed_verbs") or []
    if not verbs:
        raise SchemaLoadError("verbs.schema.json lybra_loop.envelope.allowed_verbs 未声明")
    return {str(v) for v in verbs}


def _envelope_rejection(error_code: str, reason: str, *, verb: str) -> dict[str, Any]:
    """信封未匹配 → BLOCK + transitions envelope_guards 出口(与 claim 路径同一声明源)。"""
    guard = _load_envelope_guard_declaration(error_code) or {}
    next_step = guard.get("next_step") or {}
    action = str(next_step.get("action") or "请顾问核对信封(project.json paths.policies_root, 缺省 5_tasks/policies/)是否覆盖驱动方身份与本卡, 或 `lybra envelope mint` 申领")
    return _teaching_error(
        error_code,
        f"PreAuthorized one-stage {verb} not released: {str(guard.get('error_message') or reason)}",
        action,
        severity=str(guard.get("severity") or "needs_human"),
    )


def _match_envelope_for_identities(
    repo_root: Path,
    *,
    policy: dict[str, Any],
    snapshot: dict[str, Any],
    task_id: str,
    identities: list[tuple[str, str, str | None]],
    released_count: int | None,
    audit_subject_rule: bool = True,
    card_released: bool = False,
) -> tuple[bool, str, str | None]:
    """AIPOS-F134: 门侧逐请求核验给定信封——判定对象经 autonomy_policy.envelope_subject(与 loop 同一主体规则; 信封带
    task_selector_lane_repo 时解析卡 lane 指称), 身份三元组(驱动方 = driver_envelope_identities, 与 loop find_envelope 同一构造)
    逐个交 match_claim_envelope(唯一判据), 任一匹配即放行。未匹配原因取首个已过身份覆盖的三元组(否则末个), 与原单次调用同口径。
    audit_subject_rule=False(驱动方非认领动词, 既有口径): 判定对象 = 本卡自身字段(不做审计卡→被审卡映射), lane 亦取本卡。
    AIPOS-F192: card_released = 本卡链已由该信封放行(autonomy_policy.envelope_quota_state 唯一判据)= 额度谓词不拦, 原样交 match_claim_envelope。"""
    subject_id, subject_mode, subject_project, subject_lane = envelope_subject(
        repo_root, task_id=str(snapshot.get("task_id") or task_id or ""), task_mode=str(snapshot.get("task_mode") or ""),
        project=str(snapshot.get("project") or ""),
        reviewed_task_id=str(snapshot.get("reviewed_task_id") or "") if audit_subject_rule else "",
        lane=snapshot.get("lane") if isinstance(snapshot.get("lane"), dict) else None,
        with_lane=bool(policy.get("task_selector_lane_repo")))
    now = utc_now()
    outcome: tuple[bool, str, str | None] | None = None
    for agent_instance, actor, claiming_role in identities:
        matched, reason, error_code = match_claim_envelope(
            policy=policy, task_id=subject_id, task_mode=subject_mode, project=subject_project,
            agent_instance=agent_instance, actor=actor, now=now, released_count=released_count,
            claiming_role=claiming_role, lane=subject_lane, card_released=card_released,
        )
        if matched:
            return matched, reason, error_code
        if outcome is None or outcome[2] == "ENVELOPE_AGENT_NOT_COVERED":
            outcome = (matched, reason, error_code)
    return outcome if outcome is not None else (False, "no envelope identity to match", "ENVELOPE_AGENT_NOT_COVERED")


def _match_driver_envelope(
    repo_root: Path,
    *,
    owner_policy_ref: str,
    task_id: str,
    verb: str,
) -> tuple[str | None, dict[str, Any] | None]:
    """AIPOS-F78B 件③: 驱动方 token 一阶段放行判据(claim 之外的账务动词 return/verdict/close)。
    请求 token 须为声明的驱动方(roles.schema driver.role_class); verb ∈ verbs.schema lybra_loop.envelope.allowed_verbs;
    owner_policy_ref 命名的信封经 autonomy_policy.match_claim_envelope(同一 matcher)覆盖驱动方身份(token 绑定实例/角色名/角色类)
    与本卡。返回 (policy_id, None) 放行, 或 (None, BLOCK 结果)。"""
    cap = _capability_token()
    driver_identity = _driver_token_identity(cap)
    if not driver_identity:
        return None, _teaching_error(
            "ENVELOPE_DRIVER_ONLY",
            f"autonomy_mode PreAuthorized for {verb} is a driver-token one-stage protocol (roles.schema driver.role_class); "
            f"this bearer's role is '{cap.get('role') or 'unknown'}'.",
            "Submit ledger verbs with the driver token, or use autonomy_mode Supervised.",
        )
    from tools.schema_loader import SchemaLoadError

    try:
        allowed = _loop_envelope_allowed_verbs()
    except (SchemaLoadError, OSError, ValueError) as exc:  # 声明缺/坏 = 出声拒, 不静默回落
        return None, _teaching_error("ENVELOPE_DECLARATION_MISSING", str(exc), "Restore verbs.schema lybra_loop.envelope.allowed_verbs.")
    if verb not in allowed:
        return None, _teaching_error(
            "ENVELOPE_VERB_NOT_ALLOWED",
            f"verb '{verb}' is not in the envelope-authorized set {sorted(allowed)} (verbs.schema lybra_loop.envelope.allowed_verbs).",
            "Use autonomy_mode Supervised for this verb.",
        )
    policy_ref = str(owner_policy_ref or "").strip()
    if not policy_ref:
        return None, _teaching_error("OWNER_POLICY_REF_REQUIRED", "owner_policy_ref (envelope policy_id) is required for PreAuthorized one-stage.",
                                     "Pass the policy_id of the Owner-signed envelope covering the driver.")
    policy = load_policy(repo_root, policy_ref)
    if policy is None:
        return None, _envelope_rejection("ENVELOPE_POLICY_NOT_FOUND", f"owner_policy_ref {policy_ref} does not resolve", verb=verb)
    migrated_to = None if is_authorization(policy) else authorization_superseded_policies(repo_root).get(policy_ref)
    if migrated_to:  # AIPOS-F224: 已迁入项目授权的旧信封 = superseded(不再放行, 改用该授权)
        return None, _envelope_rejection("ENVELOPE_STATUS_NOT_ACTIVE",
                                         f"envelope {policy_ref} migrated into project grant {migrated_to} (superseded)", verb=verb)
    snapshot = load_task_snapshot(repo_root, task_id=task_id, path=None)
    if snapshot is None:
        return None, _teaching_error("TASK_NOT_FOUND", f"task {task_id} not found in queue (frontmatter task_id lookup).",
                                     "Check the task_id; cards are matched by frontmatter task_id, not file name.")
    bound = str(cap.get("agent_instance") or "").strip()
    role_name = str(cap.get("role") or "").strip()
    # AIPOS-F192: 用量 = 已放行根业务卡数; 本卡链已由本信封放行 = 后续步骤(交回 / 派审 / 裁决 / 合入 / 结案)不受额度拦截
    quota = envelope_quota_state(repo_root, policy_ref, str(snapshot.get("task_id") or task_id or ""), count=False)
    released = quota["used"]
    # 身份集合 = {token 绑定实例(缺则角色类), 角色类, 角色名}——信封 agent_or_role 写其一即覆盖驱动方
    # AIPOS-F134 件①: 集合唯一构造 autonomy_policy.driver_envelope_identities(loop find_envelope 同用); 件③: 判定对象 + lane 经 envelope_subject
    matched, reason, error_code = _match_envelope_for_identities(
        repo_root, policy=policy, snapshot=snapshot, task_id=task_id,
        identities=driver_envelope_identities(bound, role_name, driver_identity), released_count=released, audit_subject_rule=False,
        card_released=bool(quota["card_released"]),
    )
    trace_envelope({"phase": "_match_driver_envelope", "verb": verb, "task_id": task_id, "owner_policy_ref": policy_ref,
                    "driver_identity": driver_identity, "bound": bound, "role": role_name, "matched": matched, "reason": reason,
                    "error_code": error_code, "released_count": released, "card_released": bool(quota["card_released"]),
                    "card_root": quota["root"]})
    if not matched:
        return None, _envelope_rejection(error_code or "ENVELOPE_AGENT_NOT_COVERED", reason, verb=verb)
    return policy_ref, None


def _driver_one_stage_confirmer(policy_id: str) -> dict[str, Any]:
    """一阶段落记录的 confirmer 归因 = Owner 签的信封(与 claim 自动放行同形), submitted_by 仍=驱动方 token 实例。"""
    return {
        "confirmer_role": f"autonomy_policy:{AUTONOMY_MODE_PREAUTHORIZED}",
        "confirmer_token_ref": policy_id,
        "confirmer_token_fingerprint": "",
        "submitted_by": _confirmer_attribution().get("submitted_by"),
    }


def _match_claim_envelope(
    repo_root: Path,
    *,
    owner_policy_ref: str,
    task_id: str | None,
    task_path: str | None,
    canonical_agent_instance: str,
    actor: str,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
    """Return (owner_policy_ref, binding_status, error_code, quota_info) iff it names an active Owner-signed envelope that strictly
    matches this claim; else (None, binding_status_reason, error_code, None). Loading a policy for a ref that
    does not resolve returns (None, None, None, None) (★A1 anti-forgery: a ref to a nonexistent/unauthorized policy
    grants nothing). binding_status is informational for identity_provenance when falling back Supervised.
    AIPOS-F9: error_code maps to transitions.schema.json envelope_guards for structured next_step.
    AIPOS-F44A: quota_info carries remaining quota and low water warning when matched."""
    # AIPOS-250B: PreAuthorized identity gate (zero-dependency, token authority).
    # The claim's agent_instance (and actor) MUST match the canonical instance bound to the
    # request token in connection.json. No binding or mismatch → fall back Supervised.
    # This is the authoritative identity source (Owner-minted token binding), not self-reported.
    # AIPOS-PRERELEASE-1: trace every outer envelope condition to stderr (→ journald) as
    # gate-side evidence (repo_root / capability identity / binding / policy load / snapshot /
    # queue_state / released count / final release switch). The inner match_claim_envelope
    # emits its own per-predicate trace. Behavior is unchanged — only observability is added.
    cap = _capability_token()
    bound = str(cap.get("agent_instance") or "").strip()
    claiming_role = str(cap.get("role") or "").strip()
    trace = {
        "phase": "_match_claim_envelope",
        "repo_root": str(repo_root),
        "request_project": REQUEST_PROJECT.get(),
        "owner_policy_ref": owner_policy_ref,
        "task_id": task_id,
        "task_path": task_path,
        "canonical_agent_instance": canonical_agent_instance,
        "actor": actor,
        "capability": {
            "agent_instance": bound,
            "role": claiming_role,
            "projects": cap.get("projects"),
            "default_project": cap.get("default_project"),
        },
    }

    def _emit(stage, matched_policy_id, binding_status, **extra):
        t = dict(trace)
        t["stage"] = stage
        t["matched_policy_id"] = matched_policy_id
        t["binding_status"] = binding_status
        t.update(extra)
        trace_envelope(t)

    # AIPOS-F78 前置零①: 账务动词由驱动方 token 提交(roles.schema driver.role_class), actor/agent_instance=卡实例。
    # 驱动方身份 = token 绑定实例(或其 role_class); 信封 agent_or_role 覆盖驱动方即一阶段放行, 卡实例不参与身份判定。
    driver_identity = _driver_token_identity(cap)
    if driver_identity:
        # AIPOS-F78B 件③: 身份集合 = {绑定实例(缺则角色类), 角色类, 角色名}——chris 信封写 agent_or_role: hbj-advisor(自定义角色名)亦覆盖
        envelope_instance = bound or driver_identity
        envelope_actor = driver_identity
        _emit("identity_gate", None, "driver_token", reason="ledger verb submitted by declared driver token; envelope identity = driver",
              driver_identity=driver_identity)
    else:
        envelope_instance, envelope_actor = canonical_agent_instance, actor
        if not bound:
            # Token has no agent_instance binding → PreAuthorized unavailable (backward-compatible).
            _emit("identity_gate", None, "binding_absent", reason="token has no agent_instance binding")
            return None, "binding_absent", None, None
        if bound != canonical_agent_instance or bound != actor:
            # Identity mismatch: claim self-report doesn't match token authority → fall back Supervised.
            _emit("identity_gate", None, "binding_mismatch", reason="claim self-report does not match token-bound agent_instance")
            return None, "binding_mismatch", None, None
    policy = load_policy(repo_root, owner_policy_ref)
    if policy is None:
        _emit("policy_load", None, None, policy_loaded=False)
        return None, None, None, None
    migrated_to = None if is_authorization(policy) else authorization_superseded_policies(repo_root).get(str(owner_policy_ref or "").strip())
    if migrated_to:  # AIPOS-F224: 已迁入项目授权的旧信封 = superseded(不再放行; 回落 Supervised, 拒因码同撤销)
        _emit("policy_migrated", None, None, policy_loaded=True, migrated_to=migrated_to)
        return None, None, "ENVELOPE_STATUS_NOT_ACTIVE", None
    snapshot = load_task_snapshot(repo_root, task_id=task_id, path=task_path)
    if snapshot is None:
        _emit("snapshot_load", None, None, policy_loaded=True, snapshot_loaded=False)
        return None, None, None, None
    # Envelope auto-release covers only pending (claimable) queue tasks — anything else drops to
    # the Supervised path (which will itself surface why the task is not claimable).
    queue_state = str(snapshot.get("queue_state") or "").strip()
    if queue_state != "pending":
        _emit("queue_state_guard", None, None, policy_loaded=True, snapshot_loaded=True,
              queue_state=queue_state, reason="envelope covers pending tasks only")
        return None, None, None, None
    # AIPOS-F192: 用量 = 已放行根业务卡数; 本卡(审计卡 / 复审卡 / 返工派生卡等)链已由本信封放行 = 认领不另扣、不受额度拦截
    quota = envelope_quota_state(repo_root, owner_policy_ref, str(snapshot.get("task_id") or task_id or ""))
    released = int(quota["used"])
    # AIPOS-363 S4: carry the calling role so an envelope may name an AIPOS-352 custom role
    # (e.g. agent_or_role: kaia-asst) and still match an agent claiming under that role.
    # The role is read from the Owner-minted capability token (authoritative, not self-reported).
    # AIPOS-F90 件①: 信封 task_selector 判定对象(审计卡 = 被审卡), 与驱动方 loop 同一规则 autonomy_policy.envelope_subject
    # AIPOS-F134 件①: 驱动方身份集合唯一构造 driver_envelope_identities(与 loop find_envelope / _match_driver_envelope 同一函数);
    # 非驱动方(卡实例自认领)仍为单一三元组。件③: 判定对象与 lane 指称经 envelope_subject(_match_envelope_for_identities 内)
    identities = (driver_envelope_identities(bound, claiming_role, driver_identity) if driver_identity
                  else [(envelope_instance, envelope_actor, claiming_role or None)])
    matched, inner_reason, error_code = _match_envelope_for_identities(
        repo_root, policy=policy, snapshot=snapshot, task_id=str(task_id or ""), identities=identities, released_count=released,
        card_released=bool(quota["card_released"]),
    )
    _emit("final", owner_policy_ref if matched else None, None,
          policy_loaded=True, snapshot_loaded=True, queue_state=queue_state,
          released_count=released, card_released=bool(quota["card_released"]), card_root=quota["root"],
          inner_matched=matched, inner_reason=inner_reason,
          error_code=error_code, release_switch=matched)
    # AIPOS-F44A ① + AIPOS-F296: Compute quota info for matched envelopes / project grants
    quota_info = None
    if matched:
        try:
            max_tasks = int(policy.get("max_tasks") or 0)
            if is_authorization(policy) and authorization_quota_mode(policy) == QUOTA_MODE_OBSERVE:
                quota_info = {
                    "quota_mode": "observe",
                    "released": released,
                    "max_tasks": max_tasks,
                    "card_released": bool(quota["card_released"]),
                }
                if max_tasks > 0 and released >= max_tasks:
                    quota_info["observation_notice"] = True
                    quota_info["warning_message"] = f"持续观测提醒: 已放行 {released} 张业务卡(达到软观测阈值 {max_tasks}, 不阻断推进)。"
            elif max_tasks > 0:
                remaining = max_tasks - released
                quota_info = {
                    "released": released,
                    "max_tasks": max_tasks,
                    "remaining": remaining,
                    "card_released": bool(quota["card_released"]),  # AIPOS-F192: 本卡链已由本信封放行(本次认领不另扣)
                }
                # Low water warning: remaining ≤ 10% of max_tasks
                if remaining <= max_tasks * 0.1:
                    quota_info["low_water_warning"] = True
                    quota_info["warning_message"] = f"信封额度低水位:剩余 {remaining}/{max_tasks} (≤10%)。请顾问续期信封或发放新信封。"
        except (TypeError, ValueError):
            pass
    return (owner_policy_ref, None, None, quota_info) if matched else (None, None, error_code, None)


def _preauthorized_claim_autorelease(
    *,
    args: dict[str, Any],
    repo_root: Path,
    task_id: str | None,
    task_path: str | None,
    canonical_agent_instance: str,
    policy_id: str,
    resolution_label: str,
    reg_available: bool,
    quota_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One-stage PreAuthorized release: run a claim dry-run with owner_confirmation NOT required
    (the envelope already authorized it), then immediately execute it. The executor never calls
    claim_confirm and never holds owner_confirm scope — the gate performs the write as the executor
    of the Owner-signed policy. The claim record self-attributes autonomy_mode=PreAuthorized +
    owner_policy_ref=<policy_id>."""
    
    # AIPOS-F63 追加丙: needs_owner 字段必须执行——true 则 PreAuthorized 不得放行
    from tools.aipos_cli.task_loader import load_task_by_path, find_task_by_id
    try:
        if task_id:
            task, _ = find_task_by_id(task_id, repo_root)
        elif task_path:
            task = load_task_by_path(repo_root / task_path, repo_root)
        else:
            task = None
        
        if task:
            task_metadata = task.get("metadata", {})
            needs_owner = task_metadata.get("needs_owner")
            if needs_owner is True:
                # needs_owner: true 的任务不能被 PreAuthorized 自动放行
                error_response = {
                    "ok": False,
                    "verdict": Verdict.BLOCK,
                    "operation": "lybra_queue_claim_dry_run",
                    "error_code": "NEEDS_OWNER_GATE",
                    "error_message": (
                        f"Task {task_id or task_path} has needs_owner: true. "
                        "PreAuthorized autonomy mode cannot auto-release tasks requiring Owner review."
                    ),
                    "next_step": (
                        "Use autonomy_mode: Supervised for per-task Owner confirmation, "
                        "or have Owner remove needs_owner flag from the task card."
                    ),
                    "blocking_reasons": [
                        "NEEDS_OWNER_GATE: PreAuthorized mode blocked by needs_owner: true flag"
                    ],
                }
                return _tool_result(error_response, is_error=True)
    except (OSError, ValueError) as exc:
        # AIPOS-F115 件③: 任务加载失败 = 无法核 needs_owner → PreAuthorized 不放行(fail-closed)。
        # 原 except Exception: pass 吞错后继续自动放行, needs_owner 闸被静默绕过。
        return _tool_result({
            "ok": False,
            "verdict": Verdict.BLOCK,
            "operation": "lybra_queue_claim_dry_run",
            "error_code": "TASK_LOAD_FAILED",
            "error_message": (
                f"Task {task_id or task_path} could not be loaded ({exc}); needs_owner cannot be verified, "
                "so PreAuthorized auto-release is refused."
            ),
            "next_step": "修复卡文件(或核对 task_id/task_path)后重试; 或改走 Supervised 逐卡 Owner 确认。",
            "blocking_reasons": [f"TASK_LOAD_FAILED: {exc}"],
        }, is_error=True)
    
    confirmer = {
        # The runtime "confirmer" is the Owner-signed policy, not any live token — honest
        # attribution: no agent pressed a button at runtime (red line 1).
        "confirmer_role": "autonomy_policy:PreAuthorized",
        "confirmer_token_ref": policy_id,
        "confirmer_token_fingerprint": "",
    }
    claim_meta = _claim_metadata(
        args,
        canonical_agent_instance=canonical_agent_instance,
        resolution_label=resolution_label,
        reg_available=reg_available,
        autonomy_mode=AUTONOMY_MODE_PREAUTHORIZED,
        owner_policy_ref=policy_id,
        owner_confirmation_required=False,
        owner_confirmation_reasons=[],
    )
    claim_meta["confirmer"] = confirmer
    dry = claim_task(
        task_id=task_id,
        path=task_path,
        actor=canonical_agent_instance,
        dry_run=True,
        with_records=False,
        repo_root=repo_root,
        owner_confirmation_required_override=False,
        owner_confirmation_reasons_override=[],
        mcp_claim_metadata=claim_meta,
    )
    dry_run_token = str(dry.get("dry_run_token") or "").strip()
    if dry.get("verdict") == Verdict.BLOCK or not dry_run_token:
        # Not auto-releasable (e.g. the task is no longer claimable). Surface the preview/blocks.
        decorated = _decorate_queue_claim_dry_run(dry, args=args, canonical_agent_instance=canonical_agent_instance, envelope_error_info=None)
        return _tool_result(decorated, is_error=True)
    executed = execute_dry_run(
        dry_run_token,
        canonical_agent_instance,
        owner_confirmation_token=None,
        repo_root=repo_root,
        confirmer=confirmer,
    )
    if not executed.get("ok", False):
        return _map_controlled_execute_error(executed, dry_run_tool="lybra_queue_claim_dry_run")
    executed["surface"] = "mcp"
    executed["autonomy_mode"] = AUTONOMY_MODE_PREAUTHORIZED
    executed["agent_instance"] = str(args.get("agent_instance") or "").strip()
    executed["canonical_agent_instance"] = canonical_agent_instance
    executed["owner_policy_ref"] = policy_id
    executed["owner_confirmation_required"] = False
    executed["preauthorized_release"] = True
    executed["lease_status"] = "proposed"
    executed["lease_path"] = "claim_only"
    executed["lease_preview"] = {
        "lease_path": "claim_only",
        "lease_status": "proposed",
        "active_lease_written": False,
        "next_required_action": "separate explicit lease activation before execution",
    }
    executed["provenance"] = {
        "event_type": "mcp_queue_claim",
        "actor": canonical_agent_instance,
        "actor_instance_id": canonical_agent_instance,
        "surface": "mcp",
        "transport": "mcp",
        "owner_policy_ref": policy_id,
        "autonomy_mode": AUTONOMY_MODE_PREAUTHORIZED,
        "result": executed.get("verdict"),
        "dry_run_id": dry_run_token,
    }
    # AIPOS-F44A ①: Attach quota_info with low water warning if present
    if quota_info:
        executed["envelope_quota"] = quota_info
    return _tool_result(executed, is_error=False)


def _landing_task_id(repo_root: Path, args: dict[str, Any], task_id_arg: str) -> str:
    """The card a write is about: the declared argument, the previewed card of a confirm, or the card named by path; "" = not known
    (the handler refuses such a request itself)."""
    named = str(args.get(task_id_arg) or "").strip()
    if not named and args.get("dry_run_token"):
        token = get_dry_run(str(args["dry_run_token"]).strip())
        data = token.plan.get("data") if token is not None and isinstance(token.plan, dict) else None
        named = str((data or {}).get(task_id_arg) or "").strip()
    if not named and args.get("task_path"):
        named = str((load_task_snapshot(repo_root, path=str(args["task_path"])) or {}).get("task_id") or "").strip()
    return named


def _one_record(verb: str) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
    """AIPOS-F338: run the write phase of a gate verb through controlled_execute.land_once (the card's lock + request id), so a request
    that is resent or arrives twice leaves one formal record. What gets recorded where = verbs.schema <verb>.stage_contract.landing.
    A Supervised preview writes nothing and passes straight through."""
    def wrap(handler: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        @functools.wraps(handler)
        def guarded(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
            args = dict(arguments or {})
            request_id = str(args.pop("request_id", None) or "").strip() or None
            decl = _verb_declaration(verb)
            writes = decl.get("phase") == "confirm" or str(args.get("autonomy_mode") or "").strip() == AUTONOMY_MODE_PREAUTHORIZED
            if not writes or not _verb_scope_allowed(verb, args=args):
                return handler(args)
            repo_root = _resolve_queue_workspace(args)
            with one_card_scope():
                return once(args, request_id, repo_root, decl)

        def once(args: dict[str, Any], request_id: str | None, repo_root: Path, decl: dict[str, Any]) -> dict[str, Any]:
            landing = decl["stage_contract"]["landing"]
            task_id = _landing_task_id(repo_root, args, str(landing["task_id_arg"]))
            if not task_id or load_task_snapshot(repo_root, task_id=task_id) is None:
                return handler(args)
            token = _capability_token()
            fingerprint = hashlib.sha256(json.dumps([args, token.get("token_ref") or token.get("token_id"), token.get("role")],
                                                    sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
            answered: list[dict[str, Any]] = []

            def run() -> dict[str, Any]:
                answered.append(handler(args))
                return dict(answered[0].get("structuredContent") or {"ok": False})

            payload = land_once(repo_root, verb=verb, task_id=task_id, record_kind=str(landing["record_kind"]), request_id=request_id,
                                fingerprint=fingerprint, run=run)
            return answered[0] if answered else _tool_result(payload, is_error=not bool(payload.get("ok")))
        return guarded
    return wrap


@_one_record("lybra_queue_claim_dry_run")
def lybra_queue_claim_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_queue_claim_dry_run"):
        return _verb_scope_denied("lybra_queue_claim_dry_run", "supervised queue claim tools")
    args = arguments or {}
    forbidden = _forbidden_queue_claim_fields(args)
    if forbidden:
        return _queue_claim_error(
            "UNSUPPORTED_QUEUE_CLAIM_FIELD",
            f"Supervised MCP queue_claim does not accept these fields: {', '.join(forbidden)}.",
            "Remove automatic, batch, credential, bearer-token, raw prompt, and raw response fields; then run dry-run again.",
        )
    requested_mode = str(args.get("autonomy_mode") or "").strip()
    if requested_mode not in {AUTONOMY_MODE_SUPERVISED, AUTONOMY_MODE_PREAUTHORIZED}:
        return _queue_claim_error(
            "INVALID_AUTONOMY_MODE",
            "lybra_queue_claim_dry_run supports autonomy_mode: Supervised or PreAuthorized.",
            "Use Supervised (per-task Owner confirm) or PreAuthorized (auto-release only when the gate matches an Owner-signed envelope). Delegated and Standing remain behind separate Owner gates.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _queue_claim_error("ACTOR_REQUIRED", "actor is required.", "Pass the visible claimant actor.")
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not owner_policy_ref:
        # AIPOS-F90 件①(缺陷②): 拒因如实报请求的 autonomy_mode(原文案写死 Supervised, PreAuthorized 请求被误报成 Supervised 拒因)
        return _owner_policy_ref_required(_queue_claim_error, "queue_claim", requested_mode)
    agent_instance = str(args.get("agent_instance") or "").strip()
    if not agent_instance:
        return _queue_claim_error(
            "INSTANCE_REQUIRED",
            "agent_instance is required and must resolve to one canonical concrete instance.",
            "Pass the canonical agent_instance or a non-ambiguous legacy instance ID.",
        )
    task_id, task_path, selector_error = _normalize_selector(args)
    if selector_error is not None:
        return selector_error

    repo_root = _resolve_queue_workspace(args)
    resolved = _resolve_claim_instance(agent_instance, repo_root)
    resolution = resolved["resolution"]
    canonical_agent_instance = str(resolved.get("canonical_agent_instance") or "").strip()
    if resolution.get("resolution") == "ambiguous":
        return _queue_claim_error(
            "AMBIGUOUS_LEGACY_INSTANCE",
            f"agent_instance resolves ambiguously: {agent_instance}.",
            "Use a canonical opaque agent_instance before requesting claim.",
        )
    if not canonical_agent_instance:
        return _queue_claim_error(
            "INSTANCE_REQUIRED",
            "agent_instance did not resolve to a concrete claimant.",
            "Pass a canonical opaque agent_instance before requesting claim.",
        )
    if actor != canonical_agent_instance:
        return _queue_claim_error(
            "INSTANCE_MISMATCH",
            "For the first Supervised MCP claim slice, actor must equal the resolved canonical agent_instance.",
            "Retry with actor set to the same canonical opaque instance used for agent_instance.",
        )

    resolution_label = str(resolved["resolution"].get("resolution") or "unregistered")
    reg_available = bool(resolved.get("registry_available", True))

    # AIPOS-250 — PreAuthorized envelope: the gate does a STRUCTURAL match against an Owner-signed
    # policy and, ONLY on a strict match, auto-releases the claim in ONE stage (no dry_run token,
    # no confirm step). The executor never gains a confirm capability (★A1): the authorization is
    # the Owner-signed envelope, and the gate is the executor of that already-granted policy. Any
    # miss / expiry / count-bound / forged ref falls back to the Supervised per-task preview.
    binding_status = None
    # AIPOS-F30: Initialize envelope_error_info before conditional blocks to prevent UnboundLocalError
    # when requested_mode is Supervised (skips the PreAuthorized block but still references the variable)
    envelope_error_info = None
    quota_info = None
    if requested_mode == AUTONOMY_MODE_PREAUTHORIZED:
        matched_policy_id, binding_status, envelope_error_code, quota_info = _match_claim_envelope(
            repo_root,
            owner_policy_ref=owner_policy_ref,
            task_id=task_id,
            task_path=task_path,
            canonical_agent_instance=canonical_agent_instance,
            actor=actor,
        )
        if matched_policy_id:
            return _preauthorized_claim_autorelease(
                args=args,
                repo_root=repo_root,
                task_id=task_id,
                task_path=task_path,
                canonical_agent_instance=canonical_agent_instance,
                policy_id=matched_policy_id,
                resolution_label=resolution_label,
                reg_available=reg_available,
                quota_info=quota_info,
            )
        # fall through to a Supervised preview (fail-safe: 回落 Supervised 逐单).
        # AIPOS-F9: if envelope mismatch, attach error_code and next_step from schema declaration
        if envelope_error_code:
            guard_decl = _load_envelope_guard_declaration(envelope_error_code)
            if guard_decl:
                envelope_error_info = {
                    "error_code": envelope_error_code,
                    "error_message": guard_decl.get("error_message"),
                    "severity": guard_decl.get("severity"),
                    "next_step": guard_decl.get("next_step"),
                }

    response = claim_task(
        task_id=task_id,
        path=task_path,
        actor=canonical_agent_instance,
        dry_run=True,
        with_records=False,
        repo_root=repo_root,
        owner_confirmation_required_override=True,
        owner_confirmation_reasons_override=_claim_owner_reasons(),
        mcp_claim_metadata=_claim_metadata(
            args,
            canonical_agent_instance=canonical_agent_instance,
            resolution_label=resolution_label,
            reg_available=reg_available,
            autonomy_mode=AUTONOMY_MODE_SUPERVISED,
            binding_status=binding_status,
        ),
    )
    decorated = _decorate_queue_claim_dry_run(response, args=args, canonical_agent_instance=canonical_agent_instance, envelope_error_info=envelope_error_info)
    if decorated.get("verdict") == Verdict.BLOCK:
        return _tool_result(decorated, is_error=True)
    return _tool_result(decorated, is_error=not bool(decorated.get("ok", False)))


@_one_record("lybra_queue_claim_confirm")
def lybra_queue_claim_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_queue_claim_confirm"):
        return _verb_scope_denied("lybra_queue_claim_confirm", "supervised queue claim tools")
    # AIPOS-197: confirm additionally requires the Owner-only owner_confirm scope, so a
    # dry-run-capable (executor) token cannot self-confirm. Structural, not literal-secrecy.
    if not _verb_scope_allowed("lybra_queue_claim_confirm", "also_requires_scope"):
        return _verb_scope_denied("lybra_queue_claim_confirm", "queue claim confirm (Owner-only)", "also_requires_scope")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _queue_claim_error(
            "DRY_RUN_REQUIRED",
            "lybra_queue_claim_confirm requires dry_run_token from a prior lybra_queue_claim_dry_run response.",
            "Call lybra_queue_claim_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    owner_confirmation_token = str(args.get("owner_confirmation_token") or "").strip()
    if owner_confirmation_token != OWNER_CONFIRMATION_TOKEN:
        return _queue_claim_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "Supervised MCP queue_claim confirm requires owner_confirmation_token: OWNER_CONFIRMED.",
            "Present the dry-run preview to Owner, then retry confirm with owner_confirmation_token set to OWNER_CONFIRMED.",
        )
    actor = str(args.get("actor") or "").strip()
    agent_instance = str(args.get("agent_instance") or "").strip()
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not actor or not agent_instance or not owner_policy_ref:
        return _queue_claim_error(
            "CONFIRM_ARGUMENTS_REQUIRED",
            "actor, agent_instance, and owner_policy_ref are required on confirm.",
            "Pass the same actor, agent_instance, and owner_policy_ref reviewed in the dry-run preview.",
        )

    repo_root = _resolve_queue_workspace(args)
    resolved = _resolve_claim_instance(agent_instance, repo_root)
    resolution = resolved["resolution"]
    canonical_agent_instance = str(resolved.get("canonical_agent_instance") or "").strip()
    if resolution.get("resolution") == "ambiguous" or not canonical_agent_instance:
        return _queue_claim_error(
            "AMBIGUOUS_LEGACY_INSTANCE" if resolution.get("resolution") == "ambiguous" else "INSTANCE_REQUIRED",
            f"agent_instance did not resolve to one concrete instance: {agent_instance}.",
            "Use the canonical opaque agent_instance from the dry-run preview.",
        )
    if actor != canonical_agent_instance:
        return _queue_claim_error(
            "INSTANCE_MISMATCH",
            "For the first Supervised MCP claim slice, confirm actor must equal the resolved canonical agent_instance.",
            "Retry with actor set to the canonical opaque instance from the dry-run preview.",
        )

    token = get_dry_run(dry_run_token)
    if token is None:
        return _queue_claim_error(
            "STALE_DRY_RUN",
            "dry_run_token was not found in this MCP server process, or it expired.",
            "Dry-run tokens are currently process-local. Run lybra_queue_claim_dry_run again on this connection, review the new preview, then confirm.",
        )
    source_data = token.plan.get("data") if isinstance(token.plan, dict) else {}
    mcp_claim = source_data.get("mcp_claim") if isinstance(source_data, dict) else None
    if token.operation != "queue_claim" or not isinstance(mcp_claim, dict):
        return _queue_claim_error(
            "INCOMPATIBLE_DRY_RUN",
            "dry_run_token was recognized but is not compatible with lybra_queue_claim_confirm.",
            "Confirm only with a token produced by lybra_queue_claim_dry_run for this MCP claim surface.",
        )
    token_policy = str(mcp_claim.get("owner_policy_ref") or "").strip()
    token_instance = str(mcp_claim.get("canonical_agent_instance") or "").strip()
    if token_policy != owner_policy_ref:
        return _queue_claim_error(
            "OWNER_POLICY_MISMATCH",
            "owner_policy_ref does not match the dry-run preview.",
            "Run lybra_queue_claim_dry_run again or confirm with the reviewed owner_policy_ref.",
        )
    if token_instance != canonical_agent_instance:
        return _queue_claim_error(
            "INSTANCE_MISMATCH",
            "agent_instance does not match the dry-run preview.",
            "Run lybra_queue_claim_dry_run again or confirm with the reviewed agent_instance.",
        )

    response = execute_dry_run(
        dry_run_token,
        canonical_agent_instance,
        owner_confirmation_token=owner_confirmation_token,
        repo_root=repo_root,
        confirmer=_confirmer_attribution(),
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_queue_claim_dry_run")
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["agent_instance"] = agent_instance
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = owner_policy_ref
    response["lease_status"] = "proposed"
    response["lease_path"] = "claim_only"
    response["lease_preview"] = {
        "lease_path": "claim_only",
        "lease_status": "proposed",
        "active_lease_written": False,
        "next_required_action": "separate explicit lease activation before execution",
    }
    response["provenance"] = {
        "event_type": "mcp_queue_claim",
        "actor": canonical_agent_instance,
        "actor_instance_id": canonical_agent_instance,
        "surface": "mcp",
        "transport": "mcp",
        "owner_policy_ref": owner_policy_ref,
        "autonomy_mode": "Supervised",
        "result": response.get("verdict"),
        "dry_run_id": dry_run_token,
    }
    return _tool_result(response, is_error=False)


def _queue_adopt_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(error_code, message, suggested_next_action, doc_ref="AIPOS-F123 transitions nodes.N1.adoption")


def lybra_queue_adopt_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F123 件①: 收编人肉期在途卡(claim 动词族, 声明 transitions nodes.N1.adoption / verbs.schema 本条目)。

    preview_only=true: 判据 + 信封判定 + 记录预览, 零写入。否则只走一段式: 驱动方 token + autonomy_mode=PreAuthorized +
    owner_policy_ref 命名的信封经 _match_driver_envelope(verb = 声明的 verb_family, 与 claim/return 同一 matcher)覆盖驱动方与本卡
    → 门落记录(preauthorized_release=true, confirmer = 信封)。无 Supervised 逐单路径(ADOPT_ENVELOPE_REQUIRED)。"""
    args = arguments or {}
    if not _verb_scope_allowed("lybra_queue_adopt_dry_run"):
        return _verb_scope_denied("lybra_queue_adopt_dry_run", "queue adopt (claim family)")
    task_id = str(args.get("task_id") or "").strip()
    branch = str(args.get("branch") or "").strip()
    actor = str(args.get("actor") or "").strip()
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    missing = [name for name, value in (("task_id", task_id), ("branch", branch), ("actor", actor), ("owner_policy_ref", owner_policy_ref)) if not value]
    if missing:
        return _queue_adopt_error("ADOPT_ARGUMENTS_REQUIRED", f"lybra_queue_adopt_dry_run requires: {', '.join(missing)}.",
                                  "Pass task_id, branch (existing branch in the card's lane.repo), actor (driver instance) and owner_policy_ref (envelope).")
    preview_only = args.get("preview_only") is True
    requested_mode = str(args.get("autonomy_mode") or "").strip()
    from tools.aipos_cli.queue_mutation import adoption_declaration, adoption_refusal
    from tools.schema_loader import SchemaLoadError

    try:
        decl = adoption_declaration()
    except SchemaLoadError as exc:
        return _queue_adopt_error("ADOPT_DECLARATION_MISSING", str(exc), "Restore transitions.schema nodes.N1.adoption.")
    if not preview_only and requested_mode != AUTONOMY_MODE_PREAUTHORIZED:
        return _queue_adopt_error("ADOPT_ENVELOPE_REQUIRED",
                                  adoption_refusal("ADOPT_ENVELOPE_REQUIRED", f"requested autonomy_mode={requested_mode or '(未给出)'}", decl),
                                  "Retry with autonomy_mode=PreAuthorized and the driver token, or preview with preview_only=true.")
    cap = _capability_token()
    bound = str(cap.get("agent_instance") or "").strip()
    if bound and actor != bound:
        return _queue_adopt_error("INSTANCE_MISMATCH", f"actor {actor} ≠ token-bound driver instance {bound}.",
                                  "Pass actor = the driver instance bound to the submitting token (recorded as adopted_by).")
    try:
        repo_root = _resolve_queue_workspace(args)
    except (ValueError, FileNotFoundError, OSError) as exc:
        return _queue_adopt_error("WORKSPACE_UNRESOLVED", str(exc), "Pass workspace_root of the governance root that holds the card.")
    policy_id, envelope_error = _match_driver_envelope(repo_root, owner_policy_ref=owner_policy_ref, task_id=task_id,
                                                       verb=str(decl["verb_family"]))
    if envelope_error is not None and not preview_only:
        return envelope_error
    confirmer = _driver_one_stage_confirmer(policy_id) if policy_id else None
    result = adopt_task(task_id=task_id, branch=branch, adopted_by=actor, owner_policy_ref=owner_policy_ref,
                        dry_run=preview_only, repo_root=repo_root, autonomy_mode=AUTONOMY_MODE_PREAUTHORIZED, confirmer=confirmer)
    result["surface"] = "mcp"
    result["autonomy_mode"] = AUTONOMY_MODE_PREAUTHORIZED
    result["owner_policy_ref"] = owner_policy_ref
    result["verb_family"] = str(decl["verb_family"])
    if preview_only:
        envelope = {"matched": bool(policy_id), "policy_id": policy_id}
        if envelope_error is not None:
            payload = envelope_error.get("structuredContent") if isinstance(envelope_error.get("structuredContent"), dict) else envelope_error
            envelope["rejection"] = {k: payload.get(k) for k in ("error_code", "message", "details") if k in payload}
            result.setdefault("blocking_reasons", []).append(
                f"{envelope['rejection'].get('error_code') or 'ENVELOPE_REJECTED'}: {envelope['rejection'].get('message') or ''}")
            result["verdict"] = Verdict.BLOCK
            result["ok"] = False
        result["envelope"] = envelope
        result["preauthorized_release"] = False
        result["preview_only"] = True
        return _tool_result(result, is_error=result.get("verdict") == Verdict.BLOCK)
    wrote = bool((result.get("data") or {}).get("wrote")) and result.get("verdict") != Verdict.BLOCK
    result["preauthorized_release"] = wrote
    result["provenance"] = {
        "event_type": "mcp_queue_adopt",
        "actor": actor,
        "surface": "mcp",
        "transport": "mcp",
        "owner_policy_ref": policy_id,
        "autonomy_mode": AUTONOMY_MODE_PREAUTHORIZED,
        "result": result.get("verdict"),
    }
    return _tool_result(result, is_error=not wrote)


@_one_record("lybra_queue_return_dry_run")
def lybra_queue_return_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    # AIPOS-F78B 件③: 驱动方一阶段——autonomy_mode=PreAuthorized 时 Owner 签的信封即授权(不索 queue_return scope / owner_confirm);
    # 无信封匹配 = BLOCK(envelope_guards 出口), 永不静默回落 Supervised
    one_stage = str(args.get("autonomy_mode") or "").strip() == AUTONOMY_MODE_PREAUTHORIZED
    if not _verb_scope_allowed("lybra_queue_return_dry_run", args=args):
        return _verb_scope_denied("lybra_queue_return_dry_run", "supervised queue return tools")
    forbidden = _forbidden_queue_return_fields(args)
    if forbidden:
        return _queue_return_error(
            "UNSUPPORTED_QUEUE_RETURN_FIELD",
            f"Supervised MCP queue_return does not accept these fields: {', '.join(forbidden)}.",
            "Remove automatic, batch, credential, raw, lease, audit-dispatch, and finalize fields; then run dry-run again.",
        )
    if not one_stage and str(args.get("autonomy_mode") or "").strip() != "Supervised":
        return _queue_return_error(
            "INVALID_AUTONOMY_MODE",
            "lybra_queue_return_dry_run supports autonomy_mode: Supervised or PreAuthorized (driver one-stage, AIPOS-F78B).",
            "Use autonomy_mode: Supervised, or PreAuthorized with the driver token + owner_policy_ref naming the envelope.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _queue_return_error("ACTOR_REQUIRED", "actor is required.", "Pass the visible returning actor.")
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not owner_policy_ref:
        return _owner_policy_ref_required(_queue_return_error, "queue_return", str(args.get("autonomy_mode") or "").strip())
    agent_instance = str(args.get("agent_instance") or "").strip()
    if not agent_instance:
        return _queue_return_error(
            "INSTANCE_REQUIRED",
            "agent_instance is required and must resolve to one canonical concrete instance.",
            "Pass the canonical agent_instance or a non-ambiguous legacy instance ID.",
        )
    if str(args.get("executor_status") or "completed").strip() != "completed":
        return _queue_return_error(
            "INVALID_EXECUTOR_STATUS",
            "queue_return requires executor_status: completed.",
            "Return only completed executor work through this first slice.",
        )
    if str(args.get("audit_readiness") or "ready").strip() != "ready":
        return _queue_return_error(
            "INVALID_AUDIT_READINESS",
            "queue_return requires audit_readiness: ready.",
            "Return only audit-ready executor work through this first slice.",
        )
    if not (
        str(args.get("result_summary") or "").strip()
        or args.get("artifact_refs")
        or args.get("scratch_artifact_refs")
        or str(args.get("completion_report_ref") or "").strip()
    ):
        return _queue_return_error(
            "MISSING_RETURN_EVIDENCE",
            "result_summary, artifact_refs, scratch_artifact_refs, or completion_report_ref is required.",
            "Provide normalized non-secret executor evidence before returning work.",
        )
    if bool(args.get("scratch_artifact_refs")) != bool(str(args.get("scratch_dir") or "").strip()):
        return _queue_return_error(
            "INVALID_SCRATCH_INGEST",
            "scratch_dir and scratch_artifact_refs must be provided together.",
            "Pass both scratch_dir (the approved scratch root) and scratch_artifact_refs, or neither.",
        )
    task_id = str(args.get("task_id") or "").strip()
    task_path = str(args.get("task_path") or args.get("path") or "").strip()
    if bool(task_id) == bool(task_path):
        return _queue_return_error(
            "INVALID_TASK_SELECTOR",
            "Exactly one of task_id or task_path is required.",
            "Call lybra_queue_return_dry_run with exactly one task selector.",
        )

    repo_root = _resolve_queue_workspace(args)
    policy_id: str | None = None
    if one_stage:
        policy_id, envelope_error = _match_driver_envelope(repo_root, owner_policy_ref=owner_policy_ref, task_id=task_id, verb="return")
        if envelope_error is not None:
            return envelope_error
    resolved = _resolve_claim_instance(agent_instance, repo_root)
    resolution = resolved["resolution"]
    canonical_agent_instance = str(resolved.get("canonical_agent_instance") or "").strip()
    if resolution.get("resolution") == "ambiguous":
        return _queue_return_error(
            "AMBIGUOUS_LEGACY_INSTANCE",
            f"agent_instance resolves ambiguously: {agent_instance}.",
            "Use a canonical opaque agent_instance before returning work.",
        )
    if not canonical_agent_instance:
        return _queue_return_error(
            "INSTANCE_REQUIRED",
            "agent_instance did not resolve to a concrete returning instance.",
            "Pass a canonical opaque agent_instance before returning work.",
        )
    if actor != canonical_agent_instance:
        return _queue_return_error(
            "INSTANCE_MISMATCH",
            "For the first Supervised MCP return slice, actor must equal the resolved canonical agent_instance.",
            "Retry with actor set to the same canonical opaque instance used for agent_instance.",
        )

    response = return_task(
        task_id=task_id or None,
        path=task_path or None,
        actor=canonical_agent_instance,
        agent_instance=agent_instance,
        owner_policy_ref=owner_policy_ref,
        claim_id=str(args.get("claim_id") or "").strip() or None,
        active_session_id=str(args.get("active_session_id") or "").strip() or None,
        result_summary=str(args.get("result_summary") or "").strip() or None,
        artifact_refs=args.get("artifact_refs"),
        completion_report_ref=str(args.get("completion_report_ref") or "").strip() or None,
        return_reason=str(args.get("return_reason") or "").strip() or None,
        dry_run=True,
        repo_root=repo_root,
        mcp_return_metadata=_return_metadata(
            args,
            canonical_agent_instance=canonical_agent_instance,
            resolution_label=str(resolved["resolution"].get("resolution") or "unregistered"),
            reg_available=bool(resolved.get("registry_available", True)),
        ),
        scratch_dir=str(args.get("scratch_dir") or "").strip() or None,
        scratch_artifact_refs=args.get("scratch_artifact_refs"),
        return_body=args.get("return_body") if isinstance(args.get("return_body"), str) else None,
    )
    decorated = _decorate_queue_return_dry_run(response, args=args, canonical_agent_instance=canonical_agent_instance)
    if decorated.get("verdict") == Verdict.BLOCK:
        return _tool_result(decorated, is_error=True)
    if one_stage and policy_id:
        # 一阶段: 信封已授权 → 门当场执行(复用 F73B claim 自动放行协议: dry_run 同跳 execute, confirmer=信封, 不索 owner_confirm)
        dry_run_token = str(decorated.get("dry_run_token") or "").strip()
        if not dry_run_token:
            return _queue_return_error("DRY_RUN_REQUIRED", "return dry-run produced no dry_run_token; nothing to release.",
                                       "Fix the blocking reasons in the preview, then retry.")
        executed = execute_dry_run(
            dry_run_token,
            canonical_agent_instance,
            owner_confirmation_token=OWNER_CONFIRMATION_TOKEN,
            repo_root=repo_root,
            confirmer=_driver_one_stage_confirmer(policy_id),
        )
        if not executed.get("ok", False):
            return _map_controlled_execute_error(executed, dry_run_tool="lybra_queue_return_dry_run")
        executed["surface"] = "mcp"
        executed["autonomy_mode"] = AUTONOMY_MODE_PREAUTHORIZED
        executed["owner_policy_ref"] = policy_id
        executed["preauthorized_release"] = True
        executed["owner_confirmation_required"] = False
        executed["agent_instance"] = agent_instance
        executed["canonical_agent_instance"] = canonical_agent_instance
        executed.pop("dry_run_token", None)
        return _tool_result(executed, is_error=False)
    return _tool_result(decorated, is_error=not bool(decorated.get("ok", False)))


@_one_record("lybra_queue_return_confirm")
def lybra_queue_return_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_queue_return_confirm"):
        return _verb_scope_denied("lybra_queue_return_confirm", "supervised queue return tools")
    # DL 03-02 / AIPOS-328: return is "I'm done, here's my output" — NOT an Owner gate.
    # The executor confirms its own return with its own queue_return scope (checked above).
    # The real gates are downstream: audit_verdict -> owner_verify -> close. Do NOT re-add an
    # owner_confirm scope check here: it forced advisors to press OWNER_CONFIRMED via a private
    # dual-token script (~/bin/lybra-dev-return), bypassing the gate — the exact drift the M4
    # judge targets. The owner_confirmation_token=OWNER_CONFIRMED literal below is retained as a
    # deliberate confirm-intent ceremony (public constant, not a secret); it gates nothing Owner-side.
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _queue_return_error(
            "DRY_RUN_REQUIRED",
            "lybra_queue_return_confirm requires dry_run_token from a prior lybra_queue_return_dry_run response.",
            "Call lybra_queue_return_dry_run first, review the confirmation_preview, then confirm.",
        )
    owner_confirmation_token = str(args.get("owner_confirmation_token") or "").strip()
    if owner_confirmation_token != OWNER_CONFIRMATION_TOKEN:
        return _queue_return_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "Supervised MCP queue_return confirm requires owner_confirmation_token: OWNER_CONFIRMED.",
            "Present the confirmation_preview to Owner, then retry confirm with owner_confirmation_token set to OWNER_CONFIRMED.",
        )
    actor = str(args.get("actor") or "").strip()
    agent_instance = str(args.get("agent_instance") or "").strip()
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not actor or not agent_instance or not owner_policy_ref:
        return _queue_return_error(
            "CONFIRM_ARGUMENTS_REQUIRED",
            "actor, agent_instance, and owner_policy_ref are required on confirm.",
            "Pass the same actor, agent_instance, and owner_policy_ref reviewed in the confirmation_preview.",
        )

    repo_root = _resolve_queue_workspace(args)
    resolved = _resolve_claim_instance(agent_instance, repo_root)
    resolution = resolved["resolution"]
    canonical_agent_instance = str(resolved.get("canonical_agent_instance") or "").strip()
    if resolution.get("resolution") == "ambiguous" or not canonical_agent_instance:
        return _queue_return_error(
            "AMBIGUOUS_LEGACY_INSTANCE" if resolution.get("resolution") == "ambiguous" else "INSTANCE_REQUIRED",
            f"agent_instance did not resolve to one concrete instance: {agent_instance}.",
            "Use the canonical opaque agent_instance from the confirmation_preview.",
        )
    if actor != canonical_agent_instance:
        return _queue_return_error(
            "INSTANCE_MISMATCH",
            "For the first Supervised MCP return slice, confirm actor must equal the resolved canonical agent_instance.",
            "Retry with actor set to the canonical opaque instance from the confirmation_preview.",
        )

    token = get_dry_run(dry_run_token)
    if token is None:
        return _queue_return_error(
            "STALE_DRY_RUN",
            "dry_run_token was not found in this MCP server process, or it expired.",
            "Dry-run tokens are currently process-local. Run lybra_queue_return_dry_run again on this connection, review the new confirmation_preview, then confirm.",
        )
    source_data = token.plan.get("data") if isinstance(token.plan, dict) else {}
    mcp_return = source_data.get("mcp_return") if isinstance(source_data, dict) else None
    if token.operation != "queue_return" or not isinstance(mcp_return, dict):
        return _queue_return_error(
            "INCOMPATIBLE_DRY_RUN",
            "dry_run_token was recognized but is not compatible with lybra_queue_return_confirm.",
            "Confirm only with a token produced by lybra_queue_return_dry_run for this MCP return surface.",
        )
    token_policy = str(mcp_return.get("owner_policy_ref") or "").strip()
    token_instance = str(mcp_return.get("canonical_agent_instance") or "").strip()
    if token_policy != owner_policy_ref:
        return _queue_return_error(
            "OWNER_POLICY_MISMATCH",
            "owner_policy_ref does not match the confirmation_preview.",
            "Run lybra_queue_return_dry_run again or confirm with the reviewed owner_policy_ref.",
        )
    if token_instance != canonical_agent_instance:
        return _queue_return_error(
            "INSTANCE_MISMATCH",
            "agent_instance does not match the confirmation_preview.",
            "Run lybra_queue_return_dry_run again or confirm with the reviewed agent_instance.",
        )

    response = execute_dry_run(
        dry_run_token,
        canonical_agent_instance,
        owner_confirmation_token=owner_confirmation_token,
        repo_root=repo_root,
        confirmer=_confirmer_attribution(),
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_queue_return_dry_run")
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["agent_instance"] = agent_instance
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = owner_policy_ref
    response["executor_status"] = "completed"
    response["audit_readiness"] = "ready"
    response["audit_status"] = "pending"
    response["lease_status"] = "proposed"
    response["lease_path"] = "claim_only"
    response["lease_preview"] = {
        "lease_path": "claim_only",
        "lease_status": "proposed",
        "active_lease_written": False,
    }
    response["provenance"] = {
        "event_type": "mcp_queue_return",
        "actor": canonical_agent_instance,
        "actor_instance_id": canonical_agent_instance,
        "surface": "mcp",
        "transport": "mcp",
        "owner_policy_ref": owner_policy_ref,
        "autonomy_mode": "Supervised",
        "result": response.get("verdict"),
        "dry_run_id": dry_run_token,
        "executor_status": "completed",
        "audit_readiness": "ready",
        "audit_status_after_return": "pending",
        "lease_status": "proposed",
    }
    return _tool_result(response, is_error=False)


def _validate_supervised_audit_args(args: dict[str, Any], *, operation: str) -> tuple[str, dict[str, Any] | None]:
    mode = str(args.get("autonomy_mode") or "").strip()
    # AIPOS-F78B 件③: audit_verdict 另收 PreAuthorized(驱动方一阶段, 信封判据在 lybra_audit_verdict_dry_run); dispatch 仍只 Supervised
    if mode != "Supervised" and not (operation == RecordType.AUDIT_VERDICT and mode == AUTONOMY_MODE_PREAUTHORIZED):
        return "", _audit_error(
            "INVALID_AUTONOMY_MODE",
            f"lybra_{operation}_dry_run supports only autonomy_mode: Supervised"
            + (" or PreAuthorized (driver one-stage, AIPOS-F78B)." if operation == RecordType.AUDIT_VERDICT else "."),
            "Use autonomy_mode: Supervised. Delegated and Standing remain behind separate Owner gates.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return "", _audit_error("ACTOR_REQUIRED", "actor is required.", "Pass the visible audit actor.")
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not owner_policy_ref:
        return "", _owner_policy_ref_required(_audit_error, str(operation), mode)
    agent_instance = str(args.get("agent_instance") or "").strip()
    if not agent_instance:
        return "", _audit_error(
            "INSTANCE_REQUIRED",
            "agent_instance is required and must resolve to one canonical concrete instance.",
            "Pass the canonical agent_instance or a non-ambiguous legacy instance ID.",
        )
    repo_root = _resolve_queue_workspace(args)
    resolved = _resolve_claim_instance(agent_instance, repo_root)
    resolution = resolved["resolution"]
    canonical_agent_instance = str(resolved.get("canonical_agent_instance") or "").strip()
    if resolution.get("resolution") == "ambiguous":
        return "", _audit_error(
            "AMBIGUOUS_LEGACY_INSTANCE",
            f"agent_instance resolves ambiguously: {agent_instance}.",
            "Use a canonical opaque agent_instance before requesting this audit action.",
        )
    if not canonical_agent_instance:
        return "", _audit_error(
            "INSTANCE_REQUIRED",
            "agent_instance did not resolve to a concrete instance.",
            "Pass a canonical opaque agent_instance before requesting this audit action.",
        )
    if actor != canonical_agent_instance:
        return "", _audit_error(
            "INSTANCE_MISMATCH",
            f"For the first Supervised MCP {operation} slice, actor must equal the resolved canonical agent_instance.",
            "Retry with actor set to the same canonical opaque instance used for agent_instance.",
        )
    return canonical_agent_instance, None


def lybra_audit_dispatch_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_audit_dispatch_dry_run"):
        return _verb_scope_denied("lybra_audit_dispatch_dry_run", "supervised audit dispatch tools")
    args = arguments or {}
    forbidden = _forbidden_audit_fields(args)
    if forbidden:
        return _audit_error(
            "UNSUPPORTED_AUDIT_DISPATCH_FIELD",
            f"Supervised MCP audit_dispatch does not accept these fields: {', '.join(forbidden)}.",
            "Remove automatic, credential, lease, finalize, accepted-work, runtime, and scheduler fields; then run dry-run again.",
        )
    canonical_agent_instance, error = _validate_supervised_audit_args(args, operation=RecordType.AUDIT_DISPATCH)
    if error is not None:
        return error
    response = audit_dispatch_task(
        source_task_id=str(args.get("source_task_id") or args.get("task_id") or "").strip() or None,
        source_path=str(args.get("source_task_path") or args.get("task_path") or "").strip() or None,
        actor=canonical_agent_instance,
        agent_instance=str(args.get("agent_instance") or "").strip(),
        owner_policy_ref=str(args.get("owner_policy_ref") or "").strip(),
        audit_task_id=str(args.get("audit_task_id") or "").strip(),
        audit_task_title=str(args.get("audit_task_title") or "").strip() or None,
        audit_by=str(args.get("audit_by") or "").strip() or None,
        audit_agent_instance=str(args.get("audit_agent_instance") or "").strip(),
        dispatch_reason=str(args.get("dispatch_reason") or "").strip() or None,
        dry_run=True,
        repo_root=_resolve_queue_workspace(args),
    )
    decorated = _decorate_audit_dry_run(response, args=args, canonical_agent_instance=canonical_agent_instance, operation=RecordType.AUDIT_DISPATCH)
    return _tool_result(decorated, is_error=decorated.get("verdict") == Verdict.BLOCK or not bool(decorated.get("ok", False)))


def lybra_audit_dispatch_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_audit_dispatch_confirm"):
        return _verb_scope_denied("lybra_audit_dispatch_confirm", "supervised audit dispatch tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _audit_error(
            "DRY_RUN_REQUIRED",
            "lybra_audit_dispatch_confirm requires dry_run_token from a prior lybra_audit_dispatch_dry_run response.",
            "Call lybra_audit_dispatch_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    if str(args.get("owner_confirmation_token") or "").strip() != OWNER_CONFIRMATION_TOKEN:
        return _audit_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "Supervised MCP audit_dispatch confirm requires owner_confirmation_token: OWNER_CONFIRMED.",
            "Present the dry-run preview to Owner, then retry confirm with owner_confirmation_token set to OWNER_CONFIRMED.",
        )
    actor = str(args.get("actor") or "").strip()
    agent_instance = str(args.get("agent_instance") or "").strip()
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not actor or not agent_instance or not owner_policy_ref:
        return _audit_error(
            "CONFIRM_ARGUMENTS_REQUIRED",
            "actor, agent_instance, and owner_policy_ref are required on confirm.",
            "Pass the same actor, agent_instance, and owner_policy_ref reviewed in the dry-run preview.",
        )
    canonical_agent_instance, error = _validate_supervised_audit_args(
        {"actor": actor, "agent_instance": agent_instance, "owner_policy_ref": owner_policy_ref, "autonomy_mode": "Supervised"},
        operation=RecordType.AUDIT_DISPATCH,
    )
    if error is not None:
        return error
    token = get_dry_run(dry_run_token)
    if token is None:
        return _audit_error(
            "STALE_DRY_RUN",
            "dry_run_token was not found in this MCP server process, or it expired.",
            "Dry-run tokens are currently process-local. Run lybra_audit_dispatch_dry_run again, review the new preview, then confirm.",
        )
    if token.operation != RecordType.AUDIT_DISPATCH:
        return _audit_error(
            "INCOMPATIBLE_DRY_RUN",
            "dry_run_token was recognized but is not compatible with lybra_audit_dispatch_confirm.",
            "Confirm only with a token produced by lybra_audit_dispatch_dry_run for this MCP dispatch surface.",
        )
    source_data = token.plan.get("data") if isinstance(token.plan, dict) else {}
    if str(source_data.get("owner_policy_ref") or "") != owner_policy_ref:
        return _audit_error("OWNER_POLICY_MISMATCH", "owner_policy_ref does not match the dry-run preview.", "Run dry-run again or confirm with the reviewed owner_policy_ref.")
    if str(source_data.get("canonical_agent_instance") or "") != canonical_agent_instance:
        return _audit_error("INSTANCE_MISMATCH", "agent_instance does not match the dry-run preview.", "Run dry-run again or confirm with the reviewed agent_instance.")
    response = execute_dry_run(dry_run_token, actor, owner_confirmation_token=OWNER_CONFIRMATION_TOKEN, repo_root=_resolve_queue_workspace(args))
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_audit_dispatch_dry_run")
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = owner_policy_ref
    return _tool_result(response, is_error=False)


@_one_record("lybra_audit_verdict_dry_run")
def lybra_audit_verdict_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    # AIPOS-F78B 件③: 驱动方一阶段(PreAuthorized + 信封覆盖驱动方与被审卡) 不索 audit_verdict scope / owner_confirm
    one_stage = str(args.get("autonomy_mode") or "").strip() == AUTONOMY_MODE_PREAUTHORIZED
    if not _verb_scope_allowed("lybra_audit_verdict_dry_run", args=args):
        return _verb_scope_denied("lybra_audit_verdict_dry_run", "supervised audit verdict tools")
    policy_id: str | None = None
    if one_stage:
        policy_id, envelope_error = _match_driver_envelope(
            _resolve_queue_workspace(args), owner_policy_ref=str(args.get("owner_policy_ref") or ""),
            task_id=str(args.get("reviewed_task_id") or "").strip(), verb="verdict",
        )
        if envelope_error is not None:
            return envelope_error
    forbidden = _forbidden_audit_fields(args)
    if forbidden:
        return _audit_error(
            "UNSUPPORTED_AUDIT_VERDICT_FIELD",
            f"Supervised MCP audit_verdict does not accept these fields: {', '.join(forbidden)}.",
            "Remove automatic, credential, lease, finalize, accepted-work, runtime, and scheduler fields; then run dry-run again.",
        )
    canonical_agent_instance, error = _validate_supervised_audit_args(args, operation=RecordType.AUDIT_VERDICT)
    if error is not None:
        return error
    response = audit_verdict_task(
        audit_task_id=str(args.get("audit_task_id") or "").strip() or None,
        audit_task_path=str(args.get("audit_task_path") or args.get("task_path") or "").strip() or None,
        reviewed_task_id=str(args.get("reviewed_task_id") or "").strip(),
        actor=canonical_agent_instance,
        agent_instance=str(args.get("agent_instance") or "").strip(),
        owner_policy_ref=str(args.get("owner_policy_ref") or "").strip(),
        audit_claim_id=str(args.get("audit_claim_id") or "").strip() or None,
        audit_session_id=str(args.get("audit_session_id") or "").strip() or None,
        audit_dispatch_record_ref=str(args.get("audit_dispatch_record_ref") or "").strip() or None,
        reviewed_return_record_ref=str(args.get("reviewed_return_record_ref") or "").strip() or None,
        verdict=str(args.get("verdict") or "").strip(),
        findings_summary=str(args.get("findings_summary") or "").strip() or None,
        evidence_refs=args.get("evidence_refs") if isinstance(args.get("evidence_refs"), list) else [],
        recommended_next_action=str(args.get("recommended_next_action") or "").strip() or None,
        owner_waiver_ref=str(args.get("owner_waiver_ref") or "").strip() or None,
        agent_runtime=_agent_runtime_value(args),
        artifact_subject=args.get("artifact_subject") if isinstance(args.get("artifact_subject"), dict) else None,
        submitted_by=_confirmer_attribution().get("submitted_by"),  # AIPOS-F73E 件②: 进 dry-run 快照, confirm 原样承接
        dry_run=True,
        repo_root=_resolve_queue_workspace(args),
    )
    decorated = _decorate_audit_dry_run(response, args=args, canonical_agent_instance=canonical_agent_instance, operation=RecordType.AUDIT_VERDICT)
    if decorated.get("verdict") == Verdict.BLOCK or not bool(decorated.get("ok", False)):
        return _tool_result(decorated, is_error=True)
    if one_stage and policy_id:
        dry_run_token = str(decorated.get("dry_run_token") or decorated.get("dry_run_id") or "").strip()
        if not dry_run_token:
            return _audit_error("DRY_RUN_REQUIRED", "audit_verdict dry-run produced no dry_run_token; nothing to release.",
                                "Fix the blocking reasons in the preview, then retry.")
        executed = execute_dry_run(
            dry_run_token,
            canonical_agent_instance,
            owner_confirmation_token=OWNER_CONFIRMATION_TOKEN,
            repo_root=_resolve_queue_workspace(args),
            confirmer=_driver_one_stage_confirmer(policy_id),
        )
        if not executed.get("ok", False):
            return _map_controlled_execute_error(executed, dry_run_tool="lybra_audit_verdict_dry_run")
        executed["surface"] = "mcp"
        executed["autonomy_mode"] = AUTONOMY_MODE_PREAUTHORIZED
        executed["owner_policy_ref"] = policy_id
        executed["preauthorized_release"] = True
        executed["owner_confirmation_required"] = False
        executed.pop("dry_run_token", None)
        return _tool_result(executed, is_error=False)
    return _tool_result(decorated, is_error=False)


@_one_record("lybra_audit_verdict_confirm")
def lybra_audit_verdict_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _verb_scope_allowed("lybra_audit_verdict_confirm"):
        return _verb_scope_denied("lybra_audit_verdict_confirm", "supervised audit verdict tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _audit_error(
            "DRY_RUN_REQUIRED",
            "lybra_audit_verdict_confirm requires dry_run_token from a prior lybra_audit_verdict_dry_run response.",
            "Call lybra_audit_verdict_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    if str(args.get("owner_confirmation_token") or "").strip() != OWNER_CONFIRMATION_TOKEN:
        return _audit_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "Supervised MCP audit_verdict confirm requires owner_confirmation_token: OWNER_CONFIRMED.",
            "Present the dry-run preview to Owner, then retry confirm with owner_confirmation_token set to OWNER_CONFIRMED.",
        )
    actor = str(args.get("actor") or "").strip()
    agent_instance = str(args.get("agent_instance") or "").strip()
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    if not actor or not agent_instance or not owner_policy_ref:
        return _audit_error(
            "CONFIRM_ARGUMENTS_REQUIRED",
            "actor, agent_instance, and owner_policy_ref are required on confirm.",
            "Pass the same actor, agent_instance, and owner_policy_ref reviewed in the dry-run preview.",
        )
    canonical_agent_instance, error = _validate_supervised_audit_args(
        {"actor": actor, "agent_instance": agent_instance, "owner_policy_ref": owner_policy_ref, "autonomy_mode": "Supervised"},
        operation=RecordType.AUDIT_VERDICT,
    )
    if error is not None:
        return error
    token = get_dry_run(dry_run_token)
    if token is None:
        return _audit_error(
            "STALE_DRY_RUN",
            "dry_run_token was not found in this MCP server process, or it expired.",
            "Dry-run tokens are currently process-local. Run lybra_audit_verdict_dry_run again, review the new preview, then confirm.",
        )
    if token.operation != RecordType.AUDIT_VERDICT:
        return _audit_error(
            "INCOMPATIBLE_DRY_RUN",
            "dry_run_token was recognized but is not compatible with lybra_audit_verdict_confirm.",
            "Confirm only with a token produced by lybra_audit_verdict_dry_run for this MCP verdict surface.",
        )
    source_data = token.plan.get("data") if isinstance(token.plan, dict) else {}
    if str(source_data.get("owner_policy_ref") or "") != owner_policy_ref:
        return _audit_error("OWNER_POLICY_MISMATCH", "owner_policy_ref does not match the dry-run preview.", "Run dry-run again or confirm with the reviewed owner_policy_ref.")
    if str(source_data.get("canonical_agent_instance") or "") != canonical_agent_instance:
        return _audit_error("INSTANCE_MISMATCH", "agent_instance does not match the dry-run preview.", "Run dry-run again or confirm with the reviewed agent_instance.")
    response = execute_dry_run(dry_run_token, actor, owner_confirmation_token=OWNER_CONFIRMATION_TOKEN, repo_root=_resolve_queue_workspace(args))
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_audit_verdict_dry_run")
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    response["canonical_agent_instance"] = canonical_agent_instance
    response["owner_policy_ref"] = owner_policy_ref
    return _tool_result(response, is_error=False)


# ---------------------------------------------------------------------------
# AIPOS-F75 件②: queue_rework (add rework round to claimed card)
# ---------------------------------------------------------------------------


def _queue_rework_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(
        error_code,
        message,
        suggested_next_action,
        doc_ref="AIPOS-F75 queue_rework (add rework round to claimed card)",
    )


def lybra_queue_rework_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F75 件②: Add rework round to claimed card — dry-run preview.
    
    对 claimed 卡追加返工轮次，受限 amend: 只允许修改 rework_rounds 字段。
    轮次上限 2 轮，超限拒绝。每次追加留 amendment 记录。
    
    Requires: queue_rework scope (advisor only).
    """
    if not _verb_scope_allowed("lybra_queue_rework_dry_run"):
        return _verb_scope_denied("lybra_queue_rework_dry_run", "queue_rework tools (advisor only)")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    verdict_ref = str(args.get("verdict_ref") or "").strip()
    focus_items = args.get("focus_items", [])
    acceptance_criteria = str(args.get("acceptance_criteria") or "").strip()
    actor = str(args.get("actor") or "").strip()
    agent_instance = str(args.get("agent_instance") or "").strip()
    owner_policy_ref = str(args.get("owner_policy_ref") or "").strip()
    
    if not task_id:
        return _queue_rework_error("TASK_ID_REQUIRED", "task_id is required", "Provide the task_id of the claimed card")
    if not verdict_ref:
        return _queue_rework_error("VERDICT_REF_REQUIRED", "verdict_ref is required", "Provide the verdict_ref (FAIL verdict record ID)")
    if not focus_items or not isinstance(focus_items, list):
        return _queue_rework_error("FOCUS_ITEMS_REQUIRED", "focus_items is required (list of strings)", "Provide at least one focus item")
    if not actor:
        return _queue_rework_error("ACTOR_REQUIRED", "actor is required", "Provide the actor (advisor)")
    if not agent_instance:
        return _queue_rework_error("AGENT_INSTANCE_REQUIRED", "agent_instance is required", "Provide the agent_instance (advisor)")
    
    from tools.aipos_cli.board_adapter import queue_rework_task
    response = queue_rework_task(
        task_id=task_id,
        verdict_ref=verdict_ref,
        focus_items=focus_items,
        acceptance_criteria=acceptance_criteria,
        actor=actor,
        agent_instance=agent_instance,
        owner_policy_ref=owner_policy_ref,
        dry_run=True,
        repo_root=_resolve_queue_workspace(args),
    )
    
    if response.get("verdict") == Verdict.BLOCK:
        return _tool_result(response, is_error=True)
    
    return _tool_result(response, is_error=False)


def lybra_queue_rework_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F75 件②: Confirm adding rework round to claimed card.
    
    Requires dry_run_token from lybra_queue_rework_dry_run.
    """
    if not _verb_scope_allowed("lybra_queue_rework_confirm"):
        return _verb_scope_denied("lybra_queue_rework_confirm", "queue_rework tools (advisor only)")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _queue_rework_error(
            "DRY_RUN_REQUIRED",
            "lybra_queue_rework_confirm requires dry_run_token from a prior lybra_queue_rework_dry_run response.",
            "Call lybra_queue_rework_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    if str(args.get("owner_confirmation_token") or "").strip() != OWNER_CONFIRMATION_TOKEN:
        return _queue_rework_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "queue_rework confirm requires owner_confirmation_token: OWNER_CONFIRMED.",
            "Present the dry-run preview to Owner (or advisor self-confirm), then retry with owner_confirmation_token set to OWNER_CONFIRMED.",
        )
    
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _queue_rework_error("ACTOR_REQUIRED", "actor is required on confirm", "Pass the same actor reviewed in the dry-run preview")
    
    token = get_dry_run(dry_run_token)
    if token is None:
        return _queue_rework_error(
            "STALE_DRY_RUN",
            "dry_run_token was not found in this MCP server process, or it expired.",
            "Run lybra_queue_rework_dry_run again, review the new preview, then confirm.",
        )
    if token.operation != "queue_rework":
        return _queue_rework_error(
            "INCOMPATIBLE_DRY_RUN",
            "dry_run_token was recognized but is not compatible with lybra_queue_rework_confirm.",
            "Confirm only with a token produced by lybra_queue_rework_dry_run.",
        )
    
    response = execute_dry_run(dry_run_token, actor, owner_confirmation_token=OWNER_CONFIRMATION_TOKEN, repo_root=_resolve_queue_workspace(args))
    if not response.get("ok", False):
        return _tool_result(response, is_error=True)
    
    response["surface"] = "mcp"
    response["autonomy_mode"] = "Supervised"
    return _tool_result(response, is_error=False)


# ---------------------------------------------------------------------------
# AIPOS-336: bench audit submit/confirm (non-code branch audit)
# ---------------------------------------------------------------------------


def _bench_audit_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(
        error_code,
        message,
        suggested_next_action,
        doc_ref="AIPOS-336 bench audit submit/confirm (non-code branch)",
    )


def lybra_bench_audit_submit_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-336 S1: Submit bench audit conclusion (审结提交) — dry-run preview.
    
    Non-code tasks (deploy/config/content/research) walk the bench audit path
    (304 D2 branch-1): executor produces evidence → verification station ring2
    checklist + ring3 Owner eye-verify → Owner confirm → close. This verb is the
    "审结提交" step: the executor/advisor submits the evidence + conclusion; the gate
    runs the ring2 auto-checks (data-driven, same source as card template); the
    record lands in the workspace (`5_tasks/records/bench_audit/<task_id>/`).
    
    Requires: bench_audit_submit scope (executor/advisor). Executor CAN dry_run
    (submit evidence), but CANNOT self-confirm (acceptance #2). Confirmation is
    a separate gate verb (lybra_bench_audit_confirm) that requires
    bench_audit_confirm scope (advisor/owner).
    
    Returns: controlled_execute envelope with verdict, planned_writes, dry_run_token,
    checklist (ring2 auto-check results + ring3 human items), ring2_summary.
    """
    if not _verb_scope_allowed("lybra_bench_audit_submit_dry_run"):
        return _verb_scope_denied("lybra_bench_audit_submit_dry_run", "bench audit submit tools")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    actor = str(args.get("actor") or "").strip()
    if not task_id:
        return _bench_audit_error(
            "TASK_ID_REQUIRED",
            "lybra_bench_audit_submit_dry_run requires task_id.",
            "Pass the task_id of the task being audited.",
        )
    if not actor:
        return _bench_audit_error(
            "ACTOR_REQUIRED",
            "lybra_bench_audit_submit_dry_run requires actor.",
            "Pass the actor identifier (executor or advisor).",
        )
    response = bench_audit_submit(
        payload={
            "task_id": task_id,
            "evidence_type": str(args.get("evidence_type") or "").strip() or None,
            "task_mode": str(args.get("task_mode") or "").strip() or None,
            "conclusion": str(args.get("conclusion") or "").strip(),
            "evidence_refs": args.get("evidence_refs") if isinstance(args.get("evidence_refs"), list) else [],
            "notes": str(args.get("notes") or "").strip() or None,
        },
        actor=actor,
        dry_run=True,
        repo_root=_repo_root(),
    )
    return _tool_result(response, is_error=response.get("verdict") == Verdict.BLOCK or not bool(response.get("ok", False)))


def lybra_bench_audit_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-336 S1: Confirm bench audit submission — execute the dry-run token.
    
    Requires: bench_audit_confirm scope (advisor/owner). Executor does NOT hold
    this scope (acceptance #2: 执行体无法自行 confirm). This is the Owner/advisor
    gate that审结 the bench submission after reviewing the ring2 checklist and
    performing ring3 eye-verify.
    
    The dry_run_token is produced by lybra_bench_audit_submit_dry_run. This verb
    re-validates the preview, then writes the bench audit record to the workspace.
    
    Returns: executed response with ok, performed_writes, checklist, ring2_summary.
    """
    if not _verb_scope_allowed("lybra_bench_audit_confirm"):
        return _verb_scope_denied("lybra_bench_audit_confirm", "bench audit confirm tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _bench_audit_error(
            "DRY_RUN_REQUIRED",
            "lybra_bench_audit_confirm requires dry_run_token from a prior lybra_bench_audit_submit_dry_run response.",
            "Call lybra_bench_audit_submit_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _bench_audit_error(
            "ACTOR_REQUIRED",
            "lybra_bench_audit_confirm requires actor.",
            "Pass the confirming actor identifier (advisor or owner).",
        )
    # AIPOS-336 顾问注记 #5: bench_audit_confirm 语义=审结提交(非 Owner 门).
    # Owner 确认发生在验证台按键(owner_verification_record),不在动词层重复设门.
    # bench_audit_confirm 是 advisor/owner scope-gated,但不要求 owner_confirmation_token.
    # 甲案家族: submit 干运行 + confirm 审结提交,Owner 眼验在台上.
    confirmer = _confirmer_attribution()
    response = execute_dry_run(
        dry_run_token,
        actor,
        owner_confirmation_token=None,  # bench confirm does NOT require owner_confirmation_token
        repo_root=_repo_root(),
        confirmer=confirmer,
    )
    if not response.get("ok", False):
        return _map_controlled_execute_error(response, dry_run_tool="lybra_bench_audit_submit_dry_run")
    response["surface"] = "mcp"
    response["confirmer"] = confirmer
    return _tool_result(response, is_error=False)


def _queue_close_error(error_code: str, message: str, suggested_next_action: str) -> dict[str, Any]:
    return _teaching_error(
        error_code,
        message,
        suggested_next_action,
        doc_ref="AIPOS-283 gate close verb + closure evidence protocol",
    )


@_one_record("lybra_queue_close_dry_run")
def lybra_queue_close_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-283: dry-run preview for closing a claimed task (claimed/ -> completed/).

    Requires: queue_close scope (executor/advisor), task_id, closure_evidence.
    Validates: task in claimed/, has return record, evidence present.
    Does NOT require owner_confirm (this is the executor's finalize settlement step).
    """
    args = arguments or {}
    # AIPOS-F78B 件③: 驱动方一阶段(PreAuthorized + 信封) 不索 queue_close scope; 匹配即当场 close(confirm 本就是重放参数)
    one_stage = str(args.get("autonomy_mode") or "").strip() == AUTONOMY_MODE_PREAUTHORIZED
    if not _verb_scope_allowed("lybra_queue_close_dry_run", args=args):
        return _verb_scope_denied("lybra_queue_close_dry_run", "queue close tools")
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _queue_close_error(
            "TASK_ID_REQUIRED",
            "lybra_queue_close_dry_run requires task_id.",
            "Pass the task_id of the claimed task to close.",
        )
    closure_evidence = args.get("closure_evidence")
    if not closure_evidence or not isinstance(closure_evidence, dict):
        return _queue_close_error(
            "MISSING_CLOSURE_EVIDENCE",
            "closure_evidence is required (object with at least one of: finalize_commit_hash, finalize_return_ref, owner_verification_ref).",
            "Provide closure evidence before closing. See AIPOS-283.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _queue_close_error(
            "ACTOR_REQUIRED",
            "actor is required.",
            "Pass the actor performing the close.",
        )
    repo_root = _resolve_queue_workspace(args)
    policy_id: str | None = None
    if one_stage:
        policy_id, envelope_error = _match_driver_envelope(repo_root, owner_policy_ref=str(args.get("owner_policy_ref") or ""),
                                                           task_id=task_id, verb="close")
        if envelope_error is not None:
            return envelope_error
    response = close_task(
        task_id=task_id,
        actor=actor,
        closure_evidence=closure_evidence,
        submitted_by=_confirmer_attribution().get("submitted_by"),  # AIPOS-F73E 件②
        dry_run=not (one_stage and policy_id),
        repo_root=repo_root,
    )
    if response.get("verdict") == Verdict.BLOCK:
        return _tool_result(response, is_error=True)
    # Add MCP decoration
    response["surface"] = "mcp"
    response["operation"] = "queue_close"
    response["dry_run"] = not (one_stage and policy_id)
    if one_stage and policy_id:
        response["autonomy_mode"] = AUTONOMY_MODE_PREAUTHORIZED
        response["owner_policy_ref"] = policy_id
        response["preauthorized_release"] = True
        response["owner_confirmation_required"] = False
        response["confirmer"] = _driver_one_stage_confirmer(policy_id)
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


@_one_record("lybra_queue_close_confirm")
def lybra_queue_close_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-283: confirm close — execute the close (move card + write closure record).

    Does NOT require owner_confirm (executor/advisor callable per S2).
    Re-validates all inputs before executing.
    """
    if not _verb_scope_allowed("lybra_queue_close_confirm"):
        return _verb_scope_denied("lybra_queue_close_confirm", "queue close tools")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _queue_close_error(
            "TASK_ID_REQUIRED",
            "lybra_queue_close_confirm requires task_id.",
            "Pass the task_id of the claimed task to close.",
        )
    closure_evidence = args.get("closure_evidence")
    if not closure_evidence or not isinstance(closure_evidence, dict):
        return _queue_close_error(
            "MISSING_CLOSURE_EVIDENCE",
            "closure_evidence is required.",
            "Provide closure evidence before closing.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _queue_close_error(
            "ACTOR_REQUIRED",
            "actor is required.",
            "Pass the actor performing the close.",
        )
    response = close_task(
        task_id=task_id,
        actor=actor,
        closure_evidence=closure_evidence,
        submitted_by=_confirmer_attribution().get("submitted_by"),  # AIPOS-F73E 件②
        dry_run=False,
        repo_root=_resolve_queue_workspace(args),
    )
    if response.get("verdict") == Verdict.BLOCK:
        return _tool_result(response, is_error=True)
    response["surface"] = "mcp"
    response["operation"] = "queue_close"
    response["dry_run"] = False
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_converge_r_cards(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-354 S2: batch convergence of existing R cards.

    Scans all audit-derived cards (R cards) in claimed/ and pending/.
    For each, checks if the reviewed (parent) task has a verdict record.
    If yes, moves the R card to completed/ with closure metadata.
    Never deletes records; only moves cards.

    Use dry_run=true first to preview, then dry_run=false to execute.
    AIPOS-F101 件②: scope 读 verbs.schema 声明(required_scope=queue_close; 原只在可见性上索 queue_close, 调用时不验)。
    """
    if not _verb_scope_allowed("lybra_converge_r_cards"):
        return _verb_scope_denied("lybra_converge_r_cards", "R card convergence tools")
    args = arguments or {}
    actor = str(args.get("actor") or "system").strip()
    dry_run = bool(args.get("dry_run", True))
    response = converge_r_cards(
        repo_root=_repo_root(),
        actor=actor,
        dry_run=dry_run,
    )
    response["surface"] = "mcp"
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_mark_concluded(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-354 S3: explicit mark-concluded for report-style audits.

    For bypass scenarios where no formal verdict was landed via gate.
    Leaves a machine-readable closure marker so the card moves to completed/
    without producing a断层 card.

    Requires: task_id, and at least one of report_path or conclusion_note.
    AIPOS-F209 件②: outcome(pass | block, 值域 card.schema dependency_gate.conclusion.outcomes)与 CLI 同收; 结案后清理工作树(trigger=conclude)。
    AIPOS-F101 件②: scope 读 verbs.schema 声明(required_scope=queue_close; 原只在可见性上索 queue_close, 调用时不验)。
    """
    if not _verb_scope_allowed("lybra_mark_concluded"):
        return _verb_scope_denied("lybra_mark_concluded", "mark concluded tools")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _tool_result({
            "ok": False, "verdict": Verdict.BLOCK, "operation": "mark_concluded",
            "blocking_reasons": ["TASK_ID_REQUIRED: task_id is required"],
        }, is_error=True)
    # AIPOS-F209 件②: outcome 与 CLI `lybra mark-concluded --outcome` 同收、同一写路径(board_adapter.mark_concluded_task 内按
    # card.schema dependency_gate.conclusion.outcomes 校验, 值不在声明 = 拒); 缺省 = default_outcome 并提示(与 CLI 同)
    response = mark_concluded_task(
        task_id=task_id,
        report_path=str(args.get("report_path") or "").strip() or None,
        actor=str(args.get("actor") or "").strip() or None,
        conclusion_note=str(args.get("conclusion_note") or "").strip() or None,
        dry_run=bool(args.get("dry_run", True)),
        repo_root=_repo_root(),
        outcome=str(args.get("outcome") or "").strip() or None,
        # AIPOS-F221 件②: 复核打回返工(outcome = review_rework.outcome)的返工要点 / 验收, 与 CLI 同收同一写路径
        focus_items=args.get("focus_items"),
        acceptance_criteria=args.get("acceptance_criteria"),
    )
    response["surface"] = "mcp"
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_queue_withdraw_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-315: dry-run preview for withdrawing a task from queue.
    
    Requires: queue_withdraw scope, task_id, reason.
    Supports: pending or claimed tasks.
    AIPOS-F234: in-transit protection = board_adapter.withdraw_task (same judgement as confirm); ack_in_transit passes it.
    """
    if not _verb_scope_allowed("lybra_queue_withdraw_dry_run"):
        return _verb_scope_denied("lybra_queue_withdraw_dry_run", "queue withdraw tools")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _teaching_error(
            "TASK_ID_REQUIRED",
            "lybra_queue_withdraw_dry_run requires task_id.",
            "Pass the task_id of the task to withdraw.",
        )
    reason = str(args.get("reason") or "").strip()
    if not reason:
        return _teaching_error(
            "REASON_REQUIRED",
            "reason is required for task withdrawal.",
            "Provide the reason for withdrawing this task.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _teaching_error(
            "ACTOR_REQUIRED",
            "actor is required.",
            "Pass the actor performing the withdrawal.",
        )
    response = withdraw_task(
        task_id=task_id,
        actor=actor,
        reason=reason,
        dry_run=True,
        repo_root=_resolve_queue_workspace(args),
        ack_in_transit=args.get("ack_in_transit") is True,
    )
    if response.get("verdict") == Verdict.BLOCK:
        return _tool_result(response, is_error=True)
    response["surface"] = "mcp"
    response["operation"] = "queue_withdraw"
    response["dry_run"] = True
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_queue_withdraw_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-315: confirm withdraw — execute the withdrawal (move card to withdrawn/).
    
    Does NOT require owner_confirm (advisor callable).
    Re-validates all inputs and in-transit checks before executing.
    """
    if not _verb_scope_allowed("lybra_queue_withdraw_confirm"):
        return _verb_scope_denied("lybra_queue_withdraw_confirm", "queue withdraw tools")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _teaching_error(
            "TASK_ID_REQUIRED",
            "lybra_queue_withdraw_confirm requires task_id.",
            "Pass the task_id of the task to withdraw.",
        )
    reason = str(args.get("reason") or "").strip()
    if not reason:
        return _teaching_error(
            "REASON_REQUIRED",
            "reason is required for task withdrawal.",
            "Provide the reason for withdrawing this task.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _teaching_error(
            "ACTOR_REQUIRED",
            "actor is required.",
            "Pass the actor performing the withdrawal.",
        )
    workspace = _resolve_queue_workspace(args)
    response = withdraw_task(
        task_id=task_id,
        actor=actor,
        reason=reason,
        dry_run=False,
        repo_root=workspace,
        ack_in_transit=args.get("ack_in_transit") is True,
    )
    if response.get("verdict") == Verdict.BLOCK:
        return _tool_result(response, is_error=True)
    # AIPOS-F213 件①: 撤回写入后即经队列写落账唯一薄壳落账(与 CLI queue withdraw 同一 queue_writers; 原门侧不落账)
    attach_landing(response, land_after_write(workspace, queue_write_paths(response), actor=actor, subcommand="withdraw",
                                              task_id=str((response.get("data") or {}).get("task_id") or task_id)))
    response["surface"] = "mcp"
    response["operation"] = "queue_withdraw"
    response["dry_run"] = False
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_queue_amend_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-315: dry-run preview for amending a pending task.
    
    Requires: queue_amend scope, task_id, amendments, amendment_reason.
    Only works on pending tasks (claimed tasks cannot be amended mid-execution).
    Writes amendment record preserving original content.
    """
    if not _verb_scope_allowed("lybra_queue_amend_dry_run"):
        return _verb_scope_denied("lybra_queue_amend_dry_run", "queue amend tools")
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _teaching_error(
            "TASK_ID_REQUIRED",
            "lybra_queue_amend_dry_run requires task_id.",
            "Pass the task_id of the pending task to amend.",
        )
    amendments = args.get("amendments")
    if not amendments or not isinstance(amendments, dict):
        return _teaching_error(
            "AMENDMENTS_REQUIRED",
            "amendments dict is required with fields to update.",
            "Provide amendments dict with frontmatter fields or 'body' to change.",
        )
    amendment_reason = str(args.get("amendment_reason") or "").strip()
    if not amendment_reason:
        return _teaching_error(
            "REASON_REQUIRED",
            "amendment_reason is required.",
            "Provide the reason for this amendment.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _teaching_error(
            "ACTOR_REQUIRED",
            "actor is required.",
            "Pass the actor performing the amendment.",
        )
    response = amend_task(
        task_id=task_id,
        actor=actor,
        amendments=amendments,
        amendment_reason=amendment_reason,
        dry_run=True,
        repo_root=_resolve_queue_workspace(args),
    )
    if response.get("verdict") == Verdict.BLOCK:
        return _tool_result(response, is_error=True)
    response["surface"] = "mcp"
    response["operation"] = "queue_amend"
    response["dry_run"] = True
    return _tool_result(response, is_error=not bool(response.get("ok", False)))


def lybra_queue_amend_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-315: confirm amend — execute the amendment (update task + write amendment record).

    AIPOS-F157 件②(gap #132): 确认令牌口径与 lybra_queue_rework_confirm(AIPOS-F154)同一——只认 lybra_queue_amend_dry_run 签发的
    dry_run_token(operation=queue_amend), 经 execute_dry_run 以令牌计划里的原始参数重放同一 amend_task 预演核快照(卡仍 pending、改动值
    仍合 schema), 一致才写入。原实现不认令牌、按入参裸重做(预演与确认之间零绑定), 而薄壳工厂按令牌确认必拒 TASK_ID_REQUIRED。
    Does NOT require owner_confirm scope (advisor callable for governance amendments); owner_confirmation_token = 公开字面常量 OWNER_CONFIRMED。
    """
    if not _verb_scope_allowed("lybra_queue_amend_confirm"):
        return _verb_scope_denied("lybra_queue_amend_confirm", "queue amend tools")
    args = arguments or {}
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    if not dry_run_token:
        return _teaching_error(
            "DRY_RUN_REQUIRED",
            "lybra_queue_amend_confirm requires dry_run_token from a prior lybra_queue_amend_dry_run response "
            "(confirm no longer re-executes from raw arguments: the confirmed amendment must be the previewed one).",
            "Call lybra_queue_amend_dry_run first, review the preview, then confirm with its dry_run_token.",
        )
    if str(args.get("owner_confirmation_token") or "").strip() != OWNER_CONFIRMATION_TOKEN:
        return _teaching_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "queue_amend confirm requires owner_confirmation_token: OWNER_CONFIRMED (公开字面常量, 顾问自确认, AIPOS-328).",
            "Retry confirm with owner_confirmation_token set to the literal OWNER_CONFIRMED.",
        )
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _teaching_error(
            "ACTOR_REQUIRED",
            "actor is required on confirm.",
            "Pass the same actor reviewed in the dry-run preview.",
        )
    token = get_dry_run(dry_run_token)
    if token is None:
        return _teaching_error(
            "STALE_DRY_RUN",
            "dry_run_token was not found in this MCP server process, or it expired.",
            "Run lybra_queue_amend_dry_run again, review the new preview, then confirm.",
        )
    if token.operation != "queue_amend":
        return _teaching_error(
            "INCOMPATIBLE_DRY_RUN",
            "dry_run_token was recognized but is not compatible with lybra_queue_amend_confirm.",
            "Confirm only with a token produced by lybra_queue_amend_dry_run.",
        )
    response = execute_dry_run(dry_run_token, actor, owner_confirmation_token=OWNER_CONFIRMATION_TOKEN,
                               repo_root=_resolve_queue_workspace(args))
    if response.get("verdict") == Verdict.BLOCK or not response.get("ok", False):
        return _tool_result(response, is_error=True)
    response["surface"] = "mcp"
    response["operation"] = "queue_amend"
    response["dry_run"] = False
    return _tool_result(response, is_error=False)


def lybra_task_progress(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-323: agent self-reports task progress events (started/progress/completed/blocked).
    
    Agent pushes task facts to gate, which writes append-only event records to
    5_tasks/records/events/<task_id>/. Gate does NOT maintain online/offline state,
    does NOT timeout-judge liveness, does NOT push to anyone. Advisor/board read events as needed.
    
    This is the "agent opens mouth" direction (取代顾问观察式); gate只记录不判活、不心跳、不推送。
    跨机可用 (MCP HTTP, no gate filesystem access required).
    """
    if not _verb_scope_allowed("lybra_task_progress"):
        return _verb_scope_denied("lybra_task_progress", "task progress tools")
    
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    if not task_id:
        return _teaching_error(
            "TASK_ID_REQUIRED",
            "task_id is required for task progress events.",
            "Pass the task_id you are reporting progress for.",
        )
    
    event_type = str(args.get("event_type") or "").strip()
    progress_statuses = get_enum_values("progress_status")  # AIPOS-F104: 值域 = enums.schema progress_status(唯一声明)
    if event_type not in progress_statuses:
        return _teaching_error(
            "INVALID_EVENT_TYPE",
            f"event_type must be one of: {', '.join(progress_statuses)}. Got: {event_type}",
            "Pass a valid event_type.",
        )
    
    actor = str(args.get("actor") or "").strip()
    if not actor:
        return _teaching_error(
            "ACTOR_REQUIRED",
            "actor is required.",
            "Pass the actor (agent instance) reporting this event.",
        )
    
    # Optional fields
    summary = str(args.get("summary") or "").strip()
    model_self_reported = str(args.get("model_self_reported") or "").strip()
    stage = str(args.get("stage") or "").strip()
    reason = str(args.get("reason") or "").strip()
    
    # Write event record
    try:
        repo_root = _resolve_queue_workspace(args)
        # AIPOS-357: event write root guard — task progress events MUST land in the
        # Lybra governance workspace (a root containing 5_tasks/queue), never the
        # product repo (which has no 5_tasks/queue). If _repo_root() resolved to a
        # non-workspace root, the event would be invisible to the board and silently
        # misdirected (the S10 blocked_verdict_submit misdirect) — reject it.
        if not has_workspace_queue(repo_root):
            return _teaching_error(
                "EVENTS_ROOT_NOT_WORKSPACE",
                f"task progress events must be written to the Lybra governance workspace "
                f"(a root containing 5_tasks/queue), but the resolved root is not a "
                f"workspace: {repo_root}. This looks like the product repo or a "
                f"non-workspace root; an event written here would be invisible to the "
                f"board (S10 misdirect). Likely the gate's LYBRA_WORKSPACE_ROOT is "
                f"misconfigured or the gate is running from the product repo.",
                "Run the gate with LYBRA_WORKSPACE_ROOT pointing at the governance "
                "workspace (the directory that contains 5_tasks/queue), or invoke the "
                "gate from a location that resolves upward to such a workspace.",
            )
        timestamp = iso_z()
        
        # Build event record
        events_dir = record_dir(repo_root, "events", task_id)
        events_dir.mkdir(parents=True, exist_ok=True)
        
        # Event filename: <event_type>_<timestamp>.md
        timestamp_slug = file_slug("compact", timestamp)
        event_file = events_dir / f"{event_type}_{timestamp_slug}.md"
        
        # Build frontmatter
        metadata = {
            "record_type": RecordType.TASK_PROGRESS_EVENT,
            "event_type": event_type,
            "task_id": task_id,
            "actor": actor,
            "timestamp": timestamp,
        }
        if model_self_reported:
            metadata["model_self_reported"] = model_self_reported
        if stage:
            metadata["stage"] = stage
        if summary:
            metadata["summary"] = summary
        if reason:
            metadata["reason"] = reason
        
        # Build markdown — AIPOS-F87 件①: frontmatter 经单源 record_writer.render_markdown(safe_dump + 写后回读校验);
        # 原逐行拼接 + 内联手写引号化退役(值以 `**` 开头等仍会写出不可解析的记录)。
        from tools.aipos_cli.record_writer import render_markdown

        event_order = ["record_type", "event_type", "task_id", "actor", "timestamp", "model_self_reported", "stage", "summary", "reason"]
        event_fm = {key: metadata[key] for key in event_order if key in metadata and metadata[key]}
        lines = []
        lines.append(f"# Task Progress Event: {event_type}")
        lines.append("")
        lines.append(f"Agent `{actor}` reported {event_type} for task `{task_id}` at {timestamp}.")
        lines.append("")
        if summary:
            lines.append(f"## Summary")
            lines.append("")
            lines.append(summary)
            lines.append("")
        if reason:
            lines.append(f"## Reason")
            lines.append("")
            lines.append(reason)
            lines.append("")
        lines.append("---")
        lines.append("")
        lines.append("This event was self-reported by the agent via the task_progress MCP verb (AIPOS-323).")
        lines.append("Gate records only; it does not maintain online/offline state or judge timeouts.")
        lines.append("")
        
        event_file.write_text(render_markdown(event_fm, "\n".join(lines), event_order), encoding="utf-8")
        
        return _tool_result({
            "ok": True,
            "operation": "task_progress",
            "event_type": event_type,
            "task_id": task_id,
            "actor": actor,
            "timestamp": timestamp,
            "event_file": str(event_file.relative_to(repo_root)),
            "summary": summary or "(none)",
            "model_self_reported": model_self_reported or "(none)",
            "stage": stage or "(none)",
            "reason": reason or "(none)",
        }, is_error=False)
    except Exception as exc:
        return _teaching_error(
            "EVENT_WRITE_FAILED",
            f"Failed to write task progress event: {exc}",
            "Check gate logs and file permissions.",
        )


def lybra_gate_guidance(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-330 S3: Read-only gate guidance — given card + role, answer what to do next.

    AIPOS-F101 件①: 结论委托唯一推导核 next_resolver.derive_next_step(与 `lybra next` / loop 同一推导, 禁第二推导核);
    本工具只在推导结论之上附「该谁动 / 所需 scope(读 verbs.schema 声明)/ 该角色是否持有 / 谁持有」, 不另推导。

    This is the "agent asks gate" direction: kickoff no longer needs to describe the flow,
    it just says "ask the gate".
    """
    args = arguments or {}
    task_id = str(args.get("task_id") or "").strip()
    role = str(args.get("role") or "").strip()

    if not task_id:
        return _error_result("task_id is required")
    if not role:
        return _error_result("role is required")

    from tools.aipos_cli.next_resolver import derive_next_step
    from tools.aipos_cli.verb_contract import get_role_scope_map, who_holds_scope
    from tools.schema_loader import SchemaLoadError

    try:
        derivation = derive_next_step(task_id, Path(_repo_root()))
        verb = str(derivation.get("verb") or "")
        # 派生动词若是门工具(verbs.schema 声明), scope 读声明; 非门工具(如 lybra_finalize 本地命令)无门 scope
        scope_needed = _verb_scope(verb) if verb in TOOL_HANDLERS else None
    except (SchemaLoadError, OSError, ValueError) as exc:
        return _error_result(f"Failed to resolve guidance: {exc}")

    role_scopes = get_role_scope_map().get(role, [])
    return _tool_result({
        "ok": True,
        "source": "gate",
        "derivation_core": "tools/aipos_cli/next_resolver.derive_next_step",
        "role": role,
        "role_turn": str(derivation.get("triggered_by") or "") == role,
        "scope_needed": scope_needed,
        "scope_sufficient": (scope_needed in role_scopes) if scope_needed else True,
        "scope_holders": who_holds_scope(scope_needed) if scope_needed else [],
        "guidance": derivation,
    })


# ---------------------------------------------------------------------------
# AIPOS-350: Naming profile gate verbs
# ---------------------------------------------------------------------------

def lybra_naming_profile_get(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-350 S2: read the naming profile (alias layer) for the active workspace.

    Returns the full naming profile: prefix_mapping, project_segment (+aliases),
    host_segment (+aliases). Read-only; no scope required beyond basic gate access.
    """
    from tools.aipos_cli.naming_profile import get_naming_profile, generate_canonical_name
    try:
        profile = get_naming_profile(_repo_root())
    except Exception as exc:
        return _error_result(f"Failed to read naming profile: {exc}")
    # Also generate canonical names for all known roles
    generated = {}
    for role in sorted(profile.get("prefix_mapping", {}).keys()):
        try:
            generated[role] = generate_canonical_name(role, _repo_root())
        except ValueError:
            pass
    return _tool_result({
        "ok": True,
        "operation": "naming_profile_get",
        "naming_profile": profile,
        "generated_canonical_names": generated,
    })


def lybra_naming_profile_set(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-350 S2: modify the naming profile (alias layer).

    Supports setting: prefix_mapping (single role->prefix), project_segment,
    host_segment, and their aliases. All changes are append-only logged.
    Requires owner scope (this is an Owner/advisor governance action).
    """
    from tools.aipos_cli.naming_profile import (
        get_naming_profile,
        set_prefix_mapping,
        set_project_segment,
        set_host_segment,
        add_project_segment_alias,
        add_host_segment_alias,
    )
    args = arguments or {}
    actor = str(args.get("actor") or "").strip() or "owner"
    reason = str(args.get("reason") or "").strip()
    changes_made: list[dict[str, Any]] = []
    root = _repo_root()
    try:
        # Set prefix for a role
        if "prefix_role" in args and "prefix_value" in args:
            role = str(args["prefix_role"]).strip()
            prefix = str(args["prefix_value"]).strip()
            set_prefix_mapping(root, role, prefix, by=actor, reason=reason)
            changes_made.append({"action": "set_prefix", "role": role, "prefix": prefix})
        # Set project segment
        if "project_segment" in args:
            aliases = args.get("project_segment_aliases")
            if isinstance(aliases, list):
                aliases = [str(a) for a in aliases]
            else:
                aliases = None
            set_project_segment(root, str(args["project_segment"]), aliases=aliases, by=actor, reason=reason)
            changes_made.append({"action": "set_project_segment", "value": args["project_segment"]})
        # Set host segment
        if "host_segment" in args:
            aliases = args.get("host_segment_aliases")
            if isinstance(aliases, list):
                aliases = [str(a) for a in aliases]
            else:
                aliases = None
            set_host_segment(root, str(args["host_segment"]), aliases=aliases, by=actor, reason=reason)
            changes_made.append({"action": "set_host_segment", "value": args["host_segment"]})
        # Add project segment alias
        if "add_project_alias" in args:
            add_project_segment_alias(root, str(args["add_project_alias"]), by=actor, reason=reason)
            changes_made.append({"action": "add_project_alias", "alias": args["add_project_alias"]})
        # Add host segment alias
        if "add_host_alias" in args:
            add_host_segment_alias(root, str(args["add_host_alias"]), by=actor, reason=reason)
            changes_made.append({"action": "add_host_alias", "alias": args["add_host_alias"]})
    except (ValueError, FileNotFoundError) as exc:
        return _error_result(f"Naming profile update failed: {exc}")
    if not changes_made:
        return _error_result("No naming profile changes specified. Provide one of: prefix_role+prefix_value, project_segment, host_segment, add_project_alias, add_host_alias.")
    # Return updated profile
    from tools.aipos_cli.naming_profile import get_naming_profile as gnp, generate_canonical_name as gcn
    updated = gnp(root)
    generated = {}
    for role in sorted(updated.get("prefix_mapping", {}).keys()):
        try:
            generated[role] = gcn(role, root)
        except ValueError:
            pass
    return _tool_result({
        "ok": True,
        "operation": "naming_profile_set",
        "changes": changes_made,
        "naming_profile": updated,
        "generated_canonical_names": generated,
    })


def lybra_roles_register(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-352F1: register a custom role in the workspace registry.

    Custom roles are workspace data (project.json). A custom role = {name → builtin_class}.
    Owner-gated: requires owner_authorization_ref (audit trail per AIPOS-346F2).
    Registry carries ZERO scope fields (anti-privilege-escalation).
    """
    from tools.aipos_cli.custom_roles import register_custom_role
    args = arguments or {}
    name = str(args.get("name") or "").strip()
    builtin_class = str(args.get("builtin_class") or args.get("class") or "").strip()
    owner_authorization_ref = str(args.get("owner_authorization_ref") or "").strip() or None
    reason = str(args.get("reason") or "").strip()
    if not name:
        return _error_result("Missing required parameter: name")
    if not builtin_class:
        return _error_result("Missing required parameter: builtin_class (or class)")
    if not owner_authorization_ref:
        return _error_result(
            "Missing required parameter: owner_authorization_ref. "
            "Custom role registration is owner-gated (AIPOS-346F2). "
            "Provide a reference to the owner authorization decision."
        )
    # AIPOS-F78B 件④a: CLI `roles register` 改调本动词(唯一实现; 未挂入的 dry_run/confirm 对已删); 落盘根按入参 workspace_root
    try:
        root = _resolve_queue_workspace(args)
    except ValueError as exc:
        return _teaching_error("WORKSPACE_ROOT_INVALID", str(exc), "Pass a workspace_root the token is scoped to, or omit it.")
    try:
        updated = register_custom_role(
            root, name, builtin_class,
            by=owner_authorization_ref,
            reason=reason or f"owner-authorization-ref: {owner_authorization_ref}",
        )
    except ValueError as exc:
        return _error_result(f"Custom role registration failed: {exc}")
    return _tool_result({
        "ok": True,
        "operation": "roles_register",
        "name": name,
        "builtin_class": builtin_class,
        "owner_authorization_ref": owner_authorization_ref,
        "custom_roles": updated,
    })


def lybra_roles_remove(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-352F1: remove a custom role from the workspace registry. Idempotent.

    Owner-gated: requires owner_authorization_ref (audit trail per AIPOS-346F2).
    """
    from tools.aipos_cli.custom_roles import remove_custom_role
    args = arguments or {}
    name = str(args.get("name") or "").strip()
    owner_authorization_ref = str(args.get("owner_authorization_ref") or "").strip() or None
    reason = str(args.get("reason") or "").strip()
    if not name:
        return _error_result("Missing required parameter: name")
    if not owner_authorization_ref:
        return _error_result(
            "Missing required parameter: owner_authorization_ref. "
            "Custom role removal is owner-gated (AIPOS-346F2). "
            "Provide a reference to the owner authorization decision."
        )
    root = _repo_root()
    try:
        updated = remove_custom_role(
            root, name,
            by=owner_authorization_ref,
            reason=reason or f"owner-authorization-ref: {owner_authorization_ref}",
        )
    except ValueError as exc:
        return _error_result(f"Custom role removal failed: {exc}")
    return _tool_result({
        "ok": True,
        "operation": "roles_remove",
        "name": name,
        "owner_authorization_ref": owner_authorization_ref,
        "custom_roles": updated,
    })


# AIPOS-F216 件②: AIPOS-F24 的 lybra_project_new / lybra_project_set_repo 门动词(自 F24 起从未登记进 TOOL_HANDLERS)删除——
# 建项目 / 改项目产品仓 = home 根上的 Owner 本机动作(AIPOS-226 裁定 2=a 本地脚手架), 门 token 按项目绑定, 不承接跨项目建 / 改。

def _enroll_code_dry_run_store_prune(now: datetime | None = None) -> None:
    """F23: 清理过期的 enroll-code dry-run token。"""
    now = now or utc_now()
    expired = []
    for token, rec in _ENROLL_CODE_DRY_RUNS.items():
        try:
            exp = datetime.fromisoformat(str(rec.get("expires_at", "")).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= now:
                expired.append(token)
        except ValueError:
            expired.append(token)
    for token in expired:
        _ENROLL_CODE_DRY_RUNS.pop(token, None)


# F24A: 发码动词已知参数面(未知参数一律报错, 禁静默吞 —— F24 证据②)
_ENROLL_CODE_KNOWN_ARGS = frozenset({
    "role", "instance", "ttl", "gate_url", "governance_root",
    "owner_authorization_ref", "reason", "actor", "agent_instance",
    "project",  # AIPOS-F274: dispatch 路由键(显式目标项目; 与 governance_root 同给时须一致)
    "owner_intent_ref", "delegation_id", "challenge_id",  # AIPOS-F303: lybra-advisor 委托代理路径
})
# F24A: lybra_enroll_code_confirm 已知参数面
_ENROLL_CODE_CONFIRM_KNOWN_ARGS = frozenset({
    "dry_run_token", "owner_confirmation_token", "actor", "agent_instance",
    "project",  # AIPOS-F274: 同 dry_run 的显式目标项目(码记录 / 运输凭证落目标项目根)
})


def _list_registered_projects(home_root: Path) -> list[str]:
    """F24A: 项目注册表 —— 扫描 home 下已建立项目(5_tasks/queue + project.json 双标记)。

    与 workspace_config.resolve_project_root 同一判据(单一真相=双标记), 只读不建。
    """
    names: list[str] = []
    try:
        for child in sorted(home_root.iterdir()):
            if child.is_dir() and has_workspace_queue(child, established=True):  # AIPOS-F88 件②: 唯一结构判据
                names.append(child.name)
    except OSError:
        pass
    return names


def _resolve_governance_root_arg(value: Any) -> tuple[str | None, dict[str, Any] | None]:
    """F24A: governance_root 从项目注册表校验(验收②: 不存在的根必报错)。

    接受两种形式(均须命中注册表, fail-closed):
      - 裸项目名(如 "lybra")→ 解析 <home>/<name>
      - 绝对路径 → 必须等于 <home>/<某已注册项目> 的解析值
    返回 (resolved_absolute, None) 或 (None, teaching_error)。
    """
    raw = str(value or "").strip()
    if not raw:
        return None, None
    try:
        home = resolve_home_root()
    except Exception as exc:
        return None, _teaching_error(
            "GOVERNANCE_ROOT_UNRESOLVABLE",
            f"Cannot resolve the home root to validate governance_root against the project registry: {exc}",
            "Ensure LYBRA_HOME_ROOT / global config points at the projects home, then retry.",
        )
    registered = _list_registered_projects(home)
    # ① 裸项目名直接命中注册表
    if raw in registered:
        return str((home / raw).resolve()), None
    # ② 绝对路径 → 必须是 <home>/<已注册项目>
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        resolved_candidate = str(candidate.resolve())
        for name in registered:
            if resolved_candidate == str((home / name).resolve()):
                return resolved_candidate, None
    listing = ", ".join(registered) if registered else "(none — home root has no established projects)"
    return None, _teaching_error(
        "UNKNOWN_GOVERNANCE_ROOT",
        f"governance_root {raw!r} is not a registered project under {home} "
        f"(registry = 5_tasks/queue + project.json). Registered projects: {listing}",
        "Pass a registered project name or its absolute path under the home root, then retry. "
        "Unknown/unregistered roots are rejected fail-closed (F24A 验收②: 未知根必报错, 不静默吞).",
        example_args={
            "role": "executor", "instance": "<实例>", "ttl": 86400,
            "owner_authorization_ref": "<owner-authorization-ref>",
            "governance_root": registered[0] if registered else "<home>/<registered-project>",
        },
    )


def _enroll_issuer_denied(role: str, role_class: str, *, delegated_approved: bool = False) -> dict[str, Any] | None:
    """AIPOS-F280 件①: 签码角色权限(声明表 roles.schema enroll_code_issuance, 唯一判定 enrollment.enroll_issuer_refusal)。拒 = teaching error
    (拒因码 = 声明 reject_code, 文案按用户语言); 放行 = None。dry_run / 单相动词校验与 confirm 复核同调。"""
    if delegated_approved:
        return None
    from tools.aipos_cli.enrollment import enroll_issuer_refusal

    refusal = enroll_issuer_refusal(_capability_token(), role, role_class)
    if refusal is None:
        return None
    return _teaching_error(refusal["code"], _owner_voice(refusal["message"]), _owner_voice(refusal["next"]),
                           doc_ref="AIPOS-F280 roles.schema enroll_code_issuance")


def _validate_enroll_code_args(args: dict[str, Any], *, verb_name: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """F23/F24A: 发码参数校验(dry_run 与单相动词共用)。返回 (validated, teaching_error)。

    F24A: ①未知参数一律报错(禁静默吞, F24 证据②); ②governance_root 从项目注册表校验
    (不存在的根必报错); 缺省回落发码门服务的工作区根(与交换/land 同根)。
    AIPOS-F280 件①: 显式目标项目域判定之后(与 dispatch「项目闸 → scope」同序)按动词声明 required_scope 索 scope(_verb_scope_allowed,
    门 scope 唯一读取口), 角色解析后按声明表判签发方可签的角色类。
    """
    unknown = sorted(set(args) - _ENROLL_CODE_KNOWN_ARGS)
    if unknown:
        return {}, _teaching_error(
            "UNKNOWN_PARAMETER",
            f"lybra_enroll_code_* received unknown parameter(s): {', '.join(unknown)}. "
            f"Known parameters: {', '.join(sorted(_ENROLL_CODE_KNOWN_ARGS))}.",
            "Retry with only the known parameters. Unknown parameters are rejected fail-closed "
            "(F24A: 未知参数必报错, 禁静默吞 —— 拼错参数名不会被当作已生效).",
            example_args={
                "role": "executor", "instance": "<实例>", "ttl": 86400,
                "owner_authorization_ref": "<owner-authorization-ref>",
                "governance_root": "<home>/<registered-project>",
            },
        )
    role = str(args.get("role") or "").strip()
    instance = str(args.get("instance") or "").strip() or None
    ttl_raw = args.get("ttl")
    gate_url = str(args.get("gate_url") or "").strip() or None
    governance_root_raw = str(args.get("governance_root") or "").strip() or None
    owner_authorization_ref = str(args.get("owner_authorization_ref") or "").strip() or None
    reason = str(args.get("reason") or "").strip()
    governance_root: str | None = None
    scope_trace: dict[str, str] | None = None
    if governance_root_raw:
        governance_root, err = _resolve_governance_root_arg(governance_root_raw)
        if err is not None:
            return {}, err
        # AIPOS-F274: 显式 governance_root = 显式目标项目, 经唯一执法点核凭据项目域(原只核注册, 不核项目域 = 项目域凭据可为别的项目签码);
        # Owner 角色类对 home 根内已注册项目放宽。与显式 project 参数同给时须一致(不猜)。
        from tools.project_resolution import ProjectEnforcer, cross_project_trace

        target_name = Path(governance_root).name
        explicit_project = str(args.get("project") or "").strip()
        if explicit_project and explicit_project != target_name:
            return {}, _teaching_error(
                "PROJECT_MISMATCH",
                f"project {explicit_project!r} and governance_root {governance_root!r} (project {target_name!r}) name different projects.",
                "Pass the same target project in both, or omit project.",
            )
        cap = _capability_token()
        allowed, why = ProjectEnforcer.check_project_scope(cap, target_name, explicit=True, target_root=governance_root)
        if not allowed:
            return {}, _project_scope_denied_result(
                f"governance_root resolves to project '{target_name}', outside the token's authorized projects "
                f"{list(cap.get('projects') or [])}." + (f" ({why})" if why else ""))
        scope_trace = cross_project_trace(cap, target_name)
    if not _verb_scope_allowed(verb_name):  # AIPOS-F280 件①: 签码只 Owner 类与顾问类(声明 required_scope)
        return {}, _verb_scope_denied(verb_name, "enrollment code issuance tools")
    if not role:
        return {}, _teaching_error(
            "MISSING_ROLE",
            "Missing required parameter: role.",
            "Provide role (e.g. executor/auditor/advisor or a registered custom role). "
            "Example: lybra_enroll_code_dry_run with {\"role\": \"executor\", "
            "\"instance\": \"<实例>\", \"ttl\": 86400, "
            "\"owner_authorization_ref\": \"<owner-authorization-ref>\"}",
            example_args={"role": "executor", "instance": "<实例>", "ttl": 86400,
                          "owner_authorization_ref": "<owner-authorization-ref>"},
        )
    if not owner_authorization_ref:
        return {}, _teaching_error(
            "MISSING_OWNER_AUTHORIZATION",
            "Missing required parameter: owner_authorization_ref. "
            "Enrollment code generation is owner-gated (AIPOS-362 security model).",
            "Provide a reference to the Owner authorization decision (e.g. the decision_log id "
            "or task id authorizing this enrollment), then retry.",
            example_args={"role": role, "instance": instance or "<实例>", "ttl": 86400,
                          "owner_authorization_ref": "<owner-authorization-ref>"},
        )
    ttl: int | None = None
    if ttl_raw is not None:
        try:
            ttl = int(ttl_raw)
            if ttl <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return {}, _teaching_error(
                "INVALID_TTL",
                f"ttl must be a positive integer (seconds); got: {ttl_raw!r}",
                "Retry with ttl as a positive integer (e.g. 86400 for 24h), or omit for the default 86400.",
            )
    # role must resolve (built-in or custom)
    from tools.aipos_cli.custom_roles import resolve_role_to_class
    root = _repo_root()
    role_class = resolve_role_to_class(role, root)
    if not role_class:
        return {}, _teaching_error(
            "UNKNOWN_ROLE",
            f"Unknown role: {role}. Role must be a built-in or registered custom role.",
            "Use a built-in role (executor/auditor/advisor/owner/planner) or register the custom role first "
            "(lybra_roles_register), then retry.",
        )
    # AIPOS-F134 件②: 治理席位类(顾问/规划方)码必须带实例——判定唯一实现 enrollment.governance_seat_instance_refusal(发码同用)
    from tools.aipos_cli.enrollment import governance_seat_instance_refusal

    refusal = governance_seat_instance_refusal(role, instance, governance_root or root)
    if refusal:
        return {}, _teaching_error(
            "INSTANCE_REQUIRED", refusal, "Retry with instance set (e.g. {\"instance\": \"<role-prefix>.<project>.<host>\"}).",
            example_args={"role": role, "instance": "<实例>", "ttl": 86400, "owner_authorization_ref": owner_authorization_ref},
        )
    # AIPOS-F274: Owner 类角色(project_scope=cross_project)的码只许 Owner 类凭据发起——否则非 Owner 凭据可自签 Owner 码、兑换出
    # Owner 凭据, 绕过「只放宽 Owner」的边界(roles.schema project_scope_semantics.owner_explicit_target.owner_role_codes)
    from tools.aipos_cli.enrollment import issuer_role_class
    from tools.project_resolution import role_is_cross_project

    if role_is_cross_project({"role": role, "role_class": role_class}) and issuer_role_class(_capability_token()) != "owner":
        return {}, _teaching_error(
            "OWNER_CODE_REQUIRES_OWNER",
            f"An enrollment code for the cross-project role {role!r} can only be issued with an Owner credential.",
            "Ask the Owner to issue this code (Owner credential), or issue a code for a non-Owner role.",
        )
    delegation_trace: dict[str, str] | None = None
    delegated_approved = False
    if _is_lybra_advisor_delegated_caller():
        from tools.aipos_cli.owner_delegation import check_delegated_op

        target_proj = Path(governance_root).name if governance_root else (str(args.get("project") or "").strip() or Path(root).name)
        chk = check_delegated_op(
            resolve_home_root(),
            _delegated_actor_id(),
            target_proj,
            "enroll_code",
            {"role": role, "role_class": role_class, "instance": instance},
            owner_intent_ref=str(args.get("owner_intent_ref") or "").strip() or None,
            delegation_id=str(args.get("delegation_id") or "").strip() or None,
            challenge_id=str(args.get("challenge_id") or "").strip() or None,
            consume_challenge=False,
            create_challenge_on_tier3=False,
        )
        if not chk.get("allowed"):
            return {}, _delegation_teaching_error(chk)
        delegation_trace = chk["trace"]
        delegated_approved = True
    denied = _enroll_issuer_denied(role, role_class, delegated_approved=delegated_approved)  # AIPOS-F280 件①: 签发方角色类可签哪些角色类(声明表)
    if denied is not None:
        return {}, denied
    validated = {
        "role": role,
        "role_class": role_class,  # AIPOS-F280: confirm 复核签码角色权限用
        "instance": instance,
        "ttl": ttl,
        "gate_url": gate_url,
        "governance_root": governance_root,
        "owner_authorization_ref": owner_authorization_ref,
        "reason": reason,
        "scope_trace": scope_trace,  # AIPOS-F274 件④: 跨项目签码追溯(门算, 不收客户端值)
        "delegation_trace": delegation_trace,  # AIPOS-F303 件③: 委托三要素追溯(Owner 直签为 None)
        "target_project": Path(governance_root).name if governance_root else (str(args.get("project") or "").strip() or Path(root).name),
        "challenge_id": str(args.get("challenge_id") or "").strip() or None,  # AIPOS-F303A: confirm 复核原样转交
    }
    return validated, None


def lybra_enroll_code_dry_run(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F23: advisor-driven enrollment code issuance (preview).

    Two-phase per verbs.schema stage_contract: dry_run validates and previews,
    confirm mints the self-contained code (single issuance implementation shared
    with CLI `lybra roles enroll-code`). Owner-gated via owner_authorization_ref.
    """
    args = arguments or {}
    validated, err = _validate_enroll_code_args(args, verb_name="lybra_enroll_code_dry_run")
    if err is not None:
        return err

    from tools.aipos_cli.enrollment import ENROLL_DEFAULT_TTL_SECONDS
    actor = str(args.get("actor") or "mcp.client").strip()
    now = utc_now()
    token = f"enrolldr_{os.urandom(16).hex()}"
    expires_at = now.replace(microsecond=0)
    from datetime import timedelta
    expires_at = (expires_at + timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
    _ENROLL_CODE_DRY_RUNS[token] = {
        "validated": validated,
        "actor": actor,
        "created_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "expires_at": expires_at,
    }
    _enroll_code_dry_run_store_prune(now)

    effective_ttl = validated["ttl"] or ENROLL_DEFAULT_TTL_SECONDS
    preview = {
        "role": validated["role"],
        "instance": validated["instance"],
        "ttl_seconds": effective_ttl,
        "owner_authorization_ref": validated["owner_authorization_ref"],
        "reason": validated["reason"] or "(none)",
        "gate_url": validated["gate_url"] or "(缺省推导: connection.json mcp.rpc_url 非 loopback, 否则 config.schema urls.gate_local)",
        "governance_root": validated["governance_root"] or "(缺省回落: 发码门服务的工作区根, 与交换/land 同根)",
        "will_mint": [
            "enrollment record (single-use + TTL + revocable, AIPOS-362 面不动)",
            "transport credential (zero-scope, TTL 与码一致, 注册进 gate connection.json)",
            "self-contained code (LYBRAENROLL1.<base64>, 内嵌 gate_url/governance_root/运输凭证)",
        ],
        "confirm_output": "paste_text = " + _enroll_command_shape(),
    }
    return _tool_result({
        "ok": True,
        "operation": "enroll_code_dry_run",
        "preview": preview,
        "dry_run_token": token,
        "dry_run_expires_at": expires_at,
        "client_hint": (
            "AIPOS-328: 顾问自行confirm。使用 lybra_enroll_code_confirm 带上 dry_run_token 与 "
            "owner_confirmation_token='OWNER_CONFIRMED'(字面常量,非秘密)。confirm 输出 paste_text = 交给接收方执行的 "
            + _enroll_command_shape() + "。"
        ),
    })


def _enroll_command_shape(code: str = "<自包含码>") -> str:
    """AIPOS-F93 件②: 门侧动词说明里的兑换命令形 = onboarding.render_enroll_command(与 paste_text 同一渲染源, 禁第二份文案)。"""
    from tools.aipos_cli.onboarding import render_enroll_command

    return render_enroll_command(code)


def lybra_enroll_code_confirm(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F23: confirm enrollment code issuance — mints the self-contained code.

    Returns paste_text (AIPOS-F93 件②): the product command the recipient runs —
    onboarding.render_enroll_command (single render: onboarding.enroll_delivery, shared with CLI roles enroll-code)
    """
    args = arguments or {}
    unknown = sorted(set(args) - _ENROLL_CODE_CONFIRM_KNOWN_ARGS)
    if unknown:
        return _teaching_error(
            "UNKNOWN_PARAMETER",
            f"lybra_enroll_code_confirm received unknown parameter(s): {', '.join(unknown)}. "
            f"Known parameters: {', '.join(sorted(_ENROLL_CODE_CONFIRM_KNOWN_ARGS))}.",
            "Retry with only the known parameters (governance_root 等发码参数属于 dry_run 阶段, confirm 只认 dry_run_token/owner_confirmation_token).",
        )
    if not _verb_scope_allowed("lybra_enroll_code_confirm"):  # AIPOS-F280 件①: 与 dry_run 同一声明 required_scope
        return _verb_scope_denied("lybra_enroll_code_confirm", "enrollment code issuance tools")
    dry_run_token = str(args.get("dry_run_token") or "").strip()
    owner_confirmation_token = str(args.get("owner_confirmation_token") or "").strip()
    if not dry_run_token:
        return _teaching_error(
            "MISSING_DRY_RUN_TOKEN",
            "lybra_enroll_code_confirm requires dry_run_token from lybra_enroll_code_dry_run.",
            "Call lybra_enroll_code_dry_run first, then pass its dry_run_token here.",
        )
    if owner_confirmation_token != OWNER_CONFIRMATION_TOKEN:
        return _teaching_error(
            "OWNER_CONFIRMATION_REQUIRED",
            "lybra_enroll_code_confirm requires owner_confirmation_token: OWNER_CONFIRMED (AIPOS-328).",
            "Retry confirm with owner_confirmation_token set to the literal OWNER_CONFIRMED "
            "(公开常量, 非秘密; Owner 不需参与此步骤).",
        )
    record = _ENROLL_CODE_DRY_RUNS.get(dry_run_token)
    if record is None:
        return _teaching_error(
            "STALE_DRY_RUN",
            f"dry_run_token not found or expired: {dry_run_token[:16]}...",
            "Run lybra_enroll_code_dry_run again and confirm with the new dry_run_token "
            "(dry-run token TTL = 600s, in-memory).",
        )
    try:
        exp = datetime.fromisoformat(str(record.get("expires_at")).replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= utc_now():
            _ENROLL_CODE_DRY_RUNS.pop(dry_run_token, None)
            return _teaching_error(
                "TOKEN_EXPIRED",
                "The dry_run_token expired before confirm.",
                "Run lybra_enroll_code_dry_run again and confirm with the new dry_run_token.",
            )
    except ValueError:
        pass
    # AIPOS-F280 件①: 确认方凭据复核签码角色权限(确认可换凭据; 拒 = 不消费预演令牌)
    delegated_confirm_ok = False
    if _is_lybra_advisor_delegated_caller():
        dtrace = record["validated"].get("delegation_trace")
        if not isinstance(dtrace, dict):
            return _teaching_error("DELEGATION_NOT_FOUND", "Delegated confirm requires a delegation-verified dry-run.", "Retry dry_run with owner_intent_ref.")
        from tools.aipos_cli.owner_delegation import check_delegated_op

        chk = check_delegated_op(
            resolve_home_root(),
            _delegated_actor_id(),
            str(record["validated"].get("target_project") or ""),
            "enroll_code",
            {
                "role": record["validated"]["role"],
                "role_class": record["validated"].get("role_class"),
                "instance": record["validated"].get("instance"),
            },
            owner_intent_ref=str(dtrace.get("owner_intent_ref") or ""),
            delegation_id=str(dtrace.get("delegation_id") or "") or None,
            challenge_id=str(record["validated"].get("challenge_id") or "") or None,  # AIPOS-F303A: 与 dry_run 同参
            consume_challenge=True,
            create_challenge_on_tier3=False,
        )
        if not chk.get("allowed"):
            return _delegation_teaching_error(chk)
        delegated_confirm_ok = True
    denied = _enroll_issuer_denied(
        str(record["validated"]["role"]),
        str(record["validated"].get("role_class") or ""),
        delegated_approved=delegated_confirm_ok,
    )
    if denied is not None:
        return denied
    # 一次性消费(confirm 后 token 作废)
    _ENROLL_CODE_DRY_RUNS.pop(dry_run_token, None)

    root = _repo_root()
    validated = record["validated"]
    from tools.aipos_cli.enrollment import (
        ENROLL_DEFAULT_TTL_SECONDS,
        issue_self_contained_code,
    )
    root = _repo_root()
    try:
        result = issue_self_contained_code(
            root,
            role=validated["role"],
            instance=validated["instance"],
            ttl_seconds=validated["ttl"],
            gate_url=validated["gate_url"],
            governance_root=validated.get("governance_root"),
            by=(validated["delegation_trace"]["delegate_actor"] if validated.get("delegation_trace") else validated["owner_authorization_ref"]),
            reason=validated["reason"] or f"owner-authorization-ref: {validated['owner_authorization_ref']}",
            scope_trace=validated.get("scope_trace"),
            delegation_trace=validated.get("delegation_trace"),
        )
    except Exception as exc:
        return _error_result(f"Enrollment code issuance failed: {exc}")

    # 热重载: 运输凭证即刻生效(码发出去马上就能用)
    # AIPOS-F115 件③: 重载失败进 warnings(原 except Exception: pass 吞, 应答仍宣称「码即刻可用」)
    reload_error = _reload_token_registry()
    if reload_error:
        result.setdefault("warnings", []).append(reload_error)

    result["operation"] = "enroll_code_confirm"
    # AIPOS-F93 件②: paste_text / paste_instruction / next_step 由 issue_self_contained_code 经 onboarding.enroll_delivery 给出(门与 CLI 同一份)
    result["security_notice"] = (
        "自包含码内嵌零 scope 运输凭证(仅够过 transport 层调兑换动词), 真正凭据是兑换出的角色 token; "
        "码单次 + TTL + 可撤销(lybra_roles_enroll_revoke)。"
    )
    return _tool_result(result)


def lybra_roles_enroll_code(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-362/F23: generate a one-time enrollment code for remote agent credential bootstrap.

    Owner-gated: requires owner_authorization_ref.
    F23: delegates to the SAME issuance implementation as lybra_enroll_code_confirm
    (issue_self_contained_code — 发码只有一份实现, 且只住在门进程内; F24A 起 CLI roles
    enroll-code 改为调门动词的薄壳, 不再直接调本实现 —— 死凭证类缺陷根除).
    The returned self-contained code embeds gate_url/governance_root/transport credential.
    """
    args = arguments or {}
    validated, err = _validate_enroll_code_args(args, verb_name="lybra_roles_enroll_code")
    if err is not None:
        return err
    from tools.aipos_cli.enrollment import issue_self_contained_code
    root = _repo_root()
    try:
        result = issue_self_contained_code(
            root,
            role=validated["role"],
            instance=validated["instance"],
            ttl_seconds=validated["ttl"],
            gate_url=validated["gate_url"],
            governance_root=validated.get("governance_root"),
            by=(validated["delegation_trace"]["delegate_actor"] if validated.get("delegation_trace") else validated["owner_authorization_ref"]),
            reason=validated["reason"] or f"owner-authorization-ref: {validated['owner_authorization_ref']}",
            scope_trace=validated.get("scope_trace"),
            delegation_trace=validated.get("delegation_trace"),
        )
    except ValueError as exc:
        return _error_result(f"Enrollment code creation failed: {exc}")
    reload_error = _reload_token_registry()  # AIPOS-F115 件③: 失败进 warnings(原 except Exception: pass)
    return _tool_result({
        **({"warnings": [reload_error]} if reload_error else {}),
        "ok": True,
        "operation": "roles_enroll_code",
        "code_id": result["code_id"],
        "self_contained_code": result["self_contained_code"],
        "paste_text": result["paste_text"],
        "paste_instruction": result["paste_instruction"],
        "next_step": result["next_step"],
        "enrollment": {
            "code_id": result["code_id"],
            "fingerprint": result["fingerprint"],
            "role": result["role"],
            "instance": result["instance"],
            "expires_at": result.get("expires_at"),
        },
        "security_notice": (
            "The enrollment code is shown only once. Token values never appear in logs or responses. "
            "F23: self-contained code embeds a zero-scope transport credential; the code is the "
            "single-use + TTL + revocable auth."
        ),
    })


def lybra_roles_enroll_exchange(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-362/F23: exchange an enrollment code for a capability token.

    This is a PUBLIC endpoint at operation level (no scope required). Authentication =
    the code itself: for self-contained codes (LYBRAENROLL1.*) the embedded zero-scope
    transport credential is the HTTP transport auth (F23: bootstrap-token 要求删除, 码即运输认证);
    legacy plain codes still rely on any valid bearer at transport layer.

    F23 验收⑦ (交换与落盘原子): first exchange mints the token and opens a grace window —
    the code is retryable for the SAME token until the workstation lands (lybra_roles_enroll_land)
    or the grace window expires. Landing failure never burns the code silently.

    F23 大项C②: every ok=False path carries reason + next step (F9 teaching errors).

    FIX-2: Gate 侧必须注册新铸 token 到凭据源并即时生效。
    """
    from tools.aipos_cli.enrollment import (
        decode_self_contained_code,
        get_enrollment_status,
        mark_enrollment_used,
    )
    import secrets
    args = arguments or {}
    raw_code = str(args.get("code") or "").strip()
    if not raw_code:
        return _teaching_error(
            "MISSING_CODE",
            "Missing required parameter: code.",
            "Pass the enrollment code (self-contained LYBRAENROLL1.<base64> from lybra_enroll_code_confirm, "
            "or a plain code). Example: {\"code\": \"LYBRAENROLL1.eyJ...\"}",
            example_args={"code": "LYBRAENROLL1.<base64>"},
        )

    # F23: 自包含码 → 取内层裸码(运输凭证已在 transport 层用掉, 不进业务参数)
    code = raw_code
    sc = decode_self_contained_code(raw_code)
    if sc is not None:
        code = sc["code"]

    root = _repo_root()
    try:
        status, record = get_enrollment_status(root, code)
    except Exception as exc:
        return _teaching_error(
            "EXCHANGE_FAILED",
            f"Enrollment exchange failed: {exc}",
            "Retry; if it persists, ask the advisor to inspect .lybra/enrollments.json on the gate side.",
        )

    if not record:
        return _teaching_error(
            "CODE_NOT_FOUND",
            "Enrollment code not found (or it is a plain legacy code issued by another gate).",
            "Use the exact self-contained code from the advisor's confirm output "
            "(" + _enroll_command_shape("LYBRAENROLL1.<base64>") + "). If it was issued for another gate/workspace, "
            "ask the advisor to re-issue against this gate.",
        )
    if status == "revoked":
        return _teaching_error(
            "CODE_REVOKED",
            f"Enrollment code is revoked (code_id={record.get('code_id')}, revoked_at={record.get('revoked_at')}).",
            "The code was revoked by the owner/advisor. Ask for a fresh code (lybra_enroll_code_dry_run/confirm).",
        )
    if status == "expired":
        return _teaching_error(
            "CODE_EXPIRED",
            f"Enrollment code is expired (expires_at={record.get('expires_at')}).",
            "Ask the advisor for a fresh code (lybra_enroll_code_dry_run/confirm with a longer ttl).",
        )

    # --- F23 验收⑦: grace 窗口内重试 → 返回同一 token(不重铸, 码不白烧) ---
    if status == "used":
        minted = record.get("minted_token_entry") or {}
        if not record.get("landed_at") and minted:
            return _tool_result({
                "ok": True,
                "operation": "roles_enroll_exchange",
                "retry": True,
                "reason": "落盘重试: grace 窗口内同码免费重试, 返回同一 token(未重铸)",
                "grace_until": record.get("grace_until"),
                "token_entry": minted,
                "landing_required": True,
                "security_notice": "Store this token securely with 0600 permissions. It will not be shown again.",
            })
        return _teaching_error(
            "CODE_ALREADY_USED",
            "Enrollment code is already used (单次码, 已消费)."
            + (f" Landed at {record.get('landed_at')}." if record.get("landed_at")
               else f" Landing grace expired at {record.get('grace_until')} (token was minted but the workstation never landed it)."),
            "Ask the advisor for a fresh code (lybra_enroll_code_dry_run/confirm); "
            "this one cannot be reused.",
        )

    # Generate token for the bound role
    role = record["role"]
    instance = record.get("instance")

    # Mint a new token (same logic as service_mode._role_token_entry)
    token = secrets.token_urlsafe(32)
    from tools.aipos_cli.service_mode import secret_fingerprint, ROLE_SPECS
    from tools.aipos_cli.custom_roles import resolve_role_to_class

    # Resolve role to class (handles custom roles)
    role_class = resolve_role_to_class(role, root)
    if not role_class:
        return _teaching_error(
            "UNKNOWN_ROLE",
            f"Unknown role: {role}. Role must be a built-in or registered custom role.",
            "The role was removed after the code was issued. Ask the advisor to re-issue "
            "(lybra_enroll_code_dry_run/confirm) with a valid role.",
        )

    # Find the role spec
    spec = None
    for s in ROLE_SPECS:
        if s["role"] == role_class:
            spec = s
            break
    if not spec:
        return _error_result(f"Role class '{role_class}' not found in ROLE_SPECS")

    # Build token entry
    token_entry = {
        "role": role,
        "token": token,
        "token_ref": f"svc-{role}",
        "scopes": list(spec["scopes"]),
        "fingerprint": secret_fingerprint(token),
    }
    if role_class != role:  # Custom role
        token_entry["role_class"] = role_class
    if instance:
        token_entry["agent_instance"] = instance

    # AIPOS-F25 大项A: 凭据项目域推导 — projects 从 governance_root 推导(自包含码内嵌)
    # 自包含码携带 governance_root → 读 project.json#project → projects=[project]
    # 缺省回落 workspace (记录存储位置) → 同样读 project.json。
    # 推导失败(无 project.json / 无 project 字段) → projects=[] (不静默回落 lybra, 调用方自行推断)。
    # AIPOS-F31 热修: project.json 的规范键是 "project"(write_project_json 单源),
    # F25 起读 "name" 键 — 真实项目(如 chris-huibojin)全数 project.json 都用 "project" 键,
    # 导致铸出的凭据 projects=[] + projects_enforced=False(预演五号实锤)。
    # AIPOS-F50-fix1: governance_root 为空字符串时禁回落 root —— root 是门自身工作区(lybra),
    # 不是治理根。空 governance_root 应触发推导失败 (projects=[], projects_enforced=False)。
    # AIPOS-F52: CLI 传完整自包含码(不提取内层 code),门侧正常解码获取 governance_root。
    if sc is not None and sc.get("governance_root"):
        governance_root = sc["governance_root"]
    else:
        # 旧码(无自包含结构)或 governance_root 为空 → 回落 workspace (记录存储位置)
        # 注意: 仅当 sc 为 None 时才回落, 空 governance_root 不回落
        if sc is None:
            governance_root = str(root)  # 旧码兼容: 用记录存储位置
        else:
            governance_root = ""  # 空 governance_root → 触发推导失败
    
    from tools.aipos_cli.workspace_config import read_project_json
    try:
        project_data = read_project_json(governance_root)
        project_name = str(project_data.get("project") or project_data.get("name") or "").strip()
        if project_name:
            token_entry["projects"] = [project_name]
            token_entry["projects_enforced"] = True
        else:
            # project.json 存在但无 project/name → projects=[] (禁静默回落)
            token_entry["projects"] = []
            token_entry["projects_enforced"] = False
    except Exception:
        # project.json 不存在或读取失败 → projects=[] (禁静默回落 lybra)
        token_entry["projects"] = []
        token_entry["projects_enforced"] = False

    # AIPOS-F31 热修: F28(05e556e) 在此使用了 http_sse._CURRENT_SERVER 却从未 import ——
    # NameError 每次必炸(被下方 except 吞成 warning), token 从未登记进任何声明源,
    # _reload_token_registry 也从未执行 → 新铸 token 是门侧孤魂 → enroll --verify 401 →
    # R6S 回滚把 tokens[] 清空(2026-08-23 预演四/五实锤: 骨架齐 + tokens:[] 空)。
    from tools.mcp_server import http_sse as _http_sse
    from tools.aipos_cli.enroll_client import (
        load_or_create_connection_json,
        upsert_token_entry,
        write_connection_json,
        ensure_lybra_dir,
    )
    import sys
    print(f"[enroll_exchange] AIPOS-F28: Registering token to gate declaration source", file=sys.stderr)
    try:
        # 获取 gate 声明源(启动时扫描的 connection.json)
        # AIPOS-F31: 用本地导入别名(上方已 from tools.mcp_server import http_sse as _http_sse)
        server = _http_sse._CURRENT_SERVER
        if server is None:
            raise RuntimeError("Gate server instance not available (_CURRENT_SERVER is None)")
        
        registry_mode = getattr(server.lybra_config, "service_registry_mode", None)
        registry_source = getattr(server.lybra_config, "service_registry_source", None)
        
        print(f"[enroll_exchange] registry_mode={registry_mode}, source={registry_source}", file=sys.stderr)
        
        if registry_mode == "connection" and registry_source:
            # 单文件模式: 直接写入声明源 connection.json
            from pathlib import Path
            import json
            conn_path = Path(registry_source).expanduser().resolve()
            print(f"[enroll_exchange] Writing to connection mode source: {conn_path}", file=sys.stderr)
            
            # 读取现有数据
            if conn_path.exists():
                connection_data = json.loads(conn_path.read_text(encoding="utf-8"))
            else:
                connection_data = {"tokens": []}
            
            # 更新 token
            rotated = upsert_token_entry(connection_data, token_entry)
            
            # AIPOS-R6S 大项C③: 同角色多 token 收敛(移除 test.* 陈旧 token)
            from tools.aipos_cli.enroll_client import converge_role_tokens
            removed_instances, converged = converge_role_tokens(connection_data, role)
            if converged:
                print(f"[enroll_exchange] Converged same-role tokens (removed test.*: {removed_instances})", file=sys.stderr)
            
            # 写回文件
            conn_path.write_text(json.dumps(connection_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[enroll_exchange] Token written to declaration source: {conn_path} (rotated={rotated})", file=sys.stderr)
            
        elif registry_mode == "home_root" and registry_source:
            # home 模式: 登记写入码内治理根工作区(<home_root>/<project> 项目工作区)
            # AIPOS-F31 热修: F28B(8e4ca88) 把落点映射成 home_root/"2_projects"/<project_name> ——
            # 双层嵌套错路径(项目是 home_root 的直接子目录, 见 _project_candidates:
            # 子目录名即项目名, 不存在 2_projects 中间层), 写进去注册表永远扫不到。
            # 正确落点: governance_root 本身就是 <home_root>/<project> 项目工作区 ——
            #   ① 治理根是 home_root 直接子目录 → 写该治理根工作区(加载面按项目归属 projects);
            #   ② 否则 → 写 home 级 .lybra/connection.json(加载面也读, 默认 projects=["*"])。
            from pathlib import Path
            import json
            
            home_root = Path(registry_source).expanduser().resolve()
            project_root = home_root  # 默认 home 级注册表
            if governance_root:
                gov_path = Path(governance_root).expanduser().resolve()
                if gov_path.parent == home_root:
                    project_root = gov_path  # 治理根即项目工作区, 直写
                    print(f"[enroll_exchange] Target project workspace: {project_root}", file=sys.stderr)
            
            lybra_dir = ensure_lybra_dir(project_root)
            print(f"[enroll_exchange] Writing to home_root mode registry: {lybra_dir}/connection.json", file=sys.stderr)
            
            connection_data = load_or_create_connection_json(lybra_dir, gate_url=None)
            rotated = upsert_token_entry(connection_data, token_entry)
            
            from tools.aipos_cli.enroll_client import converge_role_tokens
            removed_instances, converged = converge_role_tokens(connection_data, role)
            if converged:
                print(f"[enroll_exchange] Converged same-role tokens (removed test.*: {removed_instances})", file=sys.stderr)
            
            write_connection_json(lybra_dir, connection_data)
            print(f"[enroll_exchange] Token written to {lybra_dir}/connection.json (rotated={rotated})", file=sys.stderr)
        else:
            # 未知模式或缺少配置:回退到旧行为(写 root,但打警告)
            print(f"[enroll_exchange] WARNING: Unknown registry mode or missing source, falling back to root", file=sys.stderr)
            lybra_dir = ensure_lybra_dir(root)
            connection_data = load_or_create_connection_json(lybra_dir, gate_url=None)
            rotated = upsert_token_entry(connection_data, token_entry)
            from tools.aipos_cli.enroll_client import converge_role_tokens
            removed_instances, converged = converge_role_tokens(connection_data, role)
            if converged:
                print(f"[enroll_exchange] Converged same-role tokens (removed test.*: {removed_instances})", file=sys.stderr)
            write_connection_json(lybra_dir, connection_data)
            print(f"[enroll_exchange] Token written to fallback {lybra_dir}/connection.json (rotated={rotated})", file=sys.stderr)

        # 热加载: 通知当前 gate 进程重载 token registry
        print(f"[enroll_exchange] Calling _reload_token_registry()", file=sys.stderr)
        _reload_token_registry()
        print(f"[enroll_exchange] _reload_token_registry() returned", file=sys.stderr)
    except Exception as exc:
        # 注册失败不阻断 exchange(客户端已有 token),但记录警告
        import logging
        import traceback
        logging.warning(f"AIPOS-F28: Failed to register token to gate declaration source: {exc}")
        print(f"[enroll_exchange] ERROR in token registration: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        rotated = False

    # F23 验收⑦: 标记 used 时携带铸出的 token_entry + grace 窗口(落盘前中断 → 同码免费重试)
    try:
        used_record = mark_enrollment_used(root, code, token_entry=token_entry)
    except ValueError as exc:
        return _teaching_error(
            "CODE_ALREADY_USED",
            str(exc),
            "Ask the advisor for a fresh code (lybra_enroll_code_dry_run/confirm).",
        )

    return _tool_result({
        "ok": True,
        "operation": "roles_enroll_exchange",
        "token_entry": token_entry,
        "rotated": rotated,
        "landing_required": True,
        "grace_until": used_record.get("grace_until"),
        "landing_instruction": (
            "落盘 .lybra/ 成功后调 lybra_roles_enroll_land {\"code\": \"<同码>\"} 关闭 grace 窗口; "
            "落盘失败可原样重试(窗口内同码返回同一 token)。"
        ),
        "security_notice": "Store this token securely with 0600 permissions. It will not be shown again.",
    })


def lybra_roles_enroll_land(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F23 验收⑦/⑧: workstation confirms it landed .lybra/ config.

    PUBLIC at operation level (the code itself is the auth — same as exchange).
    Marks the enrollment landed: closes the grace window; the code is fully consumed.
    Idempotent: landing twice succeeds (retry=True).
    """
    from tools.aipos_cli.enrollment import decode_self_contained_code, land_enrollment
    args = arguments or {}
    raw_code = str(args.get("code") or "").strip()
    if not raw_code:
        return _teaching_error(
            "MISSING_CODE",
            "Missing required parameter: code.",
            "Pass the SAME enrollment code that was exchanged. Example: {\"code\": \"LYBRAENROLL1.<base64>\"}",
            example_args={"code": "LYBRAENROLL1.<base64>"},
        )
    code = raw_code
    sc = decode_self_contained_code(raw_code)
    if sc is not None:
        code = sc["code"]
    root = _repo_root()
    detail = str(args.get("landed_detail") or "").strip()
    try:
        record = land_enrollment(root, code, landed_detail=detail)
    except ValueError as exc:
        msg = str(exc)
        if "not found" in msg:
            return _teaching_error(
                "CODE_NOT_FOUND",
                msg,
                "Use the exact code that was exchanged on this gate.",
            )
        return _teaching_error(
            "LAND_ORDER_VIOLATION",
            msg,
            "Call lybra_roles_enroll_exchange first, land after the workstation .lybra/ write succeeds.",
        )
    return _tool_result({
        "ok": True,
        "operation": "roles_enroll_land",
        "code_id": record.get("code_id"),
        "landed_at": record.get("landed_at"),
        "retry": bool(record.get("retry")),
        "note": "码已彻底消费(单次); 工位上岗完成 — 接着 /lybra sync 然后 /reload",
    })


def lybra_roles_enroll_revoke(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-362: revoke an enrollment code. Idempotent.

    Owner-gated: requires owner_authorization_ref.
    """
    from tools.aipos_cli.enrollment import revoke_enrollment_code
    args = arguments or {}
    code_id = str(args.get("code_id") or "").strip()
    owner_authorization_ref = str(args.get("owner_authorization_ref") or "").strip() or None
    reason = str(args.get("reason") or "").strip()
    if not code_id:
        return _error_result("Missing required parameter: code_id")
    if not owner_authorization_ref:
        return _error_result(
            "Missing required parameter: owner_authorization_ref. "
            "Enrollment code revocation is owner-gated (AIPOS-362 security model)."
        )
    root = _repo_root()
    try:
        revoked = revoke_enrollment_code(
            root,
            code_id,
            by=owner_authorization_ref,
            reason=reason or f"owner-authorization-ref: {owner_authorization_ref}",
        )
    except ValueError as exc:
        return _error_result(f"Enrollment code revocation failed: {exc}")
    return _tool_result({
        "ok": True,
        "operation": "roles_enroll_revoke",
        "revoked": revoked,
    })


def lybra_roles_enroll_list(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-362: list all enrollment codes (without showing the actual code values).

    Read-only, no owner-gating required.
    """
    from tools.aipos_cli.enrollment import list_enrollment_codes
    args = arguments or {}
    # AIPOS-F78B 件④c: 注册码只住在发码门的注册表(发码/兑换同根 _repo_root); CLI enroll-list 是本动词的薄壳, 口径唯一。
    # governance_root 入参 = 只列签给该治理根工位的码(记录在发码时登记 governance_root)。
    root = _repo_root()
    wanted = str(args.get("governance_root") or "").strip()
    try:
        codes = list_enrollment_codes(root, include_code=False)
    except (OSError, ValueError) as exc:
        return _error_result(f"Failed to list enrollment codes: {exc}")
    if wanted:
        wanted_resolved = str(Path(wanted).expanduser().resolve())
        codes = [c for c in codes if str(Path(str(c.get("governance_root") or "")).expanduser().resolve()) == wanted_resolved]
    return _tool_result({
        "ok": True,
        "operation": "roles_enroll_list",
        "registry_root": str(root),
        "governance_root_filter": wanted or None,
        "enrollments": codes,
    })


def lybra_roles_reload(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F21: hot-reload the gate's token registry from connection.json.

    Owner-gated (bearer role must be owner + owner_authorization_ref required).
    Called by `lybra roles rotate` right after the new tokens land on disk,
    authenticated with the PRE-rotation owner token (still valid until this
    reload takes effect). Response carries the reloaded registry view as
    non-secret fingerprints ONLY — raw tokens never appear in any response.
    """
    args = arguments or {}
    owner_authorization_ref = str(args.get("owner_authorization_ref") or "").strip() or None
    if not owner_authorization_ref:
        return _error_result(
            "Missing required parameter: owner_authorization_ref. "
            "Token registry reload is owner-gated (AIPOS-F21)."
        )
    cap = _capability_token()
    if str(cap.get("role") or "") != "owner":
        return _teaching_error(
            "SCOPE_DENIED",
            f"Token registry reload requires the owner role; this bearer's role is '{cap.get('role') or 'unknown'}'.",
            "Re-run with a bearer token whose role is 'owner' (e.g., the pre-rotation owner token "
            "that `lybra roles rotate` uses internally).",
            doc_ref="AIPOS-F21 roles rotate two-phase rotation",
        )
    _reload_token_registry()
    reloaded_at = iso_z()
    from tools.mcp_server import http_sse
    entries: list[dict[str, Any]] = []
    server = http_sse._CURRENT_SERVER
    if server is not None and getattr(server.lybra_config, "service_role_registry", None):
        for entry in server.lybra_config.service_role_registry.values():
            if isinstance(entry, dict):
                entries.append({
                    "role": str(entry.get("role") or ""),
                    "instance": entry.get("agent_instance"),
                    "fingerprint": str(entry.get("fingerprint") or ""),
                })
    entries.sort(key=lambda item: (item["role"], item["instance"] or ""))
    return _tool_result({
        "ok": True,
        "operation": "roles_reload",
        "reloaded_at": reloaded_at,
        "token_count": len(entries),
        "registry_view": entries,
        "security_notice": "Fingerprints only; raw tokens never appear in responses.",
    })


TOOL_HANDLERS: dict[str, Callable[[dict[str, Any] | None], dict[str, Any]]] = {
    "lybra_queue_list": lybra_queue_list,
    "lybra_project_status": lybra_project_status,
    "lybra_gate_version": lybra_gate_version,
    "lybra_distribution_manifest": lybra_distribution_manifest,
    "lybra_distribution_fetch": lybra_distribution_fetch,
    "lybra_task_preview": lybra_task_preview,
    "lybra_return_content": lybra_return_content,
    "lybra_validate": lybra_validate,
    "lybra_context_pack_build": lybra_context_pack_build,
    "lybra_intake_submit_dry_run": lybra_intake_submit_dry_run,
    "lybra_intake_submit_confirm": lybra_intake_submit_confirm,
    "lybra_owner_decision_record_dry_run": lybra_owner_decision_record_dry_run,
    "lybra_owner_decision_record_confirm": lybra_owner_decision_record_confirm,
    "lybra_draft_publish_dry_run": lybra_draft_publish_dry_run,
    "lybra_draft_publish_confirm": lybra_draft_publish_confirm,
    "lybra_draft_submit_dry_run": lybra_draft_submit_dry_run,
    "lybra_draft_submit_confirm": lybra_draft_submit_confirm,
    "lybra_queue_claim_dry_run": lybra_queue_claim_dry_run,
    "lybra_queue_claim_confirm": lybra_queue_claim_confirm,
    "lybra_queue_adopt_dry_run": lybra_queue_adopt_dry_run,
    "lybra_queue_return_dry_run": lybra_queue_return_dry_run,
    "lybra_queue_return_confirm": lybra_queue_return_confirm,
    "lybra_audit_dispatch_dry_run": lybra_audit_dispatch_dry_run,
    "lybra_audit_dispatch_confirm": lybra_audit_dispatch_confirm,
    "lybra_audit_verdict_dry_run": lybra_audit_verdict_dry_run,
    "lybra_audit_verdict_confirm": lybra_audit_verdict_confirm,
    "lybra_queue_rework_dry_run": lybra_queue_rework_dry_run,
    "lybra_queue_rework_confirm": lybra_queue_rework_confirm,
    "lybra_bench_audit_submit_dry_run": lybra_bench_audit_submit_dry_run,
    "lybra_bench_audit_confirm": lybra_bench_audit_confirm,
    "lybra_queue_close_dry_run": lybra_queue_close_dry_run,
    "lybra_queue_close_confirm": lybra_queue_close_confirm,
    "lybra_converge_r_cards": lybra_converge_r_cards,
    "lybra_mark_concluded": lybra_mark_concluded,
    "lybra_queue_withdraw_dry_run": lybra_queue_withdraw_dry_run,
    "lybra_queue_withdraw_confirm": lybra_queue_withdraw_confirm,
    "lybra_queue_amend_dry_run": lybra_queue_amend_dry_run,
    "lybra_queue_amend_confirm": lybra_queue_amend_confirm,
    "lybra_task_progress": lybra_task_progress,
    "lybra_gate_guidance": lybra_gate_guidance,
    "lybra_naming_profile_get": lybra_naming_profile_get,
    "lybra_naming_profile_set": lybra_naming_profile_set,
    "lybra_roles_register": lybra_roles_register,
    "lybra_roles_remove": lybra_roles_remove,
    "lybra_roles_enroll_code": lybra_roles_enroll_code,
    "lybra_roles_enroll_exchange": lybra_roles_enroll_exchange,
    "lybra_roles_enroll_land": lybra_roles_enroll_land,
    "lybra_enroll_code_dry_run": lybra_enroll_code_dry_run,
    "lybra_enroll_code_confirm": lybra_enroll_code_confirm,
    "lybra_owner_delegation_issue_dry_run": lybra_owner_delegation_issue_dry_run,
    "lybra_owner_delegation_issue_confirm": lybra_owner_delegation_issue_confirm,
    "lybra_owner_challenge_confirm_dry_run": lybra_owner_challenge_confirm_dry_run,
    "lybra_owner_challenge_confirm_confirm": lybra_owner_challenge_confirm_confirm,
    "lybra_owner_delegation_rebind_dry_run": lybra_owner_delegation_rebind_dry_run,
    "lybra_owner_delegation_rebind_confirm": lybra_owner_delegation_rebind_confirm,
    "lybra_roles_enroll_revoke": lybra_roles_enroll_revoke,
    "lybra_roles_enroll_list": lybra_roles_enroll_list,
    "lybra_roles_reload": lybra_roles_reload,
}


READ_TOOL_DESCRIPTORS: list[dict[str, Any]] = [
    {
        "name": "lybra_queue_list",
        "description": "List Lybra task queue state using existing read-only backend semantics.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}, "request_id": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_project_status",
        "description": "The gate's own read-only project view: resolved home_root, active project (or resolution error), and established projects.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_gate_version",
        "description": "AIPOS-369: Report the gate's runtime version (git commit, VERSION file). Returns the actual deployed snapshot commit, used by lybra-deploy to verify deployment took effect.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_distribution_manifest",
        "description": "AIPOS-C4B: Return the distribution manifest for the caller's role (file list + sha256 hashes + source commit per distributable). Worker-side `lybra sync` compares local _distributed against this and pulls only diffs. Passive, read-only, role-scoped.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_distribution_fetch",
        "description": "AIPOS-C4B: Return base64 file content for requested distribution files (by distribution_id + paths). Paths are validated against the role manifest; traversal/out-of-manifest paths are rejected. Worker-initiated pull only, zero push.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "distribution_id": {"type": "string", "description": "Distribution entry id (e.g. executor-loop-extension)"},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "File paths relative to the distribution source"},
            },
            "required": ["distribution_id", "paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_task_preview",
        "description": "Build a read-only task session preview for one task by task_id or path. Set include_body=true to receive the task card body markdown (requires queue_claim scope).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "path": {"type": "string"},
                "actor": {"type": "string"},
                "include_body": {"type": "boolean", "description": "When true, include body_markdown field with the task card body content. Requires queue_claim scope. Default false."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_return_content",
        "description": (
            "AIPOS-320: read-only tool that returns the RETURN.md body for a returned task card. "
            "Used by auditors for cross-machine evidence retrieval. "
            "Requires queue_claim scope. Returns error (not silent empty) when no RETURN.md exists for the task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "The task_id to read RETURN.md for. Path is strictly confined to the declared Return location <project.json paths.return_root>/<task_id>/."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_validate",
        "description": "Run Lybra validation using existing read-only backend semantics.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_context_pack_build",
        "description": "Build a read-only Context Pack preview by task_id, path, or orchestration_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "path": {"type": "string"},
                "orchestration_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_gate_guidance",
        "description": (
            "AIPOS-330 S3: Read-only gate guidance. Given a task_id and role, the gate answers: "
            "which verb/command comes next, who should act, and whether the role's scope is sufficient. "
            "AIPOS-F101: the answer is the single derivation core (next_resolver.derive_next_step, same as `lybra next`); "
            "the scope is read from verbs.schema. "
            "This replaces hand-written kickoff instructions: kickoff says 'ask the gate', gate answers with facts. "
            "Gate provides facts only — it does not execute, does not decide whether the agent should act."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to get guidance for."},
                "role": {"type": "string", "description": "Role requesting guidance (executor/auditor/advisor)."},
            },
            "required": ["task_id", "role"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_naming_profile_get",
        "description": (
            "AIPOS-350 S2: read the naming profile (alias layer) for the active workspace. "
            "Returns prefix_mapping (role->prefix), project_segment (+aliases), host_segment (+aliases), "
            "and pre-generated canonical names for all known roles. Read-only; no special scope required."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


WRITE_TOOL_DESCRIPTORS: list[dict[str, Any]] = [
    {
        "name": "lybra_draft_publish_dry_run",
        "description": (
            "When to use: create a controlled-execute preview for publishing a reviewed draft into the pending queue through the gated, accountable publish surface (the channel for TUI / AI-authored drafts). "
            "Prerequisites: this MCP connection must have a capability_token with draft_publish scope; path must point to a draft under 5_tasks/drafts/; this tool writes nothing. "
            "Return structure: a controlled-execute envelope with verdict, planned_writes (pending task + publish record), dry_run_token, dry_run_snapshot_hash, and dry_run_expires_at. Confirm requires the Owner-only owner_confirm scope."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "actor": {"type": "string"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_draft_publish_confirm",
        "description": (
            "When to use: confirm a gated draft_publish dry-run, writing the pending task and a publish record that attributes the confirming Owner (confirmer_role/token_ref/fingerprint), closing F-c4. "
            "Prerequisites: capability_token with BOTH draft_publish AND owner_confirm scope (a publisher-only token is SCOPE_DENIED — the publish confirmer is provably the Owner); dry_run_token from lybra_draft_publish_dry_run; owner_confirmation_token: OWNER_CONFIRMED. "
            "Return structure: a controlled-execute envelope with performed_writes and the publish record reference."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
                "actor": {"type": "string"},
            },
            "required": ["dry_run_token", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_draft_submit_dry_run",
        "description": (
            "When to use: create a controlled-execute preview for submitting a NEW task-card DRAFT into 5_tasks/drafts/ (the planner's proposal zone). This does NOT put anything into truth. "
            "Prerequisites: this MCP connection must have a capability_token with draft_submit scope (the planner role); pass frontmatter (task-card fields incl. task_id/title) and optional body; you pass NO file path — the target is DRAFTS_DIR / draft_slug(task_id).md, regex-locked so a draft can never land outside drafts/. "
            "Return structure: a controlled-execute envelope with verdict, planned_writes, rendered_markdown, and dry_run_token. Confirm does NOT require owner_confirm (a draft is a proposal). Landing the draft into the queue is a separate Owner-gated draft_publish."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "frontmatter": {"type": "object"},
                "body": {"type": "string"},
                "actor": {"type": "string"},
            },
            "required": ["frontmatter"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_draft_submit_confirm",
        "description": (
            "When to use: confirm a lybra_draft_submit_dry_run, writing the task-card draft into 5_tasks/drafts/. "
            "Prerequisites: capability_token with draft_submit scope; dry_run_token from lybra_draft_submit_dry_run. owner_confirm is NOT required (a draft is a proposal, not truth — the Owner gate is at publish). "
            "Return structure: a controlled-execute envelope with performed_writes (the draft file under 5_tasks/drafts/)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
            },
            "required": ["dry_run_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_intake_submit_dry_run",
        "description": (
            "When to use: create a controlled execute preview for normalized external intake that should become an Owner-reviewed draft. "
            "Prerequisites: this MCP connection must have a capability_token with intake_submit scope; source_tag must match an approved external intake source from external_intake_registry.md; client_tag must map to an existing project; project-scoped capability tokens are enforced (PROJECT_SCOPE_DENIED when the active project is not in the token's projects); this tool does not publish or execute work. "
            "Return structure: a controlled execute envelope with verdict, planned_writes, dry_run_token, dry_run_snapshot_hash, dry_run_created_at, dry_run_expires_at, and rendered draft content. "
            "Next-step hint: pass dry_run_token to lybra_intake_submit_confirm; the resulting draft waits for Owner publish and no agent takes automatic follow-up action."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actor": {"type": "string"},
                "source_tag": {"type": "string"},
                "client_tag": {"type": "string"},
                "external_ref": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "submitted_at": {"type": "string"},
                "submitter_ref": {"type": "string"},
                "capability_scope": {"type": "object"},
                "priority_hint": {"type": "string"},
                "requested_due_date": {"type": "string"},
                "source_thread_ref": {"type": "string"},
                "owner_approval_evidence": {"type": "string"},
            },
            "required": [
                "source_tag",
                "client_tag",
                "external_ref",
                "title",
                "body",
                "submitted_at",
                "submitter_ref",
                "capability_scope",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_intake_submit_confirm",
        "description": (
            "When to use: confirm a prior lybra_intake_submit_dry_run after reviewing its planned_writes and rendered draft. "
            "Prerequisites: this MCP connection must have a capability_token with intake_submit scope; dry_run_token is required and must come from the immediately preceding dry-run flow; the dry-run token must be unexpired and its snapshot must still match. "
            "Return structure: a controlled execute result with performed_writes when the external intake draft is written, or a structured teaching error with error_code, message, suggested_next_action, and doc_ref. "
            "Next-step hint: confirm only writes a draft under 5_tasks/drafts/external_intake; the draft waits for Owner publish and no agent takes automatic follow-up action."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
            },
            "required": ["dry_run_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_decision_record_dry_run",
        "description": (
            "When to use: create a controlled execute preview for either (a) recording a scoped Owner decision with out-of-band approval evidence, or (b) AIPOS-250 arming a PreAuthorized autonomy envelope by passing an autonomy_policy block. "
            "Prerequisites: this MCP connection must have a capability_token with owner_decision_record scope (Owner-only). For the general decision path, owner_approval_evidence (aligned with applies_to) + capability_scope (including owner_decision_record) are required. For the autonomy_policy ENVELOPE path, pass ONLY decision_id + autonomy_policy (agent_or_role, active_from, expires_at, max_tasks, task_selector; optional launch_harnesses = AIPOS-F95 harness launch grant, default [] = manual /go only) — owner_approval_evidence / applies_to / approval_scope / capability_scope are NOT required and are auto-derived, because the approval is the in-band harness owner_confirm at confirm time, not an out-of-band artifact. This tool does not publish, mutate queues, or execute follow-up work. "
            "Return structure: a controlled execute envelope with verdict, planned_writes, dry_run_token, dry_run_snapshot_hash, autonomy_policy_grant (true on the envelope path), and rendered Owner decision record content. "
            "Next-step hint: pass dry_run_token to lybra_owner_decision_record_confirm (envelope path additionally requires owner_confirm + owner_confirmation_token OWNER_CONFIRMED); confirm writes a records artifact under 5_tasks/records/owner_decisions (+ the policy artifact under 5_tasks/policies on the envelope path) and no agent takes automatic follow-up action."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actor": {"type": "string"},
                "decision_id": {"type": "string"},
                "decision_type": {"type": "string"},
                "decision_status": {"type": "string"},
                "decided_at": {"type": "string"},
                "decided_by_ref": {"type": "string"},
                "captured_by": {"type": "string"},
                "capture_surface": {"type": "string"},
                "decision_summary": {"type": "string"},
                "decision_rationale": {"type": "string"},
                "applies_to": {"type": "object"},
                "approval_scope": {"type": "object"},
                "owner_approval_evidence": {"type": "object"},
                "refs": {"type": "array", "items": {"type": "string"}},
                "capability_scope": {"type": "object"},
                # AIPOS-250: the envelope-arming block. Present => the writer takes the relaxed grant
                # path (evidence/applies_to/capability_scope auto-derived). Absent => full AIPOS-110
                # decision schema, whose remaining fields the WRITER enforces conditionally (not the
                # schema): only decision_id is unconditionally required here, so the envelope path is
                # reachable through a schema-validating MCP client (which would otherwise strip an
                # undeclared autonomy_policy and force the evidence fields — the O3 defect).
                "autonomy_policy": {"type": "object"},
                # AIPOS-F224: 项目常设授权块(签发 / 扩大 / 撤销; 构造与校验唯一 autonomy_policy.build_authorization_decision, 决策记录仍由
                # 既有 writer 渲染, 另落授权修订; 确认同签信封要 Owner-only owner_confirm)
                "project_authorization": {"type": "object"},
                "branch_initialization": {"type": "object"},
                # AIPOS-F78B 件④b / AIPOS-F92 件①: 目标项目治理根(按凭据 projects 校验; CLI envelope mint --confirm 必传)
                "workspace_root": {"type": "string"},
            },
            "required": ["decision_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_decision_record_confirm",
        "description": (
            "When to use: confirm a prior lybra_owner_decision_record_dry_run after reviewing its planned_writes and rendered Owner decision record. "
            "Prerequisites: this MCP connection must have a capability_token with owner_decision_record scope; dry_run_token is required and must come from the immediately preceding dry-run flow; the dry-run token must be unexpired and its snapshot must still match. "
            "Return structure: a controlled execute result with performed_writes when the Owner decision record is written, or a structured teaching error with error_code, message, suggested_next_action, and doc_ref. "
            "Next-step hint: confirm only writes a record under 5_tasks/records/owner_decisions; it does not publish drafts, mutate queues, append orchestration events, or continue runtime execution."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
                "workspace_root": {"type": "string"},
            },
            "required": ["dry_run_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_claim_dry_run",
        "description": (
            "When to use: claim one pending task for one concrete agent instance. autonomy_mode Supervised returns a dry-run preview requiring Owner per-task confirm; autonomy_mode PreAuthorized asks the gate to check owner_policy_ref against Owner-signed autonomy envelopes and, ONLY on a strict structural match, auto-release the claim in one step (no confirm) — any miss/expiry/count-bound falls back to a Supervised preview. "
            "Prerequisites: this MCP connection must have a capability_token with queue_claim scope; actor must equal the resolved canonical agent_instance in this first slice; owner_policy_ref is required (for PreAuthorized it must name an active envelope policy_id). Optional actual_model / reported_tokens are agent-reported capability-ledger fields (recorded, never verified). "
            "Return structure: a controlled execute envelope with verdict, autonomy_mode (Supervised | PreAuthorized), owner_policy_ref, canonical_agent_instance, lease_status proposed; Supervised additionally returns dry_run_token + owner_confirmation_required, PreAuthorized returns performed_moves for the auto-released claim. "
            "Next-step hint: for Supervised, present the preview to Owner then confirm via lybra_queue_claim_confirm with OWNER_CONFIRMED; for PreAuthorized the claim is already landed and attributed to the policy — do NOT call confirm."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "task_id": {"type": "string"},
                "task_path": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "autonomy_mode": {"type": "string", "enum": ["Supervised", "PreAuthorized"]},
                "owner_policy_ref": {"type": "string"},
                "runtime_profile": {"type": "string"},
                "active_session_id": {"type": "string"},
                "context_bundle_ack": {"type": "string"},
                "with_records": {"type": "boolean"},
                "claim_reason": {"type": "string"},
                "actual_model": {"type": "string"},
                "reported_tokens": {"type": "integer"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["actor", "agent_instance", "autonomy_mode", "owner_policy_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_claim_confirm",
        "description": (
            "When to use: confirm a prior Supervised MCP queue-claim dry-run after Owner has reviewed the exact preview. "
            "Prerequisites: this MCP connection must have a capability_token with queue_claim scope; dry_run_token is required; owner_confirmation_token must be OWNER_CONFIRMED; actor, agent_instance, and owner_policy_ref must match the dry-run preview. "
            "Return structure: a controlled execute result with performed_moves for the pending-to-claimed queue move, canonical_agent_instance, owner_policy_ref, provenance minimums, and lease_status proposed. "
            "Next-step hint: confirm only claims the task; it does not launch a worker, renew a lease, dispatch audit, finalize, or execute follow-up work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "owner_policy_ref": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["dry_run_token", "actor", "agent_instance", "owner_policy_ref", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_adopt_dry_run",
        "description": (
            "When to use: adopt one in-flight legacy card (in claimed/, no gate-born claim record, not frozen) into the gate — "
            "mint its claim record (adopted_from=legacy_manual, bound to an existing branch and its tip), write the card's runtime fields, "
            "and build the card worktree on that branch (AIPOS-F123, claim verb family). "
            "Prerequisites: queue_claim scope; driver token; autonomy_mode PreAuthorized with owner_policy_ref naming an Owner-signed envelope covering the driver and this card "
            "(same matcher as claim); preview_only=true previews with zero writes. "
            "Return structure: controlled response with verdict, data.adoption, data.claim_record_path, data.worktree_path, preauthorized_release. "
            "Next-step hint: after adoption run `lybra loop --task-id <ID>`; refusals carry the declared exit (transitions nodes.N1.adoption.guards)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "branch": {"type": "string"},
                "actor": {"type": "string"},
                "autonomy_mode": {"type": "string", "enum": ["PreAuthorized"]},
                "owner_policy_ref": {"type": "string"},
                "preview_only": {"type": "boolean"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "branch", "actor", "owner_policy_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_return_dry_run",
        "description": (
            "When to use: create a Supervised MCP preview for returning completed executor work on one already claimed task. "
            "Prerequisites: this MCP connection must have a capability_token with queue_return scope; autonomy_mode must be Supervised; actor must equal the resolved canonical agent_instance in this first slice; owner_policy_ref is required; normalized non-secret executor evidence is required. "
            "Return structure: a controlled execute envelope with verdict, planned_writes, dry_run_token, dry_run_snapshot_hash, confirmation_preview, canonical_agent_instance, owner_policy_ref, executor_status completed, audit_readiness ready, and lease_status proposed. "
            "Next-step hint: present confirmation_preview to Owner, then pass dry_run_token to lybra_queue_return_confirm with owner_confirmation_token OWNER_CONFIRMED; this tool does not activate leases, dispatch audit, record audit PASS, or finalize."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "task_id": {"type": "string"},
                "task_path": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "autonomy_mode": {"type": "string", "enum": ["Supervised"]},
                "owner_policy_ref": {"type": "string"},
                "claim_id": {"type": "string"},
                "active_session_id": {"type": "string"},
                "result_summary": {"type": "string"},
                "artifact_refs": {"type": "array", "items": {"type": "string"}},
                "scratch_dir": {"type": "string"},
                "scratch_artifact_refs": {"type": "array", "items": {"type": "string"}},
                "completion_report_ref": {"type": "string"},
                "executor_status": {"type": "string", "enum": ["completed"]},
                "audit_readiness": {"type": "string", "enum": ["ready"]},
                "return_reason": {"type": "string"},
                "return_body": {"type": "string", "description": "AIPOS-320: optional RETURN.md body text. When provided, the gate writes it to the declared Return location <project.json paths.return_root>/<ID>/RETURN.md on confirm (no path escape)."},
                "actual_model": {"type": "string"},
                "reported_tokens": {"type": "integer"},
                "agent_runtime": {
                    "type": "object",
                    "description": "AIPOS-261: optional agent-REPORTED runtime bundle (capability ledger, never verified). {harness, model_self_reported, tokens_in, tokens_out}.",
                    "properties": {
                        "harness": {"type": "string"},
                        "model_self_reported": {"type": "string"},
                        "model": {"type": "string"},
                        "model_source": {"type": "string"},
                        "model_mismatch": {"type": "boolean"},
                        "tokens_in": {"type": "integer"},
                        "tokens_out": {"type": "integer"}
                    },
                    "additionalProperties": False
                },
                "owner_confirmation_token": {"type": "string", "description": "AIPOS-F51: optional waiver token for self-check exemption at dry_run stage. Set to OWNER_CONFIRMED to waive self-check failures (degrades to warnings). Must match the confirm-stage token."},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["actor", "agent_instance", "autonomy_mode", "owner_policy_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_return_confirm",
        "description": (
            "When to use: confirm a prior Supervised MCP queue-return dry-run after Owner has reviewed the exact confirmation_preview. "
            "Prerequisites: this MCP connection must have a capability_token with queue_return scope; dry_run_token is required; owner_confirmation_token must be OWNER_CONFIRMED; actor, agent_instance, and owner_policy_ref must match the dry-run preview. "
            "Return structure: a controlled execute result with performed_writes for the claimed task metadata update, canonical_agent_instance, owner_policy_ref, provenance minimums, executor_status completed, audit_readiness ready, and lease_status proposed. "
            "Next-step hint: confirm only marks executor completion plus audit readiness; it does not activate a lease, write records, dispatch audit, record audit PASS, or finalize."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "owner_policy_ref": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["dry_run_token", "actor", "agent_instance", "owner_policy_ref", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_audit_dispatch_dry_run",
        "description": (
            "When to use: create a Supervised MCP preview that dispatches one audit-ready returned task into one pending audit task for a distinct auditor. "
            "Prerequisites: this MCP connection must have a capability_token with audit_dispatch scope; autonomy_mode must be Supervised; actor must equal resolved canonical agent_instance; owner_policy_ref and audit_agent_instance are required. "
            "Return structure: a controlled execute envelope with planned source-task update, pending audit task creation, audit-dispatch record creation, dry_run_token, confirmation_preview, reviewed_executor_instance, and no lease activation. "
            "Next-step hint: present confirmation_preview to Owner, then pass dry_run_token to lybra_audit_dispatch_confirm with owner_confirmation_token OWNER_CONFIRMED; confirm does not claim the audit task, launch an auditor, record a verdict, finalize, or unblock accepted work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_task_id": {"type": "string"},
                "source_task_path": {"type": "string"},
                "task_id": {"type": "string"},
                "task_path": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "autonomy_mode": {"type": "string", "enum": ["Supervised"]},
                "owner_policy_ref": {"type": "string"},
                "audit_task_id": {"type": "string"},
                "audit_task_title": {"type": "string"},
                "audit_by": {"type": "string"},
                "audit_agent_instance": {"type": "string"},
                "dispatch_reason": {"type": "string"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["actor", "agent_instance", "autonomy_mode", "owner_policy_ref", "audit_task_id", "audit_agent_instance"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_audit_dispatch_confirm",
        "description": (
            "When to use: confirm a prior Supervised MCP audit-dispatch dry-run after Owner has reviewed the exact preview. "
            "Prerequisites: this MCP connection must have a capability_token with audit_dispatch scope; dry_run_token is required; owner_confirmation_token must be OWNER_CONFIRMED; actor, agent_instance, and owner_policy_ref must match the dry-run preview. "
            "Return structure: a controlled execute result with performed_writes for source task update, pending audit task creation, and audit-dispatch record creation. "
            "Next-step hint: confirm only creates an audit task and dispatch provenance; the auditor must claim it separately through lybra_queue_claim_dry_run/confirm."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "owner_policy_ref": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["dry_run_token", "actor", "agent_instance", "owner_policy_ref", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_audit_verdict_dry_run",
        "description": (
            "When to use: create a Supervised MCP preview for recording an independent audit verdict on a reviewed returned task. "
            "Prerequisites: this MCP connection must have a capability_token with audit_verdict scope; autonomy_mode must be Supervised; actor must equal resolved canonical agent_instance; the audit task must be claimed by this auditor and distinct from reviewed_executor_instance. "
            "Return structure: a controlled execute envelope with planned reviewed-task update, audit-task update, audit-verdict record creation, auditor session update, dry_run_token, confirmation_preview, and no finalize or accepted-work unblock. "
            "Next-step hint: present confirmation_preview to Owner, then pass dry_run_token to lybra_audit_verdict_confirm with owner_confirmation_token OWNER_CONFIRMED; PASS maps only to audit_pass."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "audit_task_id": {"type": "string"},
                "audit_task_path": {"type": "string"},
                "task_path": {"type": "string"},
                "reviewed_task_id": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "autonomy_mode": {"type": "string", "enum": ["Supervised"]},
                "owner_policy_ref": {"type": "string"},
                "audit_claim_id": {"type": "string"},
                "audit_session_id": {"type": "string"},
                "audit_dispatch_record_ref": {"type": "string"},
                "reviewed_return_record_ref": {"type": "string"},
                "verdict": {"type": "string", "enum": [Verdict.PASS, Verdict.PASS_WITH_NOTES, Verdict.FAIL, Verdict.BLOCK, Verdict.WARN, Verdict.NEEDS_OWNER]},
                "findings_summary": {"type": "string"},
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
                "recommended_next_action": {"type": "string"},
                "owner_waiver_ref": {"type": "string"},
                "agent_runtime": {
                    "type": "object",
                    "description": "AIPOS-265 FIX-1: optional agent-REPORTED runtime bundle for the auditor (capability ledger, never verified). Symmetric to the return half; populates the auditor's 档案 so its verdict-line popup shows a known profile. {harness, model_self_reported, tokens_in, tokens_out}.",
                    "properties": {
                        "harness": {"type": "string"},
                        "model_self_reported": {"type": "string"},
                        "model": {"type": "string"},
                        "model_source": {"type": "string"},
                        "model_mismatch": {"type": "boolean"},
                        "tokens_in": {"type": "integer"},
                        "tokens_out": {"type": "integer"}
                    },
                    "additionalProperties": False
                },
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["reviewed_task_id", "actor", "agent_instance", "autonomy_mode", "owner_policy_ref", "verdict"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_audit_verdict_confirm",
        "description": (
            "When to use: confirm a prior Supervised MCP audit-verdict dry-run after Owner has reviewed the exact preview. "
            "Prerequisites: this MCP connection must have a capability_token with audit_verdict scope; dry_run_token is required; owner_confirmation_token must be OWNER_CONFIRMED; actor, agent_instance, and owner_policy_ref must match the dry-run preview. "
            "Return structure: a controlled execute result with performed_writes for reviewed task audit status, audit task metadata, audit-verdict record, and auditor session event. "
            "Next-step hint: confirm only records the verdict; it does not finalize, unblock accepted work, activate a lease, or dispatch follow-up work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "dry_run_token": {"type": "string"},
                "actor": {"type": "string"},
                "agent_instance": {"type": "string"},
                "owner_policy_ref": {"type": "string"},
                "owner_confirmation_token": {"type": "string"},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["dry_run_token", "actor", "agent_instance", "owner_policy_ref", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_rework_dry_run",
        "description": (
            "AIPOS-F75 件②: Add rework round to claimed card — dry-run preview. "
            "对 claimed 卡追加返工轮次，受限 amend: 只允许修改 rework_rounds 字段，禁触其他区。"
            "轮次上限 2 轮，超限拒绝。每次追加留 amendment 记录。"
            "Requires: queue_rework scope (advisor only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID (must be in claimed state)."},
                "verdict_ref": {"type": "string", "description": "FAIL verdict record ID that triggered this rework."},
                "focus_items": {
                    "type": "array",
                    "description": "List of focus items (point-fix checklist).",
                    "items": {"type": "string"},
                },
                "acceptance_criteria": {"type": "string", "description": "Optional acceptance criteria for this rework round."},
                "actor": {"type": "string", "description": "Actor (advisor)."},
                "agent_instance": {"type": "string", "description": "Agent instance (advisor role)."},
                "owner_policy_ref": {"type": "string", "description": "Owner policy reference."},
                "workspace_root": {"type": "string", "description": "Explicit workspace root."},
            },
            "required": ["task_id", "verdict_ref", "focus_items", "actor", "agent_instance"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_rework_confirm",
        "description": (
            "AIPOS-F75 件②: Confirm adding rework round to claimed card. "
            "Requires dry_run_token from lybra_queue_rework_dry_run."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_queue_rework_dry_run."},
                "actor": {"type": "string", "description": "Confirming actor (advisor)."},
                "owner_confirmation_token": {"type": "string", "description": "Must be OWNER_CONFIRMED."},
                "workspace_root": {"type": "string", "description": "Explicit workspace root."},
            },
            "required": ["dry_run_token", "actor", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_bench_audit_submit_dry_run",
        "description": (
            "AIPOS-336: Submit bench audit conclusion (审结提交) for non-code tasks (deploy/config/content/research). "
            "Non-code tasks walk the bench audit path (304 D2 branch-1): executor produces evidence → "
            "verification station ring2 checklist (auto-checks) + ring3 Owner eye-verify → Owner confirm → close. "
            "This verb is the '审结提交' step: executor/advisor submits evidence + conclusion; gate runs ring2 "
            "auto-checks (data-driven from EVIDENCE_TYPES registry); record lands in workspace "
            "(`5_tasks/records/bench_audit/<task_id>/`). Requires bench_audit_submit scope (executor/advisor). "
            "Executor CAN dry_run but CANNOT self-confirm (acceptance #2). Confirmation is lybra_bench_audit_confirm "
            "(bench_audit_confirm scope: advisor/owner). Returns controlled_execute envelope with verdict, "
            "planned_writes, dry_run_token, checklist (ring2 results + ring3 human items), ring2_summary."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID being audited (bench path)."},
                "actor": {"type": "string", "description": "Actor identifier (executor or advisor)."},
                "evidence_type": {"type": "string", "description": "Evidence type id (deploy/config/content/research). Optional; inferred from task_mode if absent."},
                "task_mode": {"type": "string", "description": "Task mode (deploy/config/content/research). Used to infer evidence_type if not explicit."},
                "conclusion": {"type": "string", "description": "Conclusion: pass | pass_with_notes | fail | needs_human."},
                "evidence_refs": {
                    "type": "array",
                    "description": "List of evidence references: [{check_id, ref, note?}]. check_id matches ring2 checklist.",
                    "items": {"type": "object"},
                },
                "notes": {"type": "string", "description": "Optional notes (附注)."},
            },
            "required": ["task_id", "actor", "conclusion"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_bench_audit_confirm",
        "description": (
            "AIPOS-336: Confirm bench audit submission — execute the dry-run token. "
            "Requires bench_audit_confirm scope (advisor/owner). Executor does NOT hold this scope "
            "(acceptance #2: 执行体无法自行 confirm). This is the Owner/advisor gate that 审结 the bench "
            "submission after reviewing the ring2 checklist and performing ring3 eye-verify. "
            "The dry_run_token is produced by lybra_bench_audit_submit_dry_run. This verb re-validates "
            "the preview, then writes the bench audit record to the workspace. "
            "甲案家族: bench_audit_confirm 是审结提交(非 Owner 门); Owner 确认发生在验证台按键 "
            "(owner_verification_record), 不在动词层重复设门. Returns executed response with ok, "
            "performed_writes, checklist, ring2_summary."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_bench_audit_submit_dry_run."},
                "actor": {"type": "string", "description": "Confirming actor (advisor or owner)."},
            },
            "required": ["dry_run_token", "actor"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_close_dry_run",
        "description": (
            "When to use: preview closing a claimed task (claimed/ -> completed/) with closure evidence. "
            "AIPOS-283 gate close verb: the finalize settlement step that moves a returned task out of the claimed queue. "
            "Prerequisites: queue_close scope (executor/advisor); task_id of a claimed task; closure_evidence with at least one of: "
            "finalize_commit_hash, finalize_return_ref, owner_verification_ref. Task must have a return record. "
            "Return structure: dry-run preview with closure_id, closure_record_path, related_audit_task_refs. "
            "Does NOT require owner_confirm (executor callable)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "closure_evidence": {
                    "type": "object",
                    "description": "At least one of: finalize_commit_hash, finalize_return_ref, owner_verification_ref.",
                    "properties": {
                        "finalize_commit_hash": {"type": "string"},
                        "finalize_return_ref": {"type": "string"},
                        "owner_verification_ref": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "actor", "closure_evidence"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_close_confirm",
        "description": (
            "When to use: confirm closing a claimed task. Moves card claimed/ -> completed/ and writes closure record (append-only). "
            "Auto-closes audit-derived <ID>R cards if still claimed. "
            "Prerequisites: queue_close scope; same task_id, actor, closure_evidence as dry-run. "
            "Does NOT require owner_confirm (executor callable per AIPOS-283 S2)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "closure_evidence": {
                    "type": "object",
                    "description": "At least one of: finalize_commit_hash, finalize_return_ref, owner_verification_ref.",
                    "properties": {
                        "finalize_commit_hash": {"type": "string"},
                        "finalize_return_ref": {"type": "string"},
                        "owner_verification_ref": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "actor", "closure_evidence"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_converge_r_cards",
        "description": (
            "AIPOS-354 S2: batch convergence of existing R cards (audit-derived cards). "
            "Scans claimed/ and pending/ for audit cards whose reviewed task already has a verdict. "
            "Moves matching R cards to completed/ with closure metadata. Never deletes records. "
            "Use dry_run=true first to preview, then dry_run=false to execute."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actor": {"type": "string", "description": "Who is running the convergence (default: system)."},
                "dry_run": {"type": "boolean", "description": "Preview only (default: true)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_mark_concluded",
        "description": (
            "AIPOS-354 S3: explicit mark-concluded for report-style audits (bypass path). "
            "For scenarios where no formal verdict was landed via gate. "
            "Leaves a machine-readable closure marker so the card moves to completed/ "
            "without producing a断层 card. Requires task_id and at least one of report_path or conclusion_note. "
            "AIPOS-F209: accepts outcome (pass|block) like the CLI; cleans the card worktrees after concluding (trigger conclude)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to mark concluded."},
                "actor": {"type": "string", "description": "Who is marking this concluded."},
                "report_path": {"type": "string", "description": "Path to the audit report (evidence)."},
                "conclusion_note": {"type": "string", "description": "Free-text conclusion note."},
                # AIPOS-F209 件②: 值域读 card.schema dependency_gate.conclusion.outcomes(唯一声明; CLI argparse choices 同读)
                # AIPOS-F221 件②: enum = 结论值域 + 复核打回返工(唯一渲染 board_adapter.mark_concluded_outcome_choices, CLI choices 同读)
                "outcome": {"type": "string", "enum": list(mark_concluded_outcome_choices()),
                            "description": "Review conclusion pass | block (block = does not satisfy other cards' closure dependency); "
                                           "default pass with a hint. AIPOS-F221: rework = fast-lane review failed -> advisor review record + "
                                           "rework round (card stays claimed). Same write path as CLI `lybra mark-concluded --outcome`."},
                "focus_items": {"type": "array", "items": {"type": "string"},
                                "description": "AIPOS-F221: only with outcome rework (required) - rework points."},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"},
                                        "description": "AIPOS-F221: only with outcome rework (optional) - acceptance criteria."},
                "dry_run": {"type": "boolean", "description": "Preview only (default: true)."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_withdraw_dry_run",
        "description": (
            "AIPOS-315: dry-run preview for withdrawing a task from queue. "
            "Supports pending or claimed tasks. Moves to withdrawn/ state with reason. "
            "AIPOS-F234 in-transit protection (same judgement as confirm): refused while the card has a live loop run or a "
            "live launched executor / auditor process (run records + process start fingerprint, not session age); exits = "
            "lybra loop stop first, or ack_in_transit=true to accept losing in-flight work (recorded in withdrawal_reason). "
            "Orphan audit cards (business card withdrawn / superseded / completed) are exempt. "
            "Does NOT delete existing records (claims/returns/sessions preserved). "
            "Prerequisites: queue_withdraw scope, task_id, reason, actor."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "reason": {"type": "string", "description": "Why this task is being withdrawn."},
                "ack_in_transit": {"type": "boolean", "description": "AIPOS-F234: withdraw an in-transit card anyway, accepting loss of in-flight work (risk confirmation written into withdrawal_reason). Default false."},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "actor", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_withdraw_confirm",
        "description": (
            "AIPOS-315: confirm withdraw — execute the withdrawal (move card to withdrawn/). "
            "Re-validates all inputs and the in-transit check (same judgement as dry-run, AIPOS-F234) before executing. "
            "Does NOT require owner_confirm (advisor callable)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "reason": {"type": "string"},
                "ack_in_transit": {"type": "boolean", "description": "AIPOS-F234: withdraw an in-transit card anyway, accepting loss of in-flight work (risk confirmation written into withdrawal_reason). Default false."},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "actor", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_amend_dry_run",
        "description": (
            "AIPOS-315: dry-run preview for amending a pending task's frontmatter or body. "
            "Only works on pending (unclaimed) tasks. Claimed tasks cannot be amended (in-transit work protection). "
            "Writes amendment record (append-only) preserving original content. "
            "Prerequisites: queue_amend scope, task_id, amendments dict, amendment_reason, actor."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "actor": {"type": "string"},
                "amendments": {
                    "type": "object",
                    "description": "Dict with frontmatter fields to update or 'body' key for body changes.",
                    "additionalProperties": True,
                },
                "amendment_reason": {"type": "string", "description": "Why this amendment is needed."},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "actor", "amendments", "amendment_reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_queue_amend_confirm",
        "description": (
            "AIPOS-315: confirm amend — execute the amendment (update task + write amendment record). "
            "AIPOS-F157: requires dry_run_token from lybra_queue_amend_dry_run (same confirm-token contract as lybra_queue_rework_confirm): "
            "the gate replays the previewed amendment (re-validates pending state and schema, snapshot must match) and only then writes. "
            "Does NOT require owner_confirm scope (advisor callable for governance amendments); owner_confirmation_token = OWNER_CONFIRMED."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_queue_amend_dry_run."},
                "actor": {"type": "string", "description": "Confirming actor (same as the dry-run actor)."},
                "owner_confirmation_token": {"type": "string", "description": "Must be OWNER_CONFIRMED."},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["dry_run_token", "actor", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_task_progress",
        "description": (
            "AIPOS-323: agent self-reports task progress events (started/progress/completed/blocked). "
            "Agent pushes task facts to gate, which writes append-only records to 5_tasks/records/events/<task_id>/. "
            "Gate does NOT maintain online/offline state, does NOT judge timeouts, does NOT push to anyone. "
            "This is the 'agent opens mouth' direction (取代顾问观察式); gate只记录不判活、不心跳、不推送. "
            "跨机可用 (MCP HTTP). Frequency decided by agent; no gate-side timeout enforcement."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID being reported on."},
                "event_type": {"type": "string", "enum": get_enum_values("progress_status"), "description": "Event type (enums.schema progress_status)."},
                "actor": {"type": "string", "description": "Agent instance reporting this event."},
                "summary": {"type": "string", "description": "Optional free-text summary of progress."},
                "model_self_reported": {"type": "string", "description": "Optional self-reported model identifier."},
                "stage": {"type": "string", "description": "Optional stage marker (e.g., 'analysis', 'implementation')."},
                "reason": {"type": "string", "description": "Optional reason (e.g., for blocked events)."},
                "workspace_root": {"type": "string", "description": "AIPOS-F42: Explicit workspace root. Resolution order: explicit workspace_root → token project scope → error. Never silently fall back to gate's own workspace."},
            },
            "required": ["task_id", "event_type", "actor"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_naming_profile_set",
        "description": (
            "AIPOS-350 S2: modify the naming profile (alias layer) for the active workspace. "
            "Supports: set prefix for a role (prefix_role + prefix_value), set project_segment, "
            "set host_segment, add project/host segment aliases. All changes are append-only logged "
            "and take effect immediately. No code change needed to rename anything. "
            "Returns the updated naming profile and regenerated canonical names."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actor": {"type": "string", "description": "Who is making this change (for audit trail)."},
                "reason": {"type": "string", "description": "Why this naming change is needed."},
                "prefix_role": {"type": "string", "description": "Role name to set prefix for (e.g. 'planner')."},
                "prefix_value": {"type": "string", "description": "New prefix value (e.g. 'advisor')."},
                "project_segment": {"type": "string", "description": "New canonical project segment."},
                "project_segment_aliases": {"type": "array", "items": {"type": "string"}, "description": "Aliases for project segment."},
                "host_segment": {"type": "string", "description": "New canonical host segment."},
                "host_segment_aliases": {"type": "array", "items": {"type": "string"}, "description": "Aliases for host segment."},
                "add_project_alias": {"type": "string", "description": "Add a single project segment alias."},
                "add_host_alias": {"type": "string", "description": "Add a single host segment alias."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_register",
        "description": (
            "AIPOS-352F1: register a custom role in the workspace registry (project.json). "
            "A custom role maps a name to a built-in role class (e.g., 'kiwiaiops' → 'executor'). "
            "Owner-gated: requires owner_authorization_ref (AIPOS-346F2 audit trail). "
            "Registry carries ZERO scope fields (anti-privilege-escalation). "
            "Scopes are resolved from the built-in class at call time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Custom role name (lowercase, alphanumeric + hyphens, max 32 chars)."},
                "builtin_class": {"type": "string", "description": "Built-in role class to map to (e.g. executor, auditor)."},
                "class": {"type": "string", "description": "Alias for builtin_class."},
                "owner_authorization_ref": {"type": "string", "description": "AIPOS-346F2: reference to owner authorization for this registration."},
                "reason": {"type": "string", "description": "Reason for registering this custom role."},
            },
            "required": ["name", "owner_authorization_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_remove",
        "description": (
            "AIPOS-352F1: remove a custom role from the workspace registry (project.json). Idempotent. "
            "Owner-gated: requires owner_authorization_ref (AIPOS-346F2 audit trail). "
            "Appends an unregister entry to the custom roles log."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Custom role name to remove."},
                "owner_authorization_ref": {"type": "string", "description": "AIPOS-346F2: reference to owner authorization for this removal."},
                "reason": {"type": "string", "description": "Reason for removing this custom role."},
            },
            "required": ["name", "owner_authorization_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_enroll_code_dry_run",
        "description": (
            "AIPOS-F23: advisor-driven enrollment code issuance (preview). Issues a SELF-CONTAINED code "
            "(LYBRAENROLL1.<base64>) embedding gate_url/governance_root/zero-scope transport credential. "
            "Owner-gated: requires owner_authorization_ref. Same single issuance implementation as CLI "
            "`lybra roles enroll-code`. confirm returns paste_text = the product command the recipient runs: `"
            + _enroll_command_shape("<code>") + "`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "Role to bind (e.g., executor, auditor, or registered custom role)."},
                "instance": {"type": "string", "description": "Optional instance name to bind (<实例>, per the project naming profile); omit for any instance."},
                "ttl": {"type": "integer", "description": "Code TTL seconds (default 86400 = 24h; also bounds the embedded transport credential)."},
                "gate_url": {"type": "string", "description": "Externally reachable gate URL to embed; defaults to connection.json mcp.rpc_url (non-loopback) or config.schema urls.gate_local."},
                "owner_authorization_ref": {"type": "string", "description": "Reference to owner authorization for this enrollment (owner-gated)."},
                "reason": {"type": "string", "description": "Reason for generating this enrollment code."},
                "actor": {"type": "string", "description": "Issuing actor."},
                "agent_instance": {"type": "string", "description": "Issuing agent instance."},
            },
            "required": ["role", "owner_authorization_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_enroll_code_confirm",
        "description": (
            "AIPOS-F23: confirm enrollment code issuance. Mints the self-contained code and returns "
            "paste_text — the product command the recipient runs: `" + _enroll_command_shape("<code>") + "`. Advisor self-confirm with owner_confirmation_token='OWNER_CONFIRMED' (AIPOS-328)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_enroll_code_dry_run."},
                "owner_confirmation_token": {"type": "string", "description": "Owner confirmation literal (AIPOS-328: 'OWNER_CONFIRMED')."},
                "actor": {"type": "string", "description": "Confirming actor."},
                "agent_instance": {"type": "string", "description": "Confirming agent instance."},
            },
            "required": ["dry_run_token", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_delegation_issue_dry_run",
        "description": (
            "AIPOS-F303A: issue / expand an Owner delegation to a lybra-advisor instance (gate dry-run). Owner credential "
            "verified gate-side (owner class + owner_confirm scope); lybra-advisor is refused DELEGATION_ISSUE_REQUIRES_OWNER. "
            "Writes nothing; confirm = lybra_owner_delegation_issue_confirm with dry_run_token + owner_confirmation_token='OWNER_CONFIRMED'. "
            "The delegation archive lives under the gate's own home root (_lybra/delegations/<id>/r<NNNN>.md, append-only revisions)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "delegate_instance": {"type": "string", "description": "Target lybra-advisor instance (lybra-advisor.<project>.<host>)."},
                "projects": {"type": "array", "items": {"type": "string"}, "description": "Covered projects (or ['*'])."},
                "allowed_ops": {"type": "array", "items": {"type": "string"}, "description": "Tier1/2 ops the delegate may perform (default: all Tier1/2 ops declared in verbs.schema lybra_owner_delegation). AIPOS-F316: an Owner credential may additionally list ops.owner_grantable_tier3 (grant_open_forbidden_zone) so the delegate opens forbidden zones without a Tier3 challenge; an advisor asking for it = DELEGATION_TIER3_OP_OWNER_ONLY."},
                "expires_at": {"type": "string", "description": "Optional expiry, ISO 8601 (unparseable = DELEGATION_EXPIRES_AT_INVALID)."},
                "owner_intent_ref": {"type": "string", "description": "Owner intent summary (three-factor provenance; credential_guard checked)."},
                "delegation_id": {"type": "string", "description": "Existing delegation id to revise / expand."},
                "challenge_id": {"type": "string", "description": "Owner-confirmed Tier3 delegation_expand challenge id (delegation expansion only)."},
                "actor": {"type": "string", "description": "Issuing actor label (informational; identity is the gate-verified credential)."},
                "lang": {"type": "string", "description": "Message language (zh | en; default zh). Affects wording only, never the verdict."},
                "workspace_root": {"type": "string", "description": "Accepted for CLI compatibility; the archive root is the gate's own home root."},
            },
            "required": ["delegate_instance", "projects", "owner_intent_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_delegation_issue_confirm",
        "description": (
            "AIPOS-F303A: confirm Owner delegation issue / expand — writes the append-only revision via the single implementation "
            "(tools/aipos_cli/owner_delegation.py). Owner credential only; dry_run_token is single-use and bound to the issuing credential."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_owner_delegation_issue_dry_run."},
                "owner_confirmation_token": {"type": "string", "description": "Owner confirmation literal (AIPOS-328: 'OWNER_CONFIRMED')."},
                "workspace_root": {"type": "string", "description": "Accepted for CLI compatibility; ignored."},
            },
            "required": ["dry_run_token", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_challenge_confirm_dry_run",
        "description": (
            "AIPOS-F303A: Owner-only confirmation of a Tier3 one-time challenge (gate dry-run). lybra-advisor / non-Owner "
            "credentials are refused CHALLENGE_CONFIRM_REQUIRES_OWNER. confirm = lybra_owner_challenge_confirm_confirm with "
            "dry_run_token + owner_confirmation_token='OWNER_CONFIRMED'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "challenge_id": {"type": "string", "description": "Challenge id (chal_...) shown by the refused Tier3 op."},
                "actor": {"type": "string", "description": "Confirming actor label (informational; identity is the gate-verified credential)."},
                "lang": {"type": "string", "description": "Message language (zh | en; default zh). Affects wording only, never the verdict."},
                "workspace_root": {"type": "string", "description": "Accepted for CLI compatibility; the challenge archive root is the gate's own home root."},
            },
            "required": ["challenge_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_challenge_confirm_confirm",
        "description": (
            "AIPOS-F303A: confirm a Tier3 challenge — Owner credential only; writes the challenge state (one-time; consumed when the "
            "delegated op retries with challenge_id). dry_run_token is single-use and bound to the confirming credential."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_owner_challenge_confirm_dry_run."},
                "owner_confirmation_token": {"type": "string", "description": "Owner confirmation literal (AIPOS-328: 'OWNER_CONFIRMED')."},
                "workspace_root": {"type": "string", "description": "Accepted for CLI compatibility; ignored."},
            },
            "required": ["dry_run_token", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_delegation_rebind_dry_run",
        "description": (
            "AIPOS-F306: rebind an Owner delegation to a new lybra-advisor instance (gate dry-run, zero writes; Owner credential only — "
            "lybra-advisor is refused REBIND_REQUIRES_OWNER). Confirm revokes the old delegation (unless no_revoke_old) and issues a new "
            "one inheriting projects / allowed_ops / expires_at (explicit values override) with rebound_from = old id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_delegation": {"type": "string", "description": "Existing delegation id to rebind."},
                "to_instance": {"type": "string", "description": "New lybra-advisor instance (e.g. lybra-advisor.<project>.<host>)."},
                "projects": {"type": "array", "items": {"type": "string"}, "description": "Override covered projects (default inherit)."},
                "allowed_ops": {"type": "array", "items": {"type": "string"}, "description": "Override allowed Tier1/2 ops (default inherit)."},
                "expires_at": {"type": "string", "description": "Override expiry ISO8601 (default inherit)."},
                "owner_intent_ref": {"type": "string", "description": "Owner intent summary for the rebind."},
                "no_revoke_old": {"type": "boolean", "description": "Keep the old delegation (default false: revoke with 'rebound to <new id>')."},
                "lang": {"type": "string", "description": "zh | en (message language only)."},
                "workspace_root": {"type": "string", "description": "Accepted for CLI compatibility; ignored."},
            },
            "required": ["from_delegation", "to_instance", "owner_intent_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_owner_delegation_rebind_confirm",
        "description": (
            "AIPOS-F306: confirm an Owner delegation rebind — Owner credential only; revokes the old delegation and issues the new one "
            "(rebound_from) via the single implementation. dry_run_token is single-use and bound to the confirming credential."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run_token": {"type": "string", "description": "Token from lybra_owner_delegation_rebind_dry_run."},
                "owner_confirmation_token": {"type": "string", "description": "Owner confirmation literal (AIPOS-328: 'OWNER_CONFIRMED')."},
                "workspace_root": {"type": "string", "description": "Accepted for CLI compatibility; ignored."},
            },
            "required": ["dry_run_token", "owner_confirmation_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_enroll_exchange",
        "description": (
            "AIPOS-362/F23: exchange an enrollment code (self-contained LYBRAENROLL1.* or plain) for a capability token. "
            "PUBLIC at operation level — the code itself is the authentication (self-contained codes carry their own "
            "zero-scope transport credential; no bootstrap token needed). Atomic landing (F23): retryable for the SAME "
            "token inside the grace window until lybra_roles_enroll_land. ok=False always carries reason + next step."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Enrollment code (self-contained LYBRAENROLL1.<base64> or plain)."},
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_enroll_land",
        "description": (
            "AIPOS-F23: workstation confirms it landed .lybra/ config — closes the landing grace window, "
            "the code is fully consumed (single-use). PUBLIC at operation level (same code = auth). Idempotent."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "The SAME enrollment code that was exchanged."},
                "landed_detail": {"type": "string", "description": "Optional landing evidence note (workstation root + files written)."},
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_enroll_code",
        "description": (
            "AIPOS-362/F23: generate a one-time SELF-CONTAINED enrollment code (single-phase legacy surface; "
            "the two-phase advisor verb is lybra_enroll_code_dry_run/confirm). Owner-gated: requires "
            "owner_authorization_ref. Delegates to the SAME issuance implementation (发码只有一份实现). "
            "Returns paste_text — the `" + _enroll_command_shape("<code>") + "` command the recipient runs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "Role to bind (e.g., executor, auditor, or registered custom role)."},
                "instance": {"type": "string", "description": "Optional instance name to bind (<实例>, per the project naming profile); omit for any instance."},
                "ttl": {"type": "integer", "description": "Code TTL seconds (default 86400 = 24h; also bounds the embedded transport credential)."},
                "gate_url": {"type": "string", "description": "Externally reachable gate URL to embed; defaults to connection.json mcp.rpc_url (non-loopback) or config.schema urls.gate_local."},
                "owner_authorization_ref": {"type": "string", "description": "Reference to owner authorization for this enrollment."},
                "reason": {"type": "string", "description": "Reason for generating this enrollment code."},
            },
            "required": ["role", "owner_authorization_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_enroll_revoke",
        "description": (
            "AIPOS-362: revoke an enrollment code (and thereby its embedded transport credential's purpose). "
            "Idempotent. Owner-gated: requires owner_authorization_ref. Revoked codes cannot be exchanged."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code_id": {"type": "string", "description": "Enrollment code ID to revoke."},
                "owner_authorization_ref": {"type": "string", "description": "Reference to owner authorization for this revocation."},
                "reason": {"type": "string", "description": "Reason for revoking this enrollment code."},
            },
            "required": ["code_id", "owner_authorization_ref"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_enroll_list",
        "description": (
            "AIPOS-362: list all enrollment codes (without showing the actual code values). "
            "Read-only, no owner-gating required. Shows status, role, instance, and expiration."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "lybra_roles_reload",
        "description": (
            "AIPOS-F21: hot-reload the gate's token registry from connection.json "
            "(called by `lybra roles rotate` after new tokens land on disk). "
            "Owner-gated: bearer role must be owner + owner_authorization_ref required. "
            "Response carries the reloaded registry as non-secret fingerprints only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "owner_authorization_ref": {"type": "string", "description": "Reference to owner authorization for this reload (AIPOS-F21)."},
            },
            "required": ["owner_authorization_ref"],
            "additionalProperties": False,
        },
    },
]


def visible_tool_descriptors() -> list[dict[str, Any]]:
    # AIPOS-229 (Slice 5): introspection is ADVISORY (R-α: descriptors are not the enforcement
    # path — the authoritative project gate is the dispatch choke-point). Best-effort: when the
    # token is project-scoped AND the active project RESOLVES to one outside the token's projects,
    # reflect the narrowing by listing nothing (every call would be PROJECT_SCOPE_DENIED). When the
    # active project cannot be resolved, do NOT hide here — the call path still fail-closes. A token
    # without `projects` is unaffected (back-compat byte-identical: no resolution attempted).
    _projects = _capability_token().get("projects")
    if _projects:
        # AIPOS-FND-17F1: apply the SAME project inference as tools/call (dispatch_tool via
        # _resolve_request_project) so tool DISCOVERY and INVOCATION route consistently. A
        # single-project token (e.g. agency->kiwiaiagency) must infer its OWN project here, not
        # resolve the default workspace project ('lybra') and then hide every tool as out-of-scope
        # (which returned {"tools": []} to standard MCP clients -> zero tools registered).
        _active = _resolve_request_project({})
        if _active is None:
            try:
                _active = _resolve_active_project_for(_repo_root(), None)
            except (ValueError, FileNotFoundError, OSError):
                _active = None
        if _active is not None and _active not in [str(p) for p in _projects]:
            return []
    # AIPOS-F101 件②: 可见性一律读 verbs.schema 声明(visibility: always / scope / hidden), 原按 scope 常量逐族拼接删除
    return [tool for tool in READ_TOOL_DESCRIPTORS + WRITE_TOOL_DESCRIPTORS if _verb_visible(tool["name"])]


# AIPOS-F87 件④(复查报告 H7): 此处原有第二个同名 def lybra_gate_guidance(AIPOS-R6E ⑧ verb_name/role 用法表),
# 未挂入 TOOL_HANDLERS(handler 表绑定的是上方 AIPOS-330 版)却覆盖了模块级同名, 运行时语义不确定 —— 已删; 其同名描述符一并删除。


TOOL_DESCRIPTORS = READ_TOOL_DESCRIPTORS
