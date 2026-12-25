"""AIPOS-F66B 件①: 章程 = 声明渲染物(母本 + 项目声明 → 工位副本)。**唯一渲染实现**, sync(pull)与 distribute_tools(push)同用。

定案(卡面 2026-09-16 增补): seed_only 退役——
  - 渲染物 = 母本正文(`{{key}}` 占位按渲染上下文替换)+「项目声明」尾节(project.json paths/repos、门地址、工位/实例)
    +「写权限边界」节(roles.schema write_boundary 该角色行 + hard_rules「拒后禁换方式重试」, 件②);
  - 更新语义 = 母本变 / 声明变 则重渲染(manifest 记 source_sha256 / render_context_sha256 / rendered_sha256 三指纹);
  - 工位本地改动 = 声明缺口: 覆盖前报 unified diff(须回流母本或声明), 不保留第二份真相。

工位归属(件① 硬前置): workstation_identity() 读工位 `.lybra/role`(role/instance), 项目段经 naming_profile.parse_instance_name
(注册表模板唯一解析); 任何分发条目的目标工位与 sync 项目范围不符 = 跳过 + manifest 记 skipped(禁跨项目覆盖, 2026-09-05 chris hbj-coder 实撞)。

渲染上下文全部读声明: project.json(project / paths / repos, 经 workspace_config 唯一读取口)、config.schema 门地址缺省、
工位 connection.json(governance_root / mcp.rpc_url; token 永不进上下文)。母本含未声明占位 = ValueError(fail-closed)。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import shlex
from pathlib import Path
from typing import Any

CHARTER_RENDER_MARKER = "<!-- lybra:charter-render"
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
# AIPOS-F146 件①: 母本按执行者接入模式分段(声明式最小分段; 母本仍只一份)。段标记独占一行:
#   <!-- lybra:executor-mode <模式> -->  … 该模式的正文行 …  <!-- lybra:executor-mode <另一模式> -->  …  <!-- lybra:executor-mode end -->
# 模式名 = roles.schema executor_modes.values 的键(唯一读取口 enrollment.executor_mode_declaration); 一组须恰覆盖全部声明模式
# (新增模式而母本未补段 = 渲染拒, fail-closed)。渲染只留 ctx["executor_mode"] 那段, 标记行不进渲染物; 母本无段标记 = 原样(行为不变)。
EXECUTOR_MODE_SEGMENT_MARKER = "<!-- lybra:executor-mode"
_MODE_SEGMENT_RE = re.compile(r"^<!-- lybra:executor-mode (?P<mode>[A-Za-z0-9_-]+) -->[ \t]*$")
_MODE_SEGMENT_END = "end"


class WorkstationIdentityError(ValueError):
    """工位身份不可解析(缺 .lybra/role / 实例名不合模板), fail-closed。"""


class WorkstationInstanceNotRegistered(WorkstationIdentityError):
    """AIPOS-F140 件①: 给定实例在该工位 / 治理根 .lybra/role 既非顶层也无其槽(读口 enroll_client.read_role_record 判)。
    携 top_instance / registered / slotted(无槽工位的拒因原文保持修前形, 有槽治理根附已登记实例清单)。"""

    def __init__(self, message: str, *, instance: str, top_instance: str, registered: list[str], slotted: bool):
        super().__init__(message)
        self.instance = instance
        self.top_instance = top_instance
        self.registered = registered
        self.slotted = slotted


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 工位身份 / 项目归属
# ---------------------------------------------------------------------------

# AIPOS-F106 件④(M2): 工位身份文件名(config.schema configuration_sources.role.source_file = .lybra/role)。
# .lybra 目录一律经 loop_context.ConnectionResolver.discover_lybra_dir 定位; 文件内容(含 instances.<实例> 分槽)只经
# enroll_client.read_role_record 读(AIPOS-F140 件①, 与写入器同处的唯一分槽读口; 另一读取口 ConnectionResolver.resolve_role /
# resolve_identity 在车道外, 只出顶层身份键), 其余代码禁直接读该文件。
WORKSTATION_ROLE_FILE = "role"


def workstation_role_file(harness_root: str | Path) -> Path | None:
    """AIPOS-F106 件④: 工位 .lybra/role 的唯一定位(不读内容)。无 .lybra 目录 = None。"""
    from tools.loop_context import ConnectionResolver

    lybra_dir = ConnectionResolver.discover_lybra_dir(Path(harness_root).expanduser())
    return lybra_dir / WORKSTATION_ROLE_FILE if lybra_dir is not None else None


def is_enrolled_workstation(harness_root: str | Path) -> bool:
    """AIPOS-F106 件④: 已 enroll 工位判据 = 有 .lybra/role 文件(只看存在, 内容合法性由 workstation_identity fail-closed 判)。"""
    role_file = workstation_role_file(harness_root)
    return role_file is not None and role_file.is_file()


def workstation_identity(harness_root: str | Path, instance: str | None = None) -> dict[str, Any]:
    """读工位 .lybra/role(+ connection.json 非秘密字段)→ {harness_root, role, instance, project, owner_policy_ref, harness,
    governance_root_declared, token_projects, gate_url}。token 值永不读入。

    AIPOS-F140 件①: 记录经唯一分槽读口 enroll_client.read_role_record 取——给 instance = 该实例的记录(治理根多顾问实例各取
    instances.<实例> 槽: role / harness / owner_policy_ref 都取槽内), 未登记 = WorkstationInstanceNotRegistered(列出已登记实例);
    未给 = 顶层(现行; 工位无 instances 键, 行为不变)。

    AIPOS-F106: .lybra 经 ConnectionResolver.discover_lybra_dir 定位; gate_url = 门基址, 经 confirm_client.resolve_gate_base_url
    (唯一推导口, 委托 ConnectionResolver.resolve_gate_url) 读本工位 connection.json 的 mcp.rpc_url, 未声明 = None;
    harness = role 文件的 harness 原值(工位 harness 声明, distribution_sync.workstation_harness 消费)。"""
    root = Path(harness_root).expanduser().resolve()
    role_file = workstation_role_file(root)
    if role_file is None or not role_file.is_file():
        raise WorkstationIdentityError(f"{root}: 无 .lybra/role — 不是已 enroll 工位, 拒绝分发/渲染")
    from tools.aipos_cli.enroll_client import RoleInstanceNotRegistered, RoleRecordError, read_role_record

    try:
        data = read_role_record(role_file.parent, instance) or {}
    except RoleInstanceNotRegistered as exc:
        raise WorkstationInstanceNotRegistered(str(exc), instance=exc.instance, top_instance=exc.top_instance,
                                               registered=exc.registered, slotted=exc.slotted) from exc
    except RoleRecordError as exc:
        raise WorkstationIdentityError(str(exc)) from exc
    role = str(data.get("role") or "").strip()
    instance = str(data.get("instance") or "").strip()
    if not role or not instance:
        raise WorkstationIdentityError(f"{role_file} 缺 role/instance(工位归属按实例名项目段判, 禁猜)")
    from tools.aipos_cli.naming_profile import parse_instance_name

    parsed = parse_instance_name(instance)
    if parsed is None or not parsed.get("project"):
        raise WorkstationIdentityError(
            f"{role_file} instance={instance!r} 不合注册表模板(roles.schema naming.template), 无法判项目归属"
        )
    identity: dict[str, Any] = {
        "harness_root": str(root),
        "role": role,
        "instance": instance,
        "project": parsed["project"],
        "owner_policy_ref": str(data.get("owner_policy_ref") or "") or None,
        "harness": data.get("harness"),
        "governance_root_declared": None,
        "token_projects": [],
        "gate_url": None,
    }
    identity.update(_connection_identity_fields(role_file.parent / "connection.json", instance))
    return identity


def _connection_identity_fields(conn_file: Path, instance: str) -> dict[str, Any]:
    """身份的连接文件非秘密字段 {governance_root_declared, gate_url, token_projects}(token 值永不读入)。
    AIPOS-F146: 自 workstation_identity 抽出, 工位身份(工位 .lybra/connection.json)与子 agent 执行者身份(治理根 .lybra/connection.json,
    subagent_identity)同读此处, 禁第二份连接文件读法。文件不在 = 缺省值; 不可读 / 非 JSON = WorkstationIdentityError。"""
    out: dict[str, Any] = {"governance_root_declared": None, "gate_url": None, "token_projects": []}
    if conn_file.is_file():
        try:
            conn = json.loads(conn_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkstationIdentityError(f"{conn_file} 不可读/非 JSON: {exc}") from exc
        if isinstance(conn, dict):
            from tools.aipos_cli.confirm_client import declared_rpc_url, resolve_gate_base_url

            gov = str(conn.get("governance_root") or "").strip()
            out["governance_root_declared"] = gov or None
            if declared_rpc_url(conn_file):
                out["gate_url"] = resolve_gate_base_url(connection_json=conn_file, require_declared=True)
            # AIPOS-F81: 条目挑选委托 token_resolver 单源(按实例, 排除 retired), 只取非秘密字段 projects。
            # 无可用条目(无命中/全 retired)→ [](元数据缺省); 凭据的 fail-closed 在 token 解析处(带重签出口)。
            from tools.aipos_cli.token_resolver import TOKEN_ENTRY_FIELDS, TokenResolutionError, select_token_entry

            projects: list[str] = []
            tokens = conn.get("tokens")
            if isinstance(tokens, list):
                try:
                    entry = select_token_entry(tokens, agent_instance=instance, source=str(conn_file))
                    projects = [str(p) for p in (entry.get(TOKEN_ENTRY_FIELDS["projects"]) or [])]
                except TokenResolutionError:
                    projects = []
            out["token_projects"] = projects
    return out


def subagent_identity(governance_root: str | Path, enrollment_view: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F146 件①: 无工位的已接入执行者(子 agent 模式, enrollment_view.governance_root_mode)的身份 —— 与 workstation_identity 同形。

    身份源只有一处 = enrollment.instance_enrollment 的结果(本函数不再读接入日志): role = 最新 land 事件行的 role=(门签码时记下;
    子 agent 不写 .lybra/role, roles.schema executor_modes 声明), harness = land 事件 harness=(顾问会话 kind)、host = land 事件 host=;
    harness_root = 治理根(凭据所在 .lybra/connection.json 所在根; 写权限边界对执行者恒为只读面); 连接文件非秘密字段同
    _connection_identity_fields。实例名不合注册表模板 / land 事件缺 role = WorkstationIdentityError(fail-closed)。"""
    from tools.aipos_cli.naming_profile import parse_instance_name

    gov = Path(governance_root).expanduser().resolve()
    instance = str(enrollment_view.get("instance") or "").strip()
    role = str(enrollment_view.get("role") or "").strip()
    if not enrollment_view.get("governance_root_mode"):
        raise WorkstationIdentityError(f"实例 {instance!r} 的接入模式 {enrollment_view.get('mode')!r} 不是无工位模式(子 agent), 身份须读工位 .lybra/role")
    if not role:
        raise WorkstationIdentityError(f"实例 {instance!r} 的最新 land 事件缺 role=(接入日志行形坏), 身份不可判")
    parsed = parse_instance_name(instance)
    if parsed is None or not parsed.get("project"):
        raise WorkstationIdentityError(f"实例 {instance!r} 不合注册表模板(roles.schema naming.template), 无法判项目归属")
    from tools.aipos_cli.service_mode import connection_path

    identity: dict[str, Any] = {
        "harness_root": str(gov),
        "role": role,
        "instance": instance,
        "project": parsed["project"],
        "owner_policy_ref": None,  # 子 agent 不推导信封(认领由驱动方信封放行, 执行体零门)
        "harness": {"kind": enrollment_view.get("harness"), "dir": None, "host": enrollment_view.get("host")},
        "executor_mode": enrollment_view.get("mode"),
    }
    identity.update(_connection_identity_fields(connection_path(gov), instance))
    return identity

def resolve_workstation_governance_root(identity: dict[str, Any], *, explicit: str | Path | None = None) -> Path:
    """工位的治理根(渲染上下文来源): 显式 → connection.json#governance_root → home_root/<project>(F66 单一解析)。
    解析不到 = FileNotFoundError(fail-closed, 带出口)。"""
    from tools.aipos_cli.workspace_config import resolve_home_root, resolve_project_root

    if explicit:
        root = Path(explicit).expanduser().resolve()
        if not (root / "project.json").is_file():
            raise FileNotFoundError(f"--workspace-root {root} 无 project.json(治理根须已建项目)")
        return root
    declared = identity.get("governance_root_declared")
    if declared:
        root = Path(declared).expanduser().resolve()
        if (root / "project.json").is_file():
            return root
        raise FileNotFoundError(f"工位 connection.json#governance_root={root} 无 project.json(声明指向非项目根)")
    try:
        return resolve_project_root(resolve_home_root(), str(identity["project"]))
    except (FileNotFoundError, ValueError) as exc:
        raise FileNotFoundError(
            f"工位 {identity.get('instance')} 的治理根不可解析(connection.json 无 governance_root, "
            f"home_root/{identity.get('project')} 亦不成立: {exc}); 出口: lybra sync --workspace-root <治理根>"
        ) from exc


# ---------------------------------------------------------------------------
# 渲染上下文(全读声明)
# ---------------------------------------------------------------------------

def charter_render_context(
    governance_root: str | Path,
    *,
    identity: dict[str, Any],
    product_commit: str = "unknown",
) -> dict[str, Any]:
    """渲染上下文: 项目声明(project.json paths/repos)+ 门地址 + 工位/实例(+ 机器段 / 兄弟角色实例名, F80)+ 角色类。token 永不入。

    **本字典 = 章程母本 `{{key}}` 占位的唯一键表**(AIPOS-F80 件②): 母本只准用这里的标量键, 不够在此处加, 禁第二份键表。
    """
    from tools.aipos_cli.custom_roles import resolve_role_to_class
    from tools.aipos_cli.hard_rules_extractor import hard_rules_source_ref
    from tools.aipos_cli.workspace_config import project_paths, project_repos, read_project_json
    from tools.schema_loader import get_config_default_gate_url

    gov = Path(governance_root).expanduser().resolve()
    project_json = read_project_json(gov)
    project = str(project_json.get("project") or "").strip()
    if not project:
        raise ValueError(f"{gov}/project.json 缺 project 字段(章程渲染需项目声明, 禁默认)")
    if project != identity.get("project"):
        raise ValueError(
            f"工位实例 {identity.get('instance')} 的项目段 {identity.get('project')!r} ≠ 治理根 {gov} 的 project={project!r}"
            f"(分发按工位项目归属过滤, 禁跨项目渲染)"
        )
    from tools.aipos_cli.file_layout import layout_values

    paths = project_paths(gov)
    repos = project_repos(gov)
    # AIPOS-F80 件②: 母本占位化所需的机器段/兄弟实例名(本声明处是唯一键表)——机器段取工位实例名(注册表模板唯一解析),
    # 兄弟角色实例名经注册表模板唯一实现 default_instance_name(前缀读 naming_profile prefix_mapping, 项目可覆写); 缺 = 拒。
    from tools.aipos_cli.naming_profile import default_instance_name, get_naming_profile, parse_instance_name

    parsed = parse_instance_name(str(identity["instance"])) or {}
    machine = str(parsed.get("host") or "").strip()
    if not machine:
        raise ValueError(f"工位实例 {identity.get('instance')!r} 无机器段(roles.schema naming.template), 章程渲染拒")
    prefixes = get_naming_profile(gov).get("prefix_mapping") or {}
    sibling: dict[str, str] = {}
    from tools.aipos_cli.custom_roles import role_classes_in_group

    # AIPOS-F102 件②: 兄弟实例 = 工位类角色(roles.schema class_groups.workstation, 注册表顺序), 原写死的工位类分组元组退役
    for role_key in role_classes_in_group("workstation"):
        prefix = str(prefixes.get(role_key) or "").strip()
        if not prefix:
            raise ValueError(f"naming_profile prefix_mapping 缺 {role_key}(roles.schema naming.prefix), 章程渲染拒")
        sibling[f"{role_key}_instance"] = default_instance_name(prefix, project=str(parsed["project"]), host=machine)
    role = str(identity["role"])
    role_class = resolve_role_to_class(role, gov, required=True)  # AIPOS-F102 件②: 解析不到 = 拒(原「回落角色名」退役)
    code_repo = repos["items"].get(repos["default"]) if repos["declared"] else repos["code_repo"]
    ctx: dict[str, Any] = {
        "project": project,
        "governance_root": str(gov),
        "code_repo": str(code_repo) if code_repo else "<unresolved: project.json 无 code_repo/repos>",
        "repos": {name: str(path) for name, path in repos["items"].items()} if repos["declared"] else {},
        "return_root": str(paths["return_root"]),
        "verdict_root": str(paths["verdict_root"]),
        "queue_root": str(paths["queue_root"]),
        "task_cards_root": str(paths["task_cards_root"]),
        **layout_values(gov),  # AIPOS-F334: 证据 / 日志 / 研究 / 交接 / 交付物 / 工作根的具体位置(唯一推导 file_layout)
        # AIPOS-F89 件② M17: 硬规矩来源读项目声明(paths.hard_rules_source), 与提取器同一函数; 未声明 = 母本自带条文为准
        "hard_rules_source": hard_rules_source_ref(gov),
        "gate_url": str(identity.get("gate_url") or get_config_default_gate_url()),
        "harness_root": str(identity["harness_root"]),
        "harness_parent": str(Path(identity["harness_root"]).parent),
        "role": role,
        "role_class": role_class,
        "instance": str(identity["instance"]),
        "machine": machine,
        "executor_instance": sibling["executor_instance"],
        "auditor_instance": sibling["auditor_instance"],
        "product_commit": str(product_commit or "unknown"),
        # AIPOS-F146 件①: 执行者接入模式(母本分段选择键)。子 agent 身份(subagent_identity)带 land 事件 mode; 工位身份无此键 =
        # roles.schema executor_modes.default(工位, 行为不变)。
        "executor_mode": str(identity.get("executor_mode") or _default_executor_mode()),
    }
    # AIPOS-F93 件①: 章程报告节的报告必填字段 = 声明 transitions artifact_ingest 单源渲染(与落点句 / my-tasks / 认领模板同一函数)
    from tools.aipos_cli.next_resolver import render_report_frontmatter_clause, report_frontmatter_contract

    for kind in ("return", "verdict"):
        ctx[f"{kind}_required_frontmatter"] = render_report_frontmatter_clause(report_frontmatter_contract(kind))
        # AIPOS-F197 件②: 只写治理根的卡(及其审计卡)的契约分形(transitions artifact_ingest.<kind>.governance_root), 同一渲染
        ctx[f"{kind}_governance_required_frontmatter"] = render_report_frontmatter_clause(
            report_frontmatter_contract(kind, governance=True, report_dir=f"{paths['return_root']}/<卡ID>/", evidence_dir=f"{ctx['evidence_dir']}/"))
    # AIPOS-F195 件①: 报告落点不得放代码文件(与开工稿同一渲染 governance_guardrails.slot_code_rule_text; 判据只读 code_files_blacklist)
    from tools.aipos_cli.governance_guardrails import load_guardrail_declarations, slot_code_rule_text

    guard_decls = load_guardrail_declarations()
    for kind, slot in (("return", f"`{paths['return_root']}/<卡ID>/`"), ("verdict", f"`{paths['verdict_root']}/<审计卡ID>/`")):
        ctx[f"{kind}_slot_code_rule"] = slot_code_rule_text(slot, guard_decls) or "(本产品未声明报告落点代码文件规则)"
    # AIPOS-F215 件②: 报告最后落盘(先写临时名再改名; 正文占位入门即拒)= validation_common.report_write_last_rule(与开工稿同一渲染)
    from tools.aipos_cli.validation_common import report_write_last_rule

    ctx["return_write_last_rule"] = report_write_last_rule(f"{paths['return_root']}/<卡ID>/RETURN.md")
    ctx["verdict_write_last_rule"] = report_write_last_rule(f"{paths['verdict_root']}/<审计卡ID>/RETURN.md")
    # AIPOS-F242 件④: 报告不写明文凭据(事前提示)= artifact_ingest.credential_charter_rule(文案与入门判据同节声明 credential_guard.texts)
    from tools.aipos_cli.artifact_ingest import credential_charter_rule

    ctx["credential_rule"] = credential_charter_rule()
    # AIPOS-F333: 审计判定口径(与审计卡正文、裁决入口同一声明)
    from tools.aipos_cli.gate_policy import audit_basis_rule

    ctx["audit_basis_rule"] = audit_basis_rule()
    # AIPOS-F99 件②: 审计「独立全量基线」的测试清单位置 = 项目声明 test_contract.runall_path(唯一读取口
    # workspace_config.project_test_contract, 卡仓取缺省产品仓; 形坏 = ValueError 原样抛, fail-closed); 未声明 = 明确文字, 不留空占位。
    # AIPOS-F99 / F137: 全量清单位置 / 命令式样 / 时限三键(渲染唯一 runall_context, AIPOS-F187 开工稿同读); 键表只取三标量(指纹不变)
    runall_view = runall_context(gov, code_repo)
    ctx["runall_path"] = runall_view["runall_path"]
    ctx["runall_command"] = runall_view["runall_command"]
    ctx["runall_timeout_seconds"] = runall_view["runall_timeout_seconds"]
    # AIPOS-F212 件③④: 全量时限句 / run-long 门槛只由 subagent_kickoff.runall_timing / run_long_threshold 产出(章程不按卡 = charter 态,
    # 指向开工稿时限句); 母本占位 {{runall_timing_charter}} / {{run_long_threshold}}, 不写死秒数与「显式传 timeout = 全量时限」
    from tools.aipos_cli.subagent_kickoff import charter_timing_values

    ctx.update(charter_timing_values(runall_view["runall_timeout_seconds"]))
    # AIPOS-F149 件③(gap #89): main 侧基线复用——审计体按 sha 查已记录的合并后回归失败集合的只读命令(唯一渲染
    # post_merge_regression.audit_baseline_command; 治理根与产品仓读声明, 与审计卡取证锚点同一函数)。
    from tools.aipos_cli.post_merge_regression import audit_baseline_command

    ctx["regression_baseline_command"] = f"`{audit_baseline_command(gov)}`"
    # AIPOS-F212 件④: 「按输出三态处理」条 = post_merge_regression.baseline_state_rules(标签唯一声明 state_labels; 母本只留占位)
    from tools.aipos_cli.post_merge_regression import baseline_state_rules

    state_rules = baseline_state_rules(role_class)
    if state_rules is not None:
        ctx["regression_baseline_states"] = state_rules
    # AIPOS-F179 item 1: long verification commands via `lybra run-long` (single rendering run_long.charter_commands)
    from tools.aipos_cli.run_long import charter_commands

    ctx.update(charter_commands(gov))
    # AIPOS-F212 件②: 门交互硬规矩节 = hard_rules_extractor.render_hard_rules_for_charter(与 lybra kickoff 同读 gate_hard_rules, 同序同数);
    # 母本只留占位 {{hard_rules_section}}。项目未声明来源且本角色类无 fallback 声明 = 不入键(母本若用该占位 = 未声明占位拒, fail-closed)
    from tools.aipos_cli.hard_rules_extractor import _hard_rules_handbook_path, gate_hard_rules_declaration, render_hard_rules_for_charter

    if _hard_rules_handbook_path(gov) is not None or role_class in gate_hard_rules_declaration()["fallback"]["rules_by_role_class"]:
        ctx["hard_rules_section"] = render_hard_rules_for_charter(gov, role_class=role_class)
    # AIPOS-F190 件④ → AIPOS-F206 件①: 章程验证根节只渲染与声明条数无关的通用段(validation_root.render_charter_section_lines;
    # 本卡声明 / run / 命令只进开工提示 render_section_lines)。项目无声明 = 不入键(指纹不变, 章程不变); 有声明 = 通用段, 声明 / run 变不再改章程。
    from tools.aipos_cli.validation_root import render_charter_section_lines

    section = render_charter_section_lines(gov, instance=str(identity["instance"]), role_class=role_class)
    if section:
        ctx["validation_roots_section"] = "\n".join(section)
    return ctx


#: AIPOS-F331 件②: 章程不按卡, 日志目录只能写占位; 占位须指明「开工材料给出的本卡草稿目录」(原「<本工位临时目录>」无落点说明,
#: 审计体把日志写进取证工作树, 7 棵审计树因此清不掉)。
CARD_DRAFT_DIR_PLACEHOLDER = "<开工材料给出的本卡草稿目录>"


def runall_context(gov: Path, code_repo: Any, *, log_dir: str = CARD_DRAFT_DIR_PLACEHOLDER) -> dict[str, Any]:
    """全量测试清单的命令式样与时限(章程占位 runall_path / runall_command / runall_timeout_seconds 与 AIPOS-F187 开工稿同一渲染)。

    AIPOS-F99 件②: 审计「独立全量基线」的测试清单位置 = 项目声明 test_contract.runall_path(唯一读取口
    workspace_config.project_test_contract, code_repo = 卡仓 / 缺省产品仓; 形坏 = ValueError 原样抛, fail-closed); 未声明 = 明确文字。
    AIPOS-F137 件③(gap #117/#101): 长测试写法——全量一次的命令式样与 bash 工具超时。超时 = 同一清单全量跑一次的既有时限声明
    test_contract.post_merge_regression.timeout_seconds(finalize 合并后回归跑的正是同一清单全量; 同一读取口, 未声明取 config.schema
    缺省), 不另设键、不写死数值; 命令式样只拼声明的清单位置。log_dir = 日志目录(章程 = 占位; 开工稿 = 本卡草稿目录), 命令先建目录再写日志(AIPOS-F331)。
    另返回 runall(声明值或 None)与 test_contract(读取结果, 开工稿取 ratchet / residual_processes)。"""
    from tools.aipos_cli.workspace_config import project_test_contract

    test_contract = project_test_contract(gov, code_repo)
    runall = test_contract.get("runall_path")
    pmr = test_contract["post_merge_regression"]
    quoted = log_dir if log_dir == CARD_DRAFT_DIR_PLACEHOLDER else shlex.quote(log_dir)
    return {
        "runall_path": (
            f"`{runall}`(相对产品仓根; 来源 {test_contract['source']}.runall_path)"
            if runall
            else "本项目未声明测试清单(project.json 无 test_contract.runall_path)——独立全量基线跳过, 报告注明「项目未声明 test_contract.runall_path」"
        ),
        "runall_command": (
            f"`mkdir -p {quoted} && bash {runall} 2>&1 | tee {quoted}/runall-<tip|main>.log`"
            if runall
            else "(本项目未声明测试清单, 无全量可跑——见第 6 条)"
        ),
        "runall_timeout_seconds": (
            f"`{int(pmr['timeout_seconds'])}` 秒(来源 {pmr['source']} 的 timeout_seconds"
            "——同一清单全量跑一次的时限声明)"
        ),
        "runall": runall,
        "test_contract": test_contract,
    }


def render_context_fingerprint(ctx: dict[str, Any]) -> str:
    """声明指纹(不含 product_commit: 版本戳单独记 source_commit, 母本变由 source_sha256 判)。"""
    stable = {k: v for k, v in ctx.items() if k != "product_commit"}
    return _sha256_text(json.dumps(stable, ensure_ascii=False, sort_keys=True))


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def _default_executor_mode() -> str:
    from tools.aipos_cli.enrollment import executor_mode_declaration

    return str(executor_mode_declaration()["default"])


def select_mode_segments(master_text: str, mode: str) -> str:
    """AIPOS-F146 件①: 母本执行者接入模式分段的唯一选择实现(render_charter 内调用; 段语法见 EXECUTOR_MODE_SEGMENT_MARKER 注释)。
    无段标记 = 原文返回(不读声明)。段名不在声明 / 同组重复 / 组未覆盖全部声明模式 / 未闭合 / 组外 end / mode 不在声明 = ValueError。"""
    if EXECUTOR_MODE_SEGMENT_MARKER not in master_text:
        return master_text
    from tools.aipos_cli.enrollment import executor_mode_declaration

    declared = list(executor_mode_declaration()["values"])
    if mode not in declared:
        raise ValueError(f"章程母本按执行者接入模式分段, 渲染上下文 executor_mode={mode!r} 不在 roles.schema executor_modes {declared}")
    out: list[str] = []
    seen: list[str] | None = None  # None = 组外
    current = ""
    for lineno, line in enumerate(master_text.splitlines(keepends=True), start=1):
        stripped = line.rstrip("\r\n")
        if stripped.lstrip().startswith(EXECUTOR_MODE_SEGMENT_MARKER):
            match = _MODE_SEGMENT_RE.match(stripped)
            if not match:
                raise ValueError(f"章程母本第 {lineno} 行段标记形坏(须独占一行: <!-- lybra:executor-mode <模式|end> -->): {stripped!r}")
            name = match.group("mode")
            if name == _MODE_SEGMENT_END:
                if seen is None:
                    raise ValueError(f"章程母本第 {lineno} 行 end 段标记不在任何分段组内")
                if sorted(seen) != sorted(declared):
                    raise ValueError(f"章程母本第 {lineno} 行结束的分段组覆盖模式 {seen} ≠ roles.schema executor_modes {declared}"
                                     "(每组须恰覆盖全部声明模式; 新增模式须先补母本段)")
                seen, current = None, ""
                continue
            if name not in declared:
                raise ValueError(f"章程母本第 {lineno} 行段模式 {name!r} 不在 roles.schema executor_modes {declared}")
            seen = [] if seen is None else seen
            if name in seen:
                raise ValueError(f"章程母本第 {lineno} 行分段组内模式 {name!r} 重复")
            seen.append(name)
            current = name
            continue
        if seen is None or current == mode:
            out.append(line)
    if seen is not None:
        raise ValueError(f"章程母本分段组未闭合(缺 <!-- lybra:executor-mode end -->), 已开模式 {seen}")
    return "".join(out)


def _substitute(master_text: str, ctx: dict[str, Any]) -> str:
    """母本 → 正文: 先按 ctx["executor_mode"] 选段(select_mode_segments, AIPOS-F146), 再替换 `{{key}}` 占位(未声明占位 = 拒)。"""
    master_text = select_mode_segments(master_text, str(ctx.get("executor_mode") or ""))
    missing: list[str] = []

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        value = ctx.get(key)
        if value is None or isinstance(value, (dict, list)):
            missing.append(key)
            return match.group(0)
        return str(value)

    out = _PLACEHOLDER_RE.sub(repl, master_text)
    if missing:
        raise ValueError(
            f"章程母本含未声明占位 {sorted(set(missing))}(渲染上下文键: {sorted(k for k in ctx if not isinstance(ctx[k], (dict, list)))}); "
            "出口: 母本改用已声明键或补声明, 禁渲染半成品"
        )
    return out


def _harness_root_line(ctx: dict[str, Any]) -> str:
    """尾节「工位根」行。AIPOS-F146: 无工位接入模式(子 agent, roles.schema executor_modes credential_landing=governance_root)无工位根 /
    共享层, 如实写凭据所在(治理根 .lybra/, 门领地); 工位模式原文不变。"""
    from tools.aipos_cli.enrollment import governance_root_executor_modes

    mode = str(ctx.get("executor_mode") or "")
    if mode and mode in governance_root_executor_modes():
        return (f"- 无工位(接入模式 `{mode}`): 凭据与身份在治理根 `{ctx['governance_root']}/.lybra/`(门领地, 只读; 由驱动方使用, "
                "执行体不读不用)")
    return f"- 工位根: `{ctx['harness_root']}`(共享层 `{ctx['harness_parent']}/_shared` 与 `_distributed` 由分发器写, 角色只读)"


def render_charter(master_text: str, ctx: dict[str, Any]) -> str:
    """渲染物 = 母本(占位替换)+ 项目声明尾节 + 写权限边界节 + 渲染标记行(母本/声明指纹, 无时间戳: 同输入同输出)。"""
    from tools.aipos_cli.write_boundary import build_write_boundary, render_write_boundary_markdown

    body = _substitute(master_text, ctx).rstrip("\n")
    master_sha = _sha256_text(master_text)
    ctx_sha = render_context_fingerprint(ctx)
    repos_line = ", ".join(f"{k}=`{v}`" for k, v in sorted(ctx["repos"].items())) if ctx["repos"] else f"`{ctx['code_repo']}`"
    trailer = [
        "",
        "---",
        "",
        "## 项目声明(声明渲染, AIPOS-F66B 件①)",
        "",
        "> 本文件 = 章程母本 + 项目声明的渲染物, 由分发器写入; **母本变/声明变即重渲染**, 本地改动 = 声明缺口(会被覆盖并报 diff), 须回流母本或声明。",
        "",
        f"- 项目: `{ctx['project']}`(实例 `{ctx['instance']}`, 角色 `{ctx['role']}` / 类 `{ctx['role_class']}`)",
        f"- 治理根(只读真相): `{ctx['governance_root']}`",
        f"- 产品仓(project.json repos/code_repo): {repos_line}",
        f"- Return 落点: `{ctx['return_root']}/<卡ID>/`; 审计报告落点: `{ctx['verdict_root']}/<审计卡ID>/`; 队列(门领地): `{ctx['queue_root']}`",
        f"- 门: `{ctx['gate_url']}`(凭据只在工位 `.lybra/connection.json`, 只按名引用, 永不上屏)",
        _harness_root_line(ctx),
        "",
    ]
    boundary = build_write_boundary(ctx["governance_root"], role=ctx["role"], harness_root=ctx["harness_root"])
    wb_section = render_write_boundary_markdown(boundary, role=ctx["role"]).rstrip("\n")
    if ctx.get("validation_roots_section"):
        wb_section += "\n\n" + str(ctx["validation_roots_section"])  # AIPOS-F190 件④: 写权限节同源列出本实例验证根
    marker = f"{CHARTER_RENDER_MARKER} master_sha256={master_sha} context_sha256={ctx_sha} product_commit={ctx['product_commit']} -->"
    rendered = body + "\n" + "\n".join(trailer) + "\n" + wb_section + "\n\n" + marker + "\n"
    check_charter_size(rendered, instance=str(ctx.get("instance") or ""), role=str(ctx.get("role") or ""))
    return rendered


class CharterOversize(ValueError):
    """AIPOS-F206 件③: 章程渲染物超 roles.schema charter_size_guard.max_bytes(fail-closed 拒渲染; 消息带各节字节数与出口)。"""

    def __init__(self, message: str, *, size: int, max_bytes: int):
        super().__init__(message)
        self.size = size
        self.max_bytes = max_bytes


def charter_size_guard() -> dict[str, Any]:
    """AIPOS-F206 件③: roles.schema charter_size_guard(max_bytes / validation_root_section_max_bytes / refusal_code / oversize_reason)。
    缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = load_schema("roles").get("charter_size_guard")
    ints = ("max_bytes", "validation_root_section_max_bytes")
    if not isinstance(decl, dict) or any(not isinstance(decl.get(k), int) or isinstance(decl.get(k), bool) or decl[k] <= 0 for k in ints) \
            or any(not isinstance(decl.get(k), str) or not decl[k] for k in ("refusal_code", "oversize_reason")):
        raise SchemaLoadError("roles.schema.json charter_size_guard(max_bytes / validation_root_section_max_bytes 正整数, "
                              "refusal_code / oversize_reason 串)未声明齐")
    return decl


def charter_section_sizes(text: str) -> list[tuple[str, int]]:
    """章程按 `## ` 二级标题切节的 utf-8 字节数(首节前文 = 「(开头)」), 供超限拒因与对照证据。"""
    sizes: list[tuple[str, int]] = []
    name, size = "(开头)", 0
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            sizes.append((name, size))
            name, size = line.strip()[3:], 0
        size += len(line.encode("utf-8"))
    sizes.append((name, size))
    return [(n, s) for n, s in sizes if s]


def check_charter_size(rendered: str, *, instance: str = "", role: str = "") -> int:
    """AIPOS-F206 件③: 渲染物 utf-8 字节数 > charter_size_guard.max_bytes = CharterOversize(拒渲染, 不落半成品)。返回字节数。"""
    guard = charter_size_guard()
    size = len(rendered.encode("utf-8"))
    limit = int(guard["max_bytes"])
    if size > limit:
        top = sorted(charter_section_sizes(rendered), key=lambda item: -item[1])[:3]
        raise CharterOversize(
            f"{guard['refusal_code']}: 实例 {instance or '?'}(角色 {role or '?'})章程渲染 {size} 字节 > 上限 {limit} 字节"
            f"(roles.schema charter_size_guard.max_bytes); 最大的节: " + "; ".join(f"「{n[:40]}」{s} 字节" for n, s in top)
            + "; 拒渲染(不拉起必爆上下文的会话)。出口: 本卡 / 本 run 的明细只进开工提示(my-tasks kickoff / lybra kickoff), "
            "章程母本或声明瘦身由产品仓出卡, 禁调高上限绕过", size=size, max_bytes=limit)
    return size


def charter_fingerprints(master_text: str, ctx: dict[str, Any], rendered: str) -> dict[str, str]:
    return {
        "source_sha256": _sha256_text(master_text),
        "render_context_sha256": render_context_fingerprint(ctx),
        "rendered_sha256": _sha256_text(rendered),
    }


def local_edit_diff(previous_rendered: str | None, current_local: str, target: Path, *, max_lines: int = 200) -> str:
    """工位本地改动 = 声明缺口: 与上次渲染物的 unified diff(截断), 供回流母本/声明。"""
    base = previous_rendered if previous_rendered is not None else ""
    lines = list(difflib.unified_diff(
        base.splitlines(keepends=True), current_local.splitlines(keepends=True),
        fromfile=f"{target.name} (上次渲染物)", tofile=f"{target.name} (工位本地)", n=2,
    ))
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... ({len(lines) - max_lines} more lines)\n"]
    return "".join(lines)


# ---------------------------------------------------------------------------
# AIPOS-F138 件①: 拉取式取章程(`lybra charter`)—— 本机无落点的会话(他机 Codex 顾问)开局经 ssh 在治理根所在机读取。
# 渲染只走本模块 render_charter + charter_render_context(与 sync 落盘同一渲染器、同一上下文构造), 禁另写模板拼装。
# ---------------------------------------------------------------------------

CHARTER_VERB = "lybra_charter"
#: AIPOS-F243 件②: 他机会话技能件的拉取动词(verbs.schema verbs.lybra_skills; 声明 remote_session_delivery.skills.verb)
SKILLS_VERB = "lybra_skills"


class CharterRefused(ValueError):
    """`lybra charter` 拒(实例未接入 / 工位在他机 / 身份或角色类不符 / 该角色该 harness 无章程), 消息带原因与出口。"""


def charter_verb_contract(verb: str = CHARTER_VERB) -> dict[str, Any]:
    """verbs.schema verbs.<verb>(cli_command / parameters / exit_codes 唯一声明; 缺省 lybra_charter, AIPOS-F243: 同读 lybra_skills)。
    缺 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    contract = (load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get(verb)
    props = ((contract or {}).get("parameters") or {}).get("properties") if isinstance(contract, dict) else None
    if not isinstance(contract, dict) or not str(contract.get("cli_command") or "").strip() or not isinstance(props, dict) or not props:
        raise SchemaLoadError(f"verbs.schema.json verbs.{verb}(cli_command / parameters.properties)未声明")
    return contract


def remote_session_delivery() -> dict[str, Any]:
    """distribution.schema harness_semantics.remote_session_delivery(他机会话章程的拉取出口声明)。缺键 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (load_schema("distribution").get("harness_semantics") or {}).get("remote_session_delivery")
    if not isinstance(decl, dict) or decl.get("mode") != "pull" or decl.get("verb") != CHARTER_VERB \
            or not str(decl.get("host_placeholder") or "").strip():
        raise SchemaLoadError("distribution.schema.json harness_semantics.remote_session_delivery(mode=pull / "
                              f"verb={CHARTER_VERB} / host_placeholder)未声明")
    # AIPOS-F243 件②: 落盘段(land: harnesses / body_only_flag)与技能段(skills: verb / unpack)
    land, skills = decl.get("land"), decl.get("skills")
    if not isinstance(land, dict) or not isinstance(land.get("harnesses"), list) or not str(land.get("body_only_flag") or "").startswith("--"):
        raise SchemaLoadError("distribution.schema.json harness_semantics.remote_session_delivery.land(harnesses / body_only_flag)未声明")
    if not isinstance(skills, dict) or skills.get("verb") != SKILLS_VERB or not str(skills.get("unpack") or "").strip():
        raise SchemaLoadError("distribution.schema.json harness_semantics.remote_session_delivery.skills"
                              f"(verb={SKILLS_VERB} / unpack)未声明")
    return decl


def add_charter_arguments(parser: Any, verb: str = CHARTER_VERB) -> None:
    """argparse 参数由 verbs.schema <verb>.parameters 生成(命令参数只此一处声明; 缺省 lybra_charter, AIPOS-F243: lybra_skills 同用)。"""
    contract = charter_verb_contract(verb)
    params = contract["parameters"]
    required = set(params.get("required") or [])
    for name, spec in params["properties"].items():
        flag = "--" + name.replace("_", "-")
        kwargs: dict[str, Any] = {"help": str(spec.get("description") or ""), "required": name in required}
        if spec.get("type") == "boolean":
            kwargs["action"] = "store_true"
        elif name == "workspace_root":
            kwargs["type"] = Path
        elif name == "harness":  # 值域 = distribution.schema harness_semantics.kinds 的键(唯一推导口), 越界 = argparse 用法错
            from tools.aipos_cli.distribution_sync import declared_harness_kinds

            kwargs["choices"] = list(declared_harness_kinds())
        parser.add_argument(flag, **kwargs)


def _instance_role_context(
    governance_root: str | Path,
    *,
    role_class: str,
    instance: str | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    """实例 → 身份 / 角色类 / harness / 本角色该 harness 的分发条目(只读; `lybra charter` 与 `lybra skills` 同一判定, AIPOS-F243 件②
    由 instance_charter 抽出, 判序与拒因原文不变, 见 instance_charter)。返回 {gov, inst, view, identity, workstation, role_class, kind,
    distributions}。"""
    from tools.aipos_cli.custom_roles import UnknownRoleClass, resolve_role_to_class
    from tools.aipos_cli.distribution_sync import harness_distributions, harness_kind_declaration, workstation_harness
    from tools.aipos_cli.enrollment import instance_enrollment
    from tools.aipos_cli.workstation_wiring import declared_role_distributions

    gov = Path(governance_root).expanduser().resolve()
    if not (gov / "project.json").is_file():
        raise FileNotFoundError(f"{gov} 无 project.json(不是已建治理根); 出口: 在治理根下运行或给 --workspace-root <治理根>")
    inst = str(instance or "").strip()
    if not inst:
        if not is_enrolled_workstation(gov):
            raise CharterRefused(f"未给 --instance, 且治理根 {gov} 无 .lybra/role(无本治理根工位实例可取); 出口: 加 --instance <实例>")
        inst = str(workstation_identity(gov)["instance"])
    exit_enroll = ("出口: 先按接入向导 enroll 该实例(lybra onboarding guide), 或核对实例名(lybra roles enroll-where --instance <实例>)")
    view = instance_enrollment(gov, inst)  # AIPOS-F146: 实例身份与模式唯一判定(连接文件读不出 = ValueError 上抛, fail-closed)
    if not view["enrolled"]:
        raise CharterRefused(f"实例 {inst} 未在本治理根接入: {view['reason']}; {exit_enroll}")
    if view["governance_root_mode"]:
        # AIPOS-F146 件①: 无工位的已接入执行者(子 agent): 身份 = land 事件 role/mode/harness, 不要求工位、不读 .lybra/role
        try:
            identity = subagent_identity(gov, view)
        except WorkstationIdentityError as exc:
            raise CharterRefused(f"实例 {inst}(接入模式 {view['mode']})身份不可用: {exc}; 出口: 以同一模式重新 enroll 该实例") from exc
        workstation = gov
        default_kind = str(view["harness"] or "").strip()
        if not default_kind:
            raise CharterRefused(f"实例 {inst}(接入模式 {view['mode']})的 land 事件缺 harness=, 无从取章程条目; "
                                 "出口: 加 --harness <顾问会话 kind>, 或以同一模式重新 enroll 该实例")
    else:
        loc = view["workstation"]
        if not loc["found"]:
            raise CharterRefused(f"实例 {inst} 未在本治理根接入: {loc['reason']}; {exit_enroll}")
        if loc["transport"] != "local":
            raise CharterRefused(f"实例 {inst} 的工位在他机(land 事件 host={loc['host']} dir={loc['dir']}), 本机读不到其 .lybra/role; "
                                 "出口: 在该工位所在机运行本命令")
        workstation = Path(str(loc["dir"])).expanduser()
        try:
            # AIPOS-F140 件①: 按实例取记录(治理根多顾问实例各取其槽; 工位无槽 = 顶层, 实例不符拒因原文同修前)
            identity = workstation_identity(workstation, instance=inst)
        except WorkstationInstanceNotRegistered as exc:
            listed = f"; 本治理根已登记实例: {', '.join(exc.registered)}" if exc.slotted else ""
            raise CharterRefused(f"登记工位 {workstation} 的 .lybra/role 实例 = {exc.top_instance!r} ≠ {inst!r}"
                                 f"(工位已被别的实例接入{listed}); 出口: 核对实例名或重新 enroll") from exc
        except WorkstationIdentityError as exc:
            raise CharterRefused(f"实例 {inst} 的登记工位 {workstation} 身份不可用: {exc}; 出口: 重新 enroll 该实例") from exc
        if identity["instance"] != inst:
            raise CharterRefused(f"登记工位 {workstation} 的 .lybra/role 实例 = {identity['instance']!r} ≠ {inst!r}"
                                 "(工位已被别的实例接入); 出口: 核对实例名或重新 enroll")
        default_kind = ""
    try:
        actual_class = str(resolve_role_to_class(str(identity["role"]), gov, required=True))
    except UnknownRoleClass as exc:
        raise CharterRefused(f"实例 {inst} 的角色 {identity['role']!r} 解析不到角色类: {exc}") from exc
    if actual_class != role_class:
        raise CharterRefused(f"实例 {inst} 的角色类 = {actual_class!r}(角色 {identity['role']!r}) ≠ --role {role_class!r}; "
                             f"出口: --role {actual_class}")
    kind = str(harness or "").strip() or default_kind or str(workstation_harness(workstation, instance=inst)["kind"])
    harness_kind_declaration(kind)  # 不在声明 = ValueError(列出合法值)
    dists = harness_distributions(declared_role_distributions(str(identity["role"]), actual_class), kind)
    return {"gov": gov, "inst": inst, "view": view, "identity": identity, "workstation": workstation, "role_class": actual_class,
            "kind": kind, "distributions": dists}


def instance_charter(
    governance_root: str | Path,
    *,
    role_class: str,
    instance: str | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    """实例的渲染后章程(只读)。返回 {text, instance, role, role_class, harness, distribution_id, workstation, executor_mode, governance_root}
    (子 agent: workstation=None, executor_mode=land 事件 mode; 工位: executor_mode=None)。

    判序(任一不成立 = CharterRefused, 带出口): 实例(缺省 = 治理根 .lybra/role 的顶层实例)→ 本项目已接入(enrollment.instance_enrollment
    唯一判定; AIPOS-F146 件①: 其 land 事件 mode 为无工位模式(子 agent 执行者)= 身份取 subagent_identity(land 事件 role/mode/harness),
    harness 缺省 = land 事件 harness, 不要求工位, 下接角色类判定)→ 否则本治理根 enrollment_log 有其 land 事件
    (instance_enrollment 结果中的 workstation_location 定位)且工位在本机 → 工位 .lybra/role 有该实例的记录(workstation_identity(…, instance=)
    经分槽读口 read_role_record: 治理根多顾问实例取 instances.<实例> 槽, AIPOS-F140; 只读非秘密字段)
    → 角色解析出的类(custom_roles.resolve_role_to_class)== role_class → 本角色该 harness(缺省 = 工位 role 记录的 harness)恰有一条
    kind=charter 分发条目(与门清单同一构建器 workstation_wiring.declared_role_distributions)→ 母本 + charter_render_context → render_charter。
    声明/治理根坏 = 原异常上抛(ValueError / FileNotFoundError / SchemaLoadError, fail-closed)。"""
    from tools.aipos_cli.distribution_sync import _is_charter
    from tools.distribution_manifest import REPO_ROOT, get_product_commit

    rc = _instance_role_context(governance_root, role_class=role_class, instance=instance, harness=harness)
    gov, inst, view, identity, workstation = rc["gov"], rc["inst"], rc["view"], rc["identity"], rc["workstation"]
    actual_class, kind = rc["role_class"], rc["kind"]
    charters = [d for d in rc["distributions"] if _is_charter(d)]
    if not charters:
        raise CharterRefused(f"角色 {identity['role']!r}(类 {actual_class})在 harness={kind} 下无章程分发条目"
                             "(distribution.schema distributions[kind=charter, applies_to_roles, target.harness]); 无可输出")
    if len(charters) > 1:
        from tools.schema_loader import SchemaLoadError

        raise SchemaLoadError(f"角色类 {actual_class} 在 harness={kind} 下有多条章程分发条目 "
                              f"{[d['distribution_id'] for d in charters]}(须恰一条, 声明错误)")
    dist = charters[0]
    master_text = (REPO_ROOT / str(dist["source_path"])).read_text(encoding="utf-8")
    ctx = charter_render_context(gov, identity=identity, product_commit=get_product_commit(REPO_ROOT))
    return {
        "text": render_charter(master_text, ctx),
        "instance": inst,
        "role": identity["role"],
        "role_class": actual_class,
        "harness": kind,
        "distribution_id": dist["distribution_id"],
        "workstation": None if view["governance_root_mode"] else str(workstation),  # 子 agent 无工位
        "executor_mode": identity.get("executor_mode"),
        "governance_root": str(gov),
        # AIPOS-F187 件①: 开工稿(subagent_kickoff)同一身份判定的非秘密字段——工位根(子 agent = 治理根)、门地址、会话所在机(land 事件 host)
        "harness_root": str(identity["harness_root"]),
        "gate_url": str(ctx["gate_url"]),
        "session_host": view.get("host"),
    }


def remote_cli(cli_command: str) -> dict[str, Any]:
    """AIPOS-F244 件①: 给他机会话经 ssh 照抄执行的 lybra 命令头(唯一拼装): verbs.schema 的 cli_command(首词 lybra)首词换成治理根所在机
    lybra 稳定入口的绝对路径(唯一推导 workstation_wiring.stable_lybra_entry; 非登录 ssh 不加载 ~/.local/bin 进 PATH, 裸 lybra 找不到)。

    返回 {cli, entry, hint}: 入口都不可用 = cli 保留裸 lybra, hint 点名被跳过的候选与出口(装入口), 不猜路径。首词不是 lybra = SchemaLoadError。"""
    import shlex

    from tools.aipos_cli.deploy_runtime import ENTRY_NAME
    from tools.aipos_cli.workstation_wiring import stable_lybra_entry
    from tools.schema_loader import SchemaLoadError

    head, _sep, rest = str(cli_command).strip().partition(" ")
    if head != ENTRY_NAME:
        raise SchemaLoadError(f"cli_command {cli_command!r} 首词不是 {ENTRY_NAME}, 无从换成稳定入口")
    entry = stable_lybra_entry()
    if entry["path"] is None:
        hint = (f"治理根所在机未找到不依赖 PATH 的 {ENTRY_NAME} 入口(" + "; ".join(entry["skipped"]) + "), 本出口仍为裸 "
                f"{ENTRY_NAME}: 非登录 ssh 的 PATH 里没有它就报 command not found; 出口: 在治理根所在机 tools/lybra-deploy install-entry")
        return {"cli": str(cli_command).strip(), "entry": None, "hint": hint}
    return {"cli": " ".join(x for x in (shlex.quote(entry["path"]), rest) if x), "entry": entry["path"], "hint": ""}


def _workstation_declare_command(project: str, instance: str) -> str:
    """AIPOS-F244 件③: 他机视角治理根主机的声明命令原文(在治理根所在机运行; 候选值 = 本机主机名, 他机 ssh 别名不同则改; 不猜写 project.json)。"""
    import shlex
    import socket

    local = socket.gethostname()
    access = f"经 ssh {local} 在治理根所在机运行 lybra 命令(取章程与技能)"
    return (f"{remote_cli('lybra project set-workstation')['cli']} {shlex.quote(project)} --instance {shlex.quote(instance)} "
            f"--gate-ssh-alias {shlex.quote(local)} --material-access {shlex.quote(access)} --confirm")


def _pull_host(governance_root: str | Path, instance: str) -> dict[str, Any]:
    """拉取出口的治理根主机(charter_pull_command / skills_pull_command 同读; 声明 remote_session_delivery.host_source)。

    返回 {gov, host, hint}: host = project.json workstations.<实例>.gate_ssh_alias(唯一读取口 workspace_config.project_workstation;
    治理根尚无 project.json(向导先于建项目生成)或未声明 = None + 声明出口, 不猜主机)。
    AIPOS-F244 件③: 未声明时 hint 给可直接照抄的声明命令原文(候选值 = 治理根所在机主机名, _workstation_declare_command)。"""
    import shlex

    from tools.aipos_cli.workspace_config import WorkstationDeclarationError, project_workstation, read_project_json

    decl = remote_session_delivery()
    gov = Path(governance_root).expanduser()
    host: str | None = None
    hint = ""
    if (gov / "project.json").is_file():
        try:
            host = project_workstation(gov, instance)["gate_ssh_alias"]
        except WorkstationDeclarationError as exc:
            hint = f"主机未声明({exc.code}: {exc.reason})"
        project = str(read_project_json(gov).get("project") or "").strip() or gov.name
    else:
        hint = f"主机未声明(治理根 {gov} 尚未建项目)"
        project = gov.name
    if host is None:
        hint += (f"; 命令里的 {decl['host_placeholder']} 换成他机上指向治理根所在机的 ssh 别名, 或先声明(在治理根所在机运行; "
                 f"候选值 = 本机主机名, 他机 ssh 别名不同则改), 之后本出口带真实主机: "
                 f"{_workstation_declare_command(project, instance)}")
    return {"gov": gov, "host": host, "hint": hint, "host_text": shlex.quote(host) if host else str(decl["host_placeholder"])}


def remote_host_declaration_hint(governance_root: str | Path, instance: str, host: str | None) -> str | None:
    """AIPOS-F244 件③: 改登记 / 接入把实例会话登记到他机(host 非空且非本机)而 project.json workstations.<实例> 未声明时的一次性提示行
    (含可直接照抄的声明命令原文; 不猜写 project.json)。本机 / 未给主机 / 已声明 / 治理根无 project.json(非治理根, 无从判)= None。"""
    import socket

    if not str(host or "").strip() or str(host).strip() == socket.gethostname():
        return None
    gov = Path(governance_root).expanduser()
    if not (gov / "project.json").is_file():
        return None
    where = _pull_host(gov, instance)
    if where["host"] is not None:
        return None
    return f"提示: 实例 {instance} 的会话登记在他机 {str(host).strip()}; 他机会话拉取出口(lybra sync 的 pull 行): {where['hint']}"


def charter_pull_command(governance_root: str | Path, *, instance: str, role_class: str,
                         target_path: str | None = None) -> dict[str, Any]:
    """他机会话开局取章程的命令(唯一拼装; 声明 distribution.schema harness_semantics.remote_session_delivery)。

    返回 {command, local_command, host, host_declared, host_hint}: host 见 _pull_host。
    AIPOS-F243 件②: 给 target_path(章程落点相对会话目录的路径; 只给 remote_session_delivery.land.harnesses 内 harness 的件)= 另返回
    {target_path, land_command}: 在会话目录运行, 以 body_only_flag 取章程全文先写 <落点>.tmp 再改名(拉取失败不毁旧副本)。
    AIPOS-F244 件①: 经 ssh 的命令(command / land_command)里 lybra = 治理根所在机稳定入口绝对路径(remote_cli); local_command(在治理根
    所在机本机运行)仍为 cli_command 原文。入口不可用的原因并入 host_hint。"""
    import shlex

    decl = remote_session_delivery()
    cli = str(charter_verb_contract()["cli_command"]).strip()
    rcli = remote_cli(cli)
    where = _pull_host(governance_root, instance)
    gov = where["gov"]
    args = f"--role {shlex.quote(role_class)} --instance {shlex.quote(instance)}"
    local = f"cd {shlex.quote(str(gov))} && {cli} {args}"
    remote = f"cd {shlex.quote(str(gov))} && {rcli['cli']} {args}"
    hint = "; ".join(h for h in (where["hint"], rcli["hint"]) if h)
    # AIPOS-F187 件①: local_command = 在治理根所在机运行的同一命令(开工稿给本机会话的子 agent; 不另拼)
    out = {"command": f"ssh {where['host_text']} {shlex.quote(remote)}", "local_command": local, "host": where["host"],
           "host_declared": where["host"] is not None, "host_hint": hint}
    if target_path:
        rel = str(target_path).strip("/")
        parent = str(Path(rel).parent)
        tmp = shlex.quote(rel + ".tmp")
        body = f"{remote} {decl['land']['body_only_flag']}"
        out["target_path"] = rel
        out["land_command"] = (("" if parent in ("", ".") else f"mkdir -p {shlex.quote(parent)} && ")
                               + f"ssh {where['host_text']} {shlex.quote(body)} > {tmp} && mv {tmp} {shlex.quote(rel)}")
    return out


def skills_pull_command(governance_root: str | Path, *, instance: str, role_class: str) -> dict[str, Any]:
    """AIPOS-F243 件②: 他机会话开局取技能件的命令(唯一拼装; 声明 remote_session_delivery.skills): 在会话目录运行,
    `ssh <治理根主机> 'cd <治理根> && <lybra 稳定入口> skills --role <类> --instance <实例>' | tar -xf -`(AIPOS-F244 件①: remote_cli)。
    返回 {command, host, host_declared, host_hint}。"""
    import shlex

    decl = remote_session_delivery()
    rcli = remote_cli(str(charter_verb_contract(SKILLS_VERB)["cli_command"]).strip())
    where = _pull_host(governance_root, instance)
    remote = f"cd {shlex.quote(str(where['gov']))} && {rcli['cli']} --role {shlex.quote(role_class)} --instance {shlex.quote(instance)}"
    return {"command": f"ssh {where['host_text']} {shlex.quote(remote)} | {decl['skills']['unpack']}", "host": where["host"],
            "host_declared": where["host"] is not None, "host_hint": "; ".join(h for h in (where["hint"], rcli["hint"]) if h)}


def instance_skills(
    governance_root: str | Path,
    *,
    role_class: str,
    instance: str | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    """AIPOS-F243 件②: 实例在该 harness 下应得的技能件(只读; 判定同 instance_charter 的身份段 _instance_role_context)。

    文件集合 = 本角色本 harness 的 kind=skills 分发条目(门清单同一构建器 workstation_wiring.declared_role_distributions, 技能清单只此一份);
    每个文件读本产品树源文件, sha256 与清单不符 = ValueError(fail-closed)。返回 {instance, role, role_class, harness, files: [{member, data,
    distribution_id}]}(member = 条目 target.relative_path/<文件相对路径>)。无技能条目 = CharterRefused。"""
    import hashlib as _hashlib

    from tools.distribution_manifest import REPO_ROOT

    rc = _instance_role_context(governance_root, role_class=role_class, instance=instance, harness=harness)
    dists = [d for d in rc["distributions"] if d.get("kind") == "skills"]
    if not dists:
        raise CharterRefused(f"角色 {rc['identity']['role']!r}(类 {rc['role_class']})在 harness={rc['kind']} 下无技能分发条目"
                             "(distribution.schema distributions[kind=skills, applies_to_roles, target.harness]); 无可输出")
    files: list[dict[str, Any]] = []
    for dist in dists:
        base = str(dist.get("target_path") or "").strip("/")
        if not base:
            raise ValueError(f"技能分发条目 {dist.get('distribution_id')} 无 target.relative_path(落点相对路径), 声明错误")
        for f in dist.get("files") or []:
            src = REPO_ROOT / str(dist["source_path"]) / str(f["path"])
            data = src.read_bytes()
            if _hashlib.sha256(data).hexdigest() != f["sha256"]:
                raise ValueError(f"技能母本 {src} 与分发清单哈希不符(清单构建后被改动?), 拒出(fail-closed); 重跑本命令")
            files.append({"member": f"{base}/{f['path']}", "data": data, "distribution_id": dist["distribution_id"]})
    return {"instance": rc["inst"], "role": rc["identity"]["role"], "role_class": rc["role_class"], "harness": rc["kind"],
            "files": sorted(files, key=lambda x: x["member"])}


def skills_tar_bytes(files: list[dict[str, Any]]) -> bytes:
    """技能件 → tar 流(PAX; 只含普通文件, 0644, 成员路径 = 落点相对路径; 展开时由 tar 建父目录)。"""
    import io
    import tarfile
    import time

    buf = io.BytesIO()
    now = int(time.time())
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for f in files:
            info = tarfile.TarInfo(name=str(f["member"]))
            info.size, info.mode, info.mtime = len(f["data"]), 0o644, now
            tar.addfile(info, io.BytesIO(f["data"]))
    return buf.getvalue()


def run_skills_cli(args: Any) -> int:
    """`lybra skills` 薄壳: stdout 只出技能件 tar 流; 拒因 / 错误走 stderr, 退出码读 verbs.schema lybra_skills.exit_codes。"""
    import sys

    from tools.aipos_cli.aipos_cli import _find_repo_root_for_args
    from tools.aipos_cli.verb_contract import declared_exit_code
    from tools.schema_loader import SchemaLoadError

    try:
        if sys.stdout.isatty():
            raise CharterRefused("stdout 是终端(tar 流不上屏); 出口: 在会话目录管道给 tar 展开, 命令原文见 `lybra sync` 的 pull 行")
        gov = _find_repo_root_for_args(args)
        result = instance_skills(gov, role_class=str(args.role).strip(), instance=getattr(args, "instance", None),
                                 harness=getattr(args, "harness", None))
        data = skills_tar_bytes(result["files"])
    except CharterRefused as exc:
        print(f"lybra skills: 拒: {exc}", file=sys.stderr)
        return declared_exit_code(SKILLS_VERB, "refused")
    except (FileNotFoundError, SchemaLoadError, ValueError, OSError) as exc:
        print(f"lybra skills: {type(exc).__name__}: {exc}", file=sys.stderr)
        return declared_exit_code(SKILLS_VERB, "unreadable")
    sys.stdout.flush()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return declared_exit_code(SKILLS_VERB, "ok")


def run_charter_cli(args: Any) -> int:
    """`lybra charter` 薄壳: stdout 只出章程全文; 拒因 / 错误走 stderr, 退出码读 verbs.schema lybra_charter.exit_codes。"""
    import sys

    from tools.aipos_cli.aipos_cli import _find_repo_root_for_args
    from tools.aipos_cli.verb_contract import declared_exit_code
    from tools.schema_loader import SchemaLoadError

    try:
        # AIPOS-F144 件①: 治理根经 CLI 唯一薄壳(读写共用 resolve_governance_root: 全局/子命令级 --workspace-root > 环境变量 >
        # 所在治理根 > 工位声明 > 拒), 原本处自写的「显式 > 所在治理根 > 拒」退役(禁第二实现)
        gov = _find_repo_root_for_args(args)
        result = instance_charter(gov, role_class=str(args.role).strip(), instance=getattr(args, "instance", None),
                                  harness=getattr(args, "harness", None))
    except CharterRefused as exc:
        print(f"lybra charter: 拒: {exc}", file=sys.stderr)
        return declared_exit_code(CHARTER_VERB, "refused")
    except (FileNotFoundError, SchemaLoadError, ValueError, OSError) as exc:
        print(f"lybra charter: {type(exc).__name__}: {exc}", file=sys.stderr)
        return declared_exit_code(CHARTER_VERB, "unreadable")
    # AIPOS-F167 件③: 顾问章程开头显示「Lybra 未读更新」(四出口同一渲染 advisor_updates_cli.advisor_banner_lines; 无未读 = 不显示,
    # 章程全文不变); 审计/执行体章程不显示(其变化随章程渲染送达, AIPOS-F164)
    from tools.aipos_cli.advisor_updates import updates_declaration
    from tools.aipos_cli.advisor_updates_cli import advisor_banner_lines

    try:
        banner_audience = str(updates_declaration()["banner"]["audience"])
    except SchemaLoadError as exc:
        print(f"lybra charter: SchemaLoadError: {exc}", file=sys.stderr)
        return declared_exit_code(CHARTER_VERB, "unreadable")
    # AIPOS-F243 件②: --body-only = 只出章程全文(他机会话落盘副本与本机 sync 逐字节一致), 不加横幅
    body_only = bool(getattr(args, "body_only", False))
    banner = advisor_banner_lines(gov, result["instance"]) if result["role_class"] == banner_audience and not body_only else []
    if banner:
        sys.stdout.write("\n".join(banner) + "\n\n")
    sys.stdout.write(result["text"])
    return declared_exit_code(CHARTER_VERB, "ok")


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
