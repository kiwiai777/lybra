"""AIPOS-F73D — `lybra loop`: 顾问侧驱动器(Owner 信封授权下, 有界循环推进一张卡到 completed)。

一句话: 把顾问逐步敲 `next --run` 变成一条命令——产物落盘就自动推进, 直到 completed;
agent 步只等产物; 四出口、有界、fail-closed。
AIPOS-F95: 唯一例外——Owner 信封 launch_harnesses 授权该卡 harness 且条件全满足时, 等待前按声明模板在工位拉起一次 harness
(AIPOS-F110: 跨机工位经 ssh 同一分层拉起/清理, harness_launch remote transport)
进程(过程汇总为一行式进度, 产物就绪/超时/早退/中断即清进程组); 否则退回手工模式(工位敲 /go)。无守护/调度/心跳/常驻。

单一实现(禁第二推导核/第二哨兵/第二 claim 路径, 禁直调 board_adapter):
- 推导: next_resolver.derive_next_step(AIPOS-F71 唯一推导核)
- 执行: next_resolver.execute_derived_action(AIPOS-F73 `next --run` 同一执行体)
- 等待: agent_watch_fs.run_fs_watch(AIPOS-268/284 唯一哨兵, `--expect` + 就绪谓词=推导核可推导)
- 拉起: 本模块 plan_launch / LaunchedHarness(AIPOS-F95; 模板 enums.schema harness.launch, 授权 autonomy_policy.envelope_authorizes_launch,
  工位位置 enrollment.workstation_location(经 instance_enrollment, AIPOS-F146), 身份 charter_render.workstation_identity,
  kickoff = 工位 my-tasks --task-id <等待目标卡> 的 next_card.kickoff(AIPOS-F111: 按卡号取, 同工位多卡可各自拉起))
- 拉起前章程(AIPOS-F164): _launched_wait 起点 _charter_before_launch —— 判定 distribution_sync.charter_freshness(= `lybra sync --dry-run`
  同一实现), 修复 distribution_sync.sync_workstation_charter(= `lybra sync` 同一实现); check-workstation 章程项同一判定(check_charter)
- 信封: autonomy_policy(owner_autonomy_policy 族, `lybra envelope mint` 申领)
- 退出码/参数/允许动词集合/等待产物: schema/verbs.schema.json verbs.lybra_loop 一处声明, 本模块只读。
- 部署一致性(AIPOS-F152 件①): deploy_runtime.DeployGuard(声明 verbs.lybra_loop.deploy_consistency)——启动记下运行快照提交,
  每步推导前比对 current, 变了 = end_reason deploy_changed 干净结束(手工等待期经 run_fs_watch deploy_guard 每轮比对; 拉起等待期不打断)。
  AIPOS-F155 件③: 本 loop 自身 finalize 的部署经 DeployGuard.adopt_own_deploy 采纳为比对基线(_adopt_own_deploy), 不 deploy_changed。

每轮: 推导 → 若账务命令: 先过 aipos_cli argparse 解析(失败=exit 4 禁执行) → 执行 → 重推导;
若 agent 步(执行体在干活 / 已派审等审计体): 经 watch 有界等待产物(产物就绪判据=推导核), 落盘即回到推导;
closure 记录存在且治理已落账(AIPOS-F94 件①: 未落账先跑推导核派生的 N6 落账步 `lybra governance-commit --task-id`)→ exit 0。--max-steps 与 --max-wait 为硬上限; 任一出口非零带原文; token 永不上屏。

身份(AIPOS-F73E 件①, F73C 定案): 驱动方身份(--actor / 工位声明)只用于信封与 claim token; 派生账务命令(return/verdict/
finalize/close)的 --actor/--agent-instance 一律 = 该卡 claim 记录的认领实例(推导核 _claimer_instance 唯一实现), 无 claim
记录即 exit 4; 提交身份由门记进记录 submitted_by(transitions record_authenticity.submission_identity)。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from tools.aipos_cli.clock import utc_now
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, TextIO

from tools.aipos_cli.harness_launch import (  # AIPOS-F95: 拉起进程封装(无 sleep; 计时只用于 select 超时)
    LaunchedHarness,
    LoopInterrupted,
    TolerantOutput,
    signals_deferred as _signals_deferred,
    signals_raise_interrupt as _signals_raise_interrupt,
)
from tools.aipos_cli.stuck_command import StuckWatch
from tools.aipos_cli.verb_contract import declared_exit_code  # AIPOS-F101 件③: 退出码唯一读取口
from tools.aipos_cli.loop_run_record import LoopRunRecorder, LoopRunRecordError, model_label  # AIPOS-F169 model_label; AIPOS-F131: 运行记录 + 日志(唯一实现)
from tools.aipos_cli.controlled_execute import gate_landing_declaration, gate_landing_texts
from tools.aipos_cli.next_resolver import (
    STEP_TIMEOUT_EXIT,
    audit_blocked_declaration,
    candidate_fail_action_types,
    DRIVER_ACTOR_MISSING,
    REPO_ROOT,
    _action_type_for_command,
    _driver_actor,
    _driver_role_name,
    _find_task_in_queue,
    _read_frontmatter,
    _read_task_records,
    _transition_node,
    derive_next_step,
    driver_scope,
    execute_derived_action,
    auditor_artifact_watch,
    executor_artifact_watch,
    frontmatter_unreadable_stop,
    gate_unsettled,
    loop_step_timeout_seconds,
    repo_turn_watch,
    return_outcome_declaration,
)
from tools.aipos_cli.frontmatter import FrontmatterReadError
from tools.aipos_cli.two_phase_shell_factory import wait_for_running_action
from tools.aipos_cli.task_complexity import closure_state  # AIPOS-F209: 结案口径唯一判定(loop 结案出口)

LOOP_VERB = "lybra_loop"
DRIVER_ROLE = "advisor"
# 推导核标出的硬停动作: 产物已落盘但不合规(F78 件③) / 账务记录缺(F73E 件①: 无 claim 记录)——都不是"agent 还在干活", 禁空等, exit 4 点名
HARD_STOP_ACTIONS = frozenset({"artifact_invalid", "record_missing", "frontmatter_unreadable"})  # 驱动方角色(roles.schema advisor 持账务动词; 信封 agent_or_role 可写角色名或实例名)


# ---------------------------------------------------------------------------
# 声明读取(verbs.schema lybra_loop 一处)
# ---------------------------------------------------------------------------

def load_loop_contract(repo_root: Path | None = None) -> dict[str, Any]:
    """读 verbs.schema.json verbs.lybra_loop(退出码/参数默认/允许动词/等待产物)。缺声明 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    contract = (load_schema("verbs", repo_root or REPO_ROOT).get("verbs") or {}).get(LOOP_VERB)
    if not isinstance(contract, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB} 未声明")
    for key in ("exit_codes", "parameters", "envelope"):
        if key not in contract:
            raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.{key} 未声明")
    return contract


def exit_code_for(contract: dict[str, Any], outcome: str) -> int:
    """按出口名取退出码(唯一来源=声明; AIPOS-F101 件③ 委托唯一实现 verb_contract.exit_code_in)。"""
    from tools.aipos_cli.verb_contract import exit_code_in

    return exit_code_in(contract, outcome, LOOP_VERB)


def parameter_default(contract: dict[str, Any], name: str) -> Any:
    return ((contract.get("parameters") or {}).get("properties") or {}).get(name, {}).get("default")


_WAIT_LIMIT_MESSAGES = ("source_explicit", "source_default", "source_mode_default", "source_project", "timeout_subagent",
                        # AIPOS-F237 件②③: 全量推导抬高 / 到上限仍在干活续等
                        "source_full_runs", "full_runs_basis", "full_runs_unavailable", "extended", "extension_hard_cap", "extension_idle",
                        "reason_activity", "reason_run_long", "reason_idle")


def _positive_number(value: Any, *, allow_zero: bool = False) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (value >= 0 if allow_zero else value > 0))


def wait_limits_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F185 件①: verbs.schema lybra_loop.wait_limits(按执行方式的等交回缺省上限 + 人话文案)。缺 / 形不合 = SchemaLoadError。
    AIPOS-F237 件②③: + full_runs {margin_seconds ≥0, runs_branch / runs_main_baseline ≥0 整数} 与 extension {activity_window_seconds /
    step_seconds >0, hard_cap_factor ≥1}。"""
    from tools.schema_loader import SchemaLoadError
    from tools.aipos_cli.workspace_config import execution_declaration

    decl = contract.get("wait_limits")
    where = f"verbs.schema.json verbs.{LOOP_VERB}.wait_limits"
    modes = decl.get("by_execution_mode") if isinstance(decl, dict) else None
    msgs = decl.get("messages") if isinstance(decl, dict) else None
    full = decl.get("full_runs") if isinstance(decl, dict) else None
    ext = decl.get("extension") if isinstance(decl, dict) else None
    exec_keys = set(execution_declaration()["schema"])
    if (not isinstance(decl, dict) or decl.get("parameter") != "max_wait" or not isinstance(modes, dict)
            or any(not isinstance(rule, dict) or isinstance(rule.get("default"), bool) or not isinstance(rule.get("default"), (int, float))
                   or rule["default"] <= 0 or (rule.get("project_override") is not None and rule["project_override"] not in exec_keys)
                   for rule in modes.values())
            or not isinstance(msgs, dict) or any(not isinstance(msgs.get(k), str) or not msgs[k] for k in _WAIT_LIMIT_MESSAGES)
            or not isinstance(full, dict) or not _positive_number(full.get("margin_seconds"), allow_zero=True)
            or any(not isinstance(full.get(k), int) or isinstance(full.get(k), bool) or full[k] < 0 for k in ("runs_branch", "runs_main_baseline"))
            or not isinstance(ext, dict) or not all(_positive_number(ext.get(k)) for k in ("activity_window_seconds", "step_seconds"))
            or not _positive_number(ext.get("hard_cap_factor")) or ext["hard_cap_factor"] < 1):
        raise SchemaLoadError(f"{where} 未声明齐(parameter=max_wait / by_execution_mode.<方式>.default>0 与 project_override ∈ "
                              f"config.schema execution 键 / messages {list(_WAIT_LIMIT_MESSAGES)} / full_runs {{margin_seconds, runs_branch, "
                              "runs_main_baseline}} / extension {activity_window_seconds, step_seconds, hard_cap_factor≥1})")
    return decl


def full_runs_wait_floor(governance_root: Path, task_fm: dict[str, Any], decl: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F237 件②: 等交回上限的全量下限(唯一推导)= 全量次数 × 单次全量时限 + full_runs.margin_seconds。
    单次全量时限 = post_merge_regression.full_run_timeout(卡仓 = workspace_config.resolve_card_repo; 开工稿时限句与合并后回归同读);
    全量次数 = runs_branch(卡分支 tip)+ main 侧基线(post_merge_regression.audit_baseline: recorded = 0, 其余 = runs_main_baseline;
    与开工稿 main 侧基线现状同一判定)。未声明 runall_path = 0 次(seconds 0)。
    返回 {seconds, runs, full_run_seconds, baseline_status, basis}; 卡仓 / 声明读不出 = 异常原样上抛(调用方不抬上限并写原因)。只读。"""
    from tools.aipos_cli import post_merge_regression as pmr
    from tools.aipos_cli.workspace_config import resolve_card_repo

    rule, msgs = decl["full_runs"], decl["messages"]
    repo = resolve_card_repo(governance_root, task_fm)
    full = pmr.full_run_timeout(governance_root, repo)
    if not full["runall_path"]:
        return {"seconds": 0.0, "runs": 0, "full_run_seconds": None, "baseline_status": None,
                "basis": f"{full['contract']['source']} 未声明 runall_path(无全量可跑, 不抬上限)"}
    labels = pmr.baseline_state_labels()
    try:
        sha, _source = pmr.resolve_audit_sha(governance_root, None, repo)
        status = str(pmr.audit_baseline(governance_root, sha, repo)["status"])
        note = f"main {sha[:12]} {labels.get(status, status)}"
    except (ValueError, OSError) as exc:  # 查不出 = 按须自跑计(开工稿同口径: 查询失败不猜成已记录)
        status, note = "unavailable", f"main 侧基线查不出({exc})"
    baseline_runs = 0 if status == pmr.AUDIT_BASELINE_RECORDED else int(rule["runs_main_baseline"])
    runs = int(rule["runs_branch"]) + baseline_runs
    margin = float(rule["margin_seconds"])
    seconds = float(runs * int(full["timeout_seconds"])) + margin
    basis = str(msgs["full_runs_basis"]).format(seconds=seconds, runs=runs, full_run=float(full["timeout_seconds"]), margin=margin,
                                                baseline_runs=baseline_runs, baseline_note=note, full_run_basis=full["basis"])
    return {"seconds": seconds, "runs": runs, "full_run_seconds": int(full["timeout_seconds"]), "baseline_status": status, "basis": basis}


def loop_wait_limit(governance_root: Path, task_id: str, task_fm: dict[str, Any], *, contract: dict[str, Any],
                    explicit: float | None) -> tuple[float, str, str | None, dict[str, Any] | None]:
    """AIPOS-F185 件①(gap #187): 本次 loop 每次等交回的上限(唯一读取口)。返回 (秒, 来源说明, 本卡等交回执行方式, 全量推导 | None)。
    序: 显式 --max-wait > [本卡执行方式有 wait_limits.by_execution_mode 规则] project.json execution.<project_override> > 该规则 default
    > parameters.max_wait.default。执行方式判定 = loop_run_record.card_wait_execution_mode(与 loop status 下一动作同读); 声明读不出 /
    不合 = 不按执行方式放宽(行为同未声明), 原因写进来源说明(不吞)。
    AIPOS-F237 件②: 未显式给时再取 max(上述值, full_runs_wait_floor)——抬高时来源说明写推导依据; 推导不出 = 不抬, 原因进来源说明。"""
    from tools.schema_loader import SchemaLoadError
    from tools.aipos_cli.loop_run_record import card_wait_execution_mode
    from tools.aipos_cli.workspace_config import CardRepoUnresolved, ExecutionDeclarationError, project_subagent_max_wait

    decl = wait_limits_declaration(contract)
    msgs = decl["messages"]
    note = ""
    try:
        mode = card_wait_execution_mode(governance_root, task_id, task_fm)
    except (ExecutionDeclarationError, OSError, ValueError) as exc:
        mode, note = None, f"; 执行方式判不出, 不按执行方式放宽({type(exc).__name__}: {exc})"
    if explicit is not None:
        return float(explicit), str(msgs["source_explicit"]) + note, mode, None
    rule = (decl["by_execution_mode"].get(mode) or {}) if mode else {}
    if rule:
        override = project_subagent_max_wait(governance_root) if rule.get("project_override") else None
        if override is not None:
            base, source = float(override), str(msgs["source_project"])
        else:
            base, source = float(rule["default"]), str(msgs["source_mode_default"])
    else:
        base, source = float(parameter_default(contract, "max_wait")), str(msgs["source_default"]) + note
    try:
        floor = full_runs_wait_floor(governance_root, task_fm or {}, decl)
    except (CardRepoUnresolved, SchemaLoadError, OSError, ValueError) as exc:
        return base, source + "; " + str(msgs["full_runs_unavailable"]).format(error=f"{type(exc).__name__}: {exc}"), mode, None
    if floor["seconds"] > base:
        return float(floor["seconds"]), str(msgs["source_full_runs"]).format(base=base, base_source=source, basis=floor["basis"]), mode, floor
    return base, source, mode, floor


def wait_extension_decision(governance_root: Path, card: str, *, decl: dict[str, Any], last_event_at: str | None,
                            now: datetime, hard_deadline: datetime, max_wait: float, slack: float = 0.0) -> dict[str, Any]:
    """AIPOS-F237 件③: 拉起的进程(调用方已核仍存活)等到上限时是否续等(唯一判定)。返回 {extend: bool, kind: extend | hard_cap | idle,
    seconds, reason, line}。续等 = 最近一行输出距今 ≤ extension.activity_window_seconds 或 本卡 run-long 仍在跑(run_long.run_status
    判 running), 且未到硬上限(hard_deadline = 等待开始 + hard_cap_factor × max_wait; 距硬上限 ≤ slack(哨兵轮询间隔余量)即算已到);
    续等秒数 = min(step_seconds, 距硬上限)。只读。"""
    from tools.aipos_cli import run_long
    from tools.aipos_cli.loop_run_record import _parse_iso
    from tools.schema_loader import SchemaLoadError

    ext, msgs = decl["extension"], decl["messages"]
    window, factor = float(ext["activity_window_seconds"]), float(ext["hard_cap_factor"])
    hard_cap = factor * float(max_wait)
    seen = _parse_iso(last_event_at) if last_event_at else None
    idle = max(0.0, (now - seen).total_seconds()) if seen is not None else None
    running: list[str] = []
    run_long_note = ""
    try:
        running = [str(v.get("name")) for v in run_long.run_status(governance_root, card) if v.get("state") == run_long.STATE_RUNNING]
    except (run_long.RunLongError, SchemaLoadError, OSError, ValueError) as exc:  # 读不出 = 不算在跑(写明原因, 不吞)
        run_long_note = f"(run-long 状态读不出: {type(exc).__name__}: {exc})"
    reasons: list[str] = []
    if idle is not None and idle <= window:
        reasons.append(str(msgs["reason_activity"]).format(last_event_at=last_event_at, idle=round(idle), window=window))
    if running:
        reasons.append(str(msgs["reason_run_long"]).format(names=running))
    remaining = (hard_deadline - now).total_seconds()
    if not reasons:
        reason = str(msgs["reason_idle"]).format(idle=round(idle) if idle is not None else float("inf"), window=window,
                                                 run_long_note=run_long_note)
        return {"extend": False, "kind": "idle", "seconds": 0.0, "reason": reason,
                "line": str(msgs["extension_idle"]).format(reason=reason)}
    reason = "; ".join(reasons)
    if remaining <= max(0.0, float(slack)):
        return {"extend": False, "kind": "hard_cap", "seconds": 0.0, "reason": reason,
                "line": str(msgs["extension_hard_cap"]).format(hard_cap=hard_cap, max_wait=float(max_wait), factor=factor, reason=reason)}
    seconds = min(float(ext["step_seconds"]), remaining)
    return {"extend": True, "kind": "extend", "seconds": seconds, "reason": reason, "hard_cap": hard_cap, "line": ""}


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------

@dataclass
class LoopStep:
    index: int
    kind: str  # execute | wait | done
    node: str | None
    state: str | None
    card: str
    action_type: str = ""
    command: str = ""
    ok: bool = True
    exit_code: int = 0
    output: str = ""
    artifacts: list[str] = field(default_factory=list)
    message: str = ""
    shell_command: str = ""  # AIPOS-F90 件②: return/verdict 步 = 产物入口内部执行的薄壳命令(含产品填写的模型字段)
    launch: dict[str, Any] | None = None  # AIPOS-F95 件③: 等待步的拉起判定/结果(None = 非 agent 等待步)
    detail: str = ""  # AIPOS-F241 件①: 本步缘由一行(如 `runtime_evidence: <拒因原文>`), 进运行记录该步 detail(经 redact_progress)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "node": self.node,
            "state": self.state,
            "card": self.card,
            "action_type": self.action_type,
            "command": self.command,
            "shell_command": self.shell_command,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "output": self.output,
            "artifacts": list(self.artifacts),
            "message": self.message,
            "launch": self.launch,
            "detail": self.detail,
        }


@dataclass
class LoopResult:
    task_id: str
    outcome: str
    exit_code: int
    message: str
    envelope: str | None = None
    steps: list[LoopStep] = field(default_factory=list)
    missing_records: list[str] = field(default_factory=list)
    suggested_action: str = ""
    reason: str = ""  # AIPOS-F131: 结束原因(细于 outcome; 取值声明 verbs.schema lybra_loop.run_record.end_reasons, 空 = 同 outcome)
    run_record: str = ""  # AIPOS-F131: 本次运行记录 / 日志路径(产品给出)
    run_log: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "message": self.message,
            "envelope": self.envelope,
            "steps": [s.to_dict() for s in self.steps],
            "missing_records": list(self.missing_records),
            "suggested_action": self.suggested_action,
            "reason": self.reason or self.outcome,
            "run_record": self.run_record,
            "run_log": self.run_log,
        }


class _RunOutput:
    """AIPOS-F131 件③: loop 的输出口。人读行照旧上 stdout(TolerantOutput, 行为不变), 运行记录建好后同时写进记录旁的日志
    (LoopRunRecorder.log 逐行过 redact_progress)。拉起进程的一行式进度(含发言首行/工具首参)走 progress = 只上 stdout;
    其活动只以类别经 activity 进运行记录与日志(LaunchedHarness 按这两个可选口取用)。"""

    def __init__(self, stdout: Callable[[str], None]) -> None:
        self.progress = stdout
        self.recorder: LoopRunRecorder | None = None

    def __call__(self, line: str) -> None:
        self.progress(line)
        if self.recorder is not None:
            self.recorder.log(line)

    def activity(self, category: str) -> None:
        if self.recorder is not None:
            self.recorder.activity(category)


# ---------------------------------------------------------------------------
# 件③ 信封校验(复用 owner_autonomy_policy 族)
# ---------------------------------------------------------------------------

def find_envelope(
    governance_root: Path,
    *,
    task_id: str,
    task_fm: dict[str, Any],
    driver_actor: str,
    policy_id: str | None = None,
    now: datetime | None = None,
    driver_role: str | None = None,
    notes: list[str] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """在项目声明的信封目录(project.json paths.policies_root)找覆盖本卡与驱动方身份的有效 PreAuthorized 信封。

    AIPOS-F103 件④: 挑选唯一实现 = autonomy_policy.select_envelope(判据只有 match_claim_envelope 严格 AND: 有效/时间窗/
    agent_or_role 覆盖驱动方实例或 advisor 角色/task_selector 覆盖本卡/额度未尽), 本函数只组驱动方身份与判定对象。
    返回 (policy | None, 每个候选的未匹配原因)。
    AIPOS-F78B 件③: 驱动方身份集合 = {实例, 工位角色名(如自定义角色 ops-advisor), 角色类 advisor}——信封 agent_or_role 写其一即覆盖
    (门侧 _match_driver_envelope 同口径; AIPOS-F134 件①: 集合只由 autonomy_policy.driver_envelope_identities 构造, 门与 loop 同一函数)。AIPOS-F90 件①: 判定对象(审计卡 = 被审卡)经 envelope_subject, 与门同一规则。
    """
    from tools.aipos_cli.autonomy_policy import driver_envelope_identities, select_envelope
    from tools.aipos_cli.handoff_takeover import seat_identities

    task = _envelope_task(task_id, task_fm)
    return select_envelope(
        governance_root,
        # AIPOS-F134 件①: 驱动方身份集合唯一构造(门侧 _match_driver_envelope / _match_claim_envelope 同用); 受托的总顾问另借原项目顾问的身份(AIPOS-F353)
        identities=driver_envelope_identities(driver_actor, driver_role, DRIVER_ROLE)
        + seat_identities(governance_root, actor=driver_actor, task_id=task_id),
        task=task,
        policy_id=policy_id,
        now=now,
        notes=notes,  # AIPOS-F185 件③: 挑选说明(用了哪个信封 / 被它接替的旧信封)
    )


def _envelope_task(task_id: str, task_fm: dict[str, Any]) -> dict[str, Any]:
    """信封 / 项目授权的判定对象(find_envelope 与授权越界出口同一构造)。"""
    return {
        "task_id": task_id,
        "task_mode": str(task_fm.get("task_mode") or ""),
        "project": str(task_fm.get("project") or ""),
        "reviewed_task_id": str(task_fm.get("reviewed_task_id") or ""),
        # AIPOS-F134 件③: 信封 task_selector_lane_repo 判定对象(卡 lane; 解析唯一 workspace_config.resolve_card_repo, 经 envelope_subject)
        "lane": task_fm.get("lane") if isinstance(task_fm.get("lane"), dict) else {},
    }


def authorization_ending(governance_root: Path, *, task_id: str, task_fm: dict[str, Any], driver_actor: str, driver_role: str | None,
                         what: str, authorization_id: str | None = None, now: datetime | None = None) -> dict[str, Any] | None:
    """AIPOS-F224 件②: 项目常设授权越界出口——本项目有授权(authorization_id 给出 = 只核该一份)而不覆盖本卡与驱动方 = {reason(声明
    end_reason), message(越界维度 + 一次扩大授权命令), suggested_action(扩大命令), state(运行记录 envelope_state)}; 覆盖 / 项目无授权 = None。
    判定同 select_envelope(autonomy_policy.authorization_refusal → judge_project_authorization), 文案唯一渲染 authorization_refusal_message。"""
    from tools.aipos_cli.autonomy_policy import (
        judge_authorizations,
        authorization_refusal,
        authorization_refusal_message,
        driver_envelope_identities,
        project_authorization_declaration,
    )
    from tools.aipos_cli.handoff_takeover import seat_identities

    identities = driver_envelope_identities(driver_actor, driver_role, DRIVER_ROLE) + seat_identities(
        governance_root, actor=driver_actor, task_id=task_id)
    task = _envelope_task(task_id, task_fm)
    if authorization_id:
        found, failures = judge_authorizations(governance_root, [authorization_id], triples=identities, task=task, now=now or utc_now())
        refusal = failures[0] if found is None and failures else None
    else:
        refusal = authorization_refusal(governance_root, identities=identities, task=task, now=now)
    if refusal is None or not refusal.get("dimension"):
        return None
    rendered = authorization_refusal_message(governance_root, refusal, what=what, now=now)
    return {"reason": str(project_authorization_declaration()["end_reason"]), "message": rendered["message"],
            "suggested_action": rendered["command"], "state": rendered["state"], "authorization_id": refusal.get("authorization_id")}


def mint_hint(*, task_id: str, task_fm: dict[str, Any], driver_actor: str, now: datetime | None = None,
              governance_root: Path | None = None) -> str:
    """申领出口: 既有 `lybra envelope mint --confirm` 命令(AIPOS-F92 件①: 经门 owner_decision_record envelope 路径真实落盘;
    Owner 亲自敲, --connection-json 指向持 Owner 凭据的 connection.json), 参数按本卡填好可照抄。"""
    from tools.aipos_cli.autonomy_policy import envelope_renew_declaration, next_policy_id, render_mint_command

    now = now or utc_now()
    project = str(task_fm.get("project") or "project").strip() or "project"
    # AIPOS-F211 件②: 缺 task_mode 不补 "code"(缺省 = schema missing_default); 信封不限 task_mode(空 = 不写 --task-mode, 选择器同判缺值卡)
    task_mode = str(task_fm.get("task_mode") or "").strip()
    expires = (now + timedelta(days=int(envelope_renew_declaration()["renew_days"]))).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    # AIPOS-F166 件②: policy_id 不再写死 _1(10-12 实撞: 建议已用过的 <项目>_loop_1)——按该驱动方同前缀信封已有最大序号 +1
    policy_id = (next_policy_id(governance_root, identities={driver_actor, DRIVER_ROLE}, project=project)
                 if governance_root else f"pol_{project}_loop_1")
    return render_mint_command(policy_id=policy_id, agent_or_role=driver_actor, max_tasks=20, task_mode=task_mode, expires_at=expires,
                               decision_summary=f"loop envelope for {task_id}", governance_root=governance_root)


def _envelope_ending(governance_root: Path, envelope_id: str | None, *, task_id: str, task_fm: dict[str, Any], driver_actor: str,
                     driver_role: str | None, what: str, now: datetime | None = None) -> dict[str, Any] | None:
    """AIPOS-F166 件②(gap #152): 信封被拒时读门侧用量真相(autonomy_policy.envelope_usage, 与门 count_bound / 时间窗同一计数)判是否
    「额度用尽 / 已过期」。是 = {reason(envelope_exhausted|envelope_expired), message(用量/上限/到期 + 续签命令), suggested_action(续签命令),
    state(运行记录 envelope_state)}; 否(信封仍有效 / 缺 / 撤销等)= None, 调用方照旧出口。文案与结束原因名读声明 lybra_loop.envelope.renew。"""
    from tools.aipos_cli.autonomy_policy import (
        card_released_by_envelope,
        envelope_renew_declaration,
        envelope_usage,
        is_authorization,
        load_policy,
        renew_plan,
    )

    if not envelope_id:
        return None
    if is_authorization(load_policy(governance_root, envelope_id)):
        # AIPOS-F224 件②: 授权被拒 = 越界出口(点名维度 + 扩大授权), 不给信封续签
        return authorization_ending(governance_root, task_id=task_id, task_fm=task_fm, driver_actor=driver_actor, driver_role=driver_role,
                                    what=what, authorization_id=envelope_id, now=now)
    usage = envelope_usage(governance_root, envelope_id, now=now)
    if usage.get("state") not in ("exhausted", "expired"):
        return None
    if usage.get("state") == "exhausted" and card_released_by_envelope(governance_root, envelope_id, task_id):
        return None  # AIPOS-F192: 本卡链已由该信封放行 = 额度不拦本卡后续步骤, 拒因不是「用尽」, 照旧出口(不误导去续签)
    decl = envelope_renew_declaration()
    identities = {driver_actor, DRIVER_ROLE} | ({driver_role} if driver_role else set())
    plan = renew_plan(governance_root, usage, identities=identities, task_id=task_id, card_task_mode=str(task_fm.get("task_mode") or ""), now=now)
    head = decl["messages"][usage["state"]].format(policy_id=usage["policy_id"], used=usage["used"], max_tasks=usage["max_tasks"],
                                                    expires_at=usage["expires_at"], what=what)
    renew = decl["messages"]["renew"].format(next_policy_id=plan["next_policy_id"], policy_id=usage["policy_id"], command=plan["renew_command"])
    message = "\n".join([head, renew, plan["quota_line"]] + ([f"  注: {plan['note']}"] if plan["note"] else []))
    state = {k: usage.get(k) for k in ("policy_id", "state", "used", "max_tasks", "remaining", "expires_at")}
    state.update(plan)
    return {"reason": str(decl["end_reasons"][usage["state"]]), "message": message, "suggested_action": plan["renew_command"], "state": state}


# ---------------------------------------------------------------------------
# 前置一③ parser 夹具: 派生命令执行前先解析
# ---------------------------------------------------------------------------

def check_command_parses(command: str) -> tuple[bool, str]:
    """用 aipos_cli 的 argparse(build_parser)解析派生命令; 失败返回 (False, 原文)。"""
    from tools.aipos_cli.aipos_cli import build_parser

    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return False, f"shlex: {exc}"
    if not argv or argv[0] != "lybra":
        return False, f"派生命令须以 `lybra` 开头: {command}"
    parser = build_parser()
    parser.prog = "lybra"  # 报错原文以产品命令名出现, 不带调用方脚本名
    captured = io.StringIO()
    with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(io.StringIO()):
        try:
            parser.parse_args(argv[1:])
        except SystemExit as exc:
            text = captured.getvalue().strip()
            return False, text or f"argparse exit {exc.code}"
    return True, ""


# ---------------------------------------------------------------------------
# 等待产物(读 transitions N2.artifact / N4.audit_report 声明)
# ---------------------------------------------------------------------------

# AIPOS-F89 件① H9: 原 executor_artifact_patterns(无治理根时回退 N2.artifact.location)与 auditor_artifact_patterns
# (读 N4.audit_report.location_candidates, 写死 task_cards/{audit_task_id}/…)两份第二声明删除; 等待落点一律经
# next_resolver.executor_artifact_watch / auditor_artifact_watch(project.json paths.return_root / verdict_root + artifact_ingest 候选)。


def _watch_args(governance_root: Path, patterns: list[str], *, max_wait: float, interval: float) -> SimpleNamespace:
    """构造 `lybra agent watch --workspace-root <gov> --expect <p>... --timeout <max_wait> --interval <i>` 的参数对象(同一哨兵)。"""
    return SimpleNamespace(
        workspace_root=str(governance_root),
        expect=list(patterns),
        timeout=float(max_wait),
        interval=float(interval),
        events="expect",
        stream=False,
        run_log=None,
        end_pattern=None,
        stall_secs=None,
        health=None,
        pid_file=None,
        proc_pattern=None,
        session_dirs=None,
        worktree_path=None,
        unhealthy_cycles=2,
    )


def _supplementary_in_flight(governance_root: Path, task_id: str) -> bool:
    """AIPOS-F162 件②: 已结案卡是否有在途补充审计(唯一判定 audit_derivation.supplementary_in_flight)。"""
    from tools.aipos_cli.audit_derivation import supplementary_in_flight

    return supplementary_in_flight(governance_root, task_id) is not None


def _runtime_evidence_loop_declaration() -> dict[str, Any]:
    """AIPOS-F162 件①: transitions artifact_ingest.verdict.runtime_evidence.loop(派生动作名 / 拉起上限 / 结束原因)。缺 = SchemaLoadError。"""
    from tools.aipos_cli.artifact_ingest import runtime_evidence_declaration
    from tools.schema_loader import SchemaLoadError

    loop = runtime_evidence_declaration()["loop"]
    if (not loop.get("derivation_action") or not loop.get("exhausted_end_reason") or not isinstance(loop.get("relaunch_cap"), int)
            or not loop.get("declaration_invalid_action") or not loop.get("declaration_invalid_end_reason")):
        raise SchemaLoadError("transitions.schema.json artifact_ingest.verdict.runtime_evidence.loop(derivation_action/relaunch_cap/exhausted_end_reason/"
                              "declaration_invalid_action/declaration_invalid_end_reason)未声明")
    return loop


def _report_fingerprint(path: Any) -> str:
    """推导核点名的审计报告(evidence_rework action.path = 裁决入口所读同一份)当前内容 sha256; 无 / 不在 = 空串。"""
    import hashlib

    report = Path(str(path)) if path else None
    try:
        return hashlib.sha256(report.read_bytes()).hexdigest() if report is not None and report.is_file() else ""
    except OSError as exc:
        return f"unreadable:{type(exc).__name__}"


def _landing(governance_root: Path, task_id: str) -> dict[str, Any] | None:
    """落账判据(governance_commit.task_landing 唯一实现); 读失败 = None(交推导核按拒因出口, 不在此吞成已落账)。"""
    import subprocess

    from tools.aipos_cli.governance_commit import task_landing

    try:
        return task_landing(governance_root, task_id)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# AIPOS-F95 件③ 拉起薄函数: 信封 launch_harnesses 授权 + 条件全满足 → 等待前在本机工位拉起一次 harness 进程;
# 否则退回手工模式(工位敲 /go)。无守护/调度/心跳/常驻: 进程只活在本次等待内, 等待结束(就绪/超时/早退/中断)即清进程组。
# 声明: verbs.schema lybra_loop.launch(宽限/终止/stderr 末尾/进度截断/手工提示)、enums.schema harness.launch(argv 模板)、
# enums.schema workstation_transport(工位位置 transport); 授权判据 autonomy_policy.envelope_authorizes_launch(唯一实现)。
# ---------------------------------------------------------------------------

_LAUNCH_KEYS = ("grace_seconds", "terminate_wait_seconds", "stderr_tail_lines", "progress_max_chars", "manual_hint")


def launch_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """verbs.schema lybra_loop.launch。缺键 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    decl = contract.get("launch")
    if not isinstance(decl, dict) or any(k not in decl for k in _LAUNCH_KEYS):
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch 未声明齐 {list(_LAUNCH_KEYS)}")
    return decl


def resume_prompt_template(decl: dict[str, Any]) -> str:
    """AIPOS-F171B 件②: verbs.schema lybra_loop.launch.resume.prompt(须含 {artifact})。缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    prompt = (decl.get("resume") or {}).get("prompt") if isinstance(decl.get("resume"), dict) else None
    if not isinstance(prompt, str) or "{artifact}" not in prompt:
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.resume.prompt 未声明(须为含 {{artifact}} 的串)")
    return prompt


@dataclass
class LaunchPlan:
    """一次等待的拉起判定。refusal 非空 = 不拉起(退回手工, 等待提示 = manual_hint)。"""

    card: str
    harness: str = ""
    instance: str = ""
    location: dict[str, Any] = field(default_factory=dict)
    manual_hint: str = ""
    refusal: str = ""
    argv: list[str] = field(default_factory=list)
    cwd: str = ""
    events: str = ""
    kickoff: str = ""
    remote: dict[str, Any] = field(default_factory=dict)  # AIPOS-F110: transport=remote 时 {host, dir, identity_source}
    privilege_guard: dict[str, Any] = field(default_factory=dict)  # AIPOS-F165 件③: harness_launch.privilege_guard_state 判定
    model: dict[str, Any] = field(default_factory=dict)  # AIPOS-F169: {model(None = 不传 --model), source, role}(pi_model_for_role 判定)
    # AIPOS-F171B 件②: 固定会话 id(harness 模板 session 声明; 空 = 不固定、不续接)/ 续接上限(project.json launch_resume_max)/ 续接指令模板
    session_id: str = ""
    resume_max: int = 0
    resume_prompt: str = ""
    unset_env: list[str] = field(default_factory=list)  # AIPOS-F352: 起进程时去掉的环境变量(模板 subagent_launch.unset_env)
    single_try: bool = False  # AIPOS-F352: 自动拉起的子 agent(本机, 没有工位): 只起一次, 不续接、不重试
    resumed_session: bool = False  # AIPOS-F180B / F231: 本计划 = 续接已有会话(修报告头), 开局已在会话里, 不再做开局体积估算

    def append_kickoff_note(self, note: str) -> None:
        """AIPOS-F162 件①: 开工提示后附一段(拒因补做); argv 中整参数 kickoff 同步替换(跨机 kickoff 经 stdin 读 self.kickoff)。"""
        old = self.kickoff
        self.kickoff = f"{old}\n\n{note}" if old else note
        self.argv = [self.kickoff if a == old else a for a in self.argv]

    def resumed(self, prompt: str) -> "LaunchPlan":
        """AIPOS-F171B 件②: 同会话续接的拉起计划——同一 argv 模板与会话 id, 整参数 kickoff 换成续接指令(跨机经 stdin 读 kickoff)。"""
        import dataclasses

        old = self.kickoff
        return dataclasses.replace(self, kickoff=prompt, argv=[prompt if a == old else a for a in self.argv])

    def fresh_session(self, session_id: str, kickoff: str) -> "LaunchPlan":
        """AIPOS-F240: 新会话重拉的拉起计划——同一 argv 模板, 会话 id 换成新 id(整参数或跨机命令串里的会话 id 都换), 整参数 kickoff 换成
        新开工稿(跨机经 stdin 读 kickoff)。不再是续接(resumed_session = False)。"""
        import dataclasses

        old_kickoff, old_session = self.kickoff, self.session_id
        argv = [kickoff if a == old_kickoff else (a.replace(old_session, session_id) if old_session else a) for a in self.argv]
        return dataclasses.replace(self, kickoff=kickoff, argv=argv, session_id=session_id, resumed_session=False)

    def to_dict(self) -> dict[str, Any]:
        return {"card": self.card, "harness": self.harness, "instance": self.instance, "launched": not self.refusal,
                "refusal": self.refusal, "manual_hint": self.manual_hint if self.refusal else "",
                "workstation": self.location.get("dir"), "host": self.location.get("host"),
                "transport": self.location.get("transport"), "privilege_guard": dict(self.privilege_guard),
                "model": dict(self.model) or None, "session_id": self.session_id or None, "resume_max": self.resume_max}


class CardHarnessUnresolved(ValueError):
    """AIPOS-F211 件③: 卡面无 harness 且本卡执行方式 = 子 agent, 而执行者实例无子 agent 模式接入登记(harness 不可得, 不猜)。"""


def card_harness(task_fm: dict[str, Any], governance_root: Path | None = None, *, task_id: str = "",
                 audit_card: bool | None = None) -> str:
    """卡的 harness 唯一推导(声明 card.schema intent_face.harness.default_rule; loop 拉起 / lybra kickoff 时限句 / 报告模型字段定位器 /
    Owner 收件箱拉起授权建议同读)。卡面值优先; 缺 = AIPOS-F211 件③(F208 P1-5)由本卡执行方式推出(唯一判定
    workspace_config.card_execution_mode; audit_card 缺省经 audit_derivation.is_audit_card 判, 审计卡恒 pi):
      - pi = "pi";
      - 子 agent = AIPOS-F235 件③: 派发顾问(卡面 created_by / draft_created_by)当前登记的 harness, 兜底 = 该执行者实例(卡面 assigned_to,
        缺 = 声明 subagent_executor)子 agent 模式接入登记记下的顾问会话 harness(唯一判定 enrollment.dispatch_harness, 与起草缺省
        draft_writer.apply_execution_defaults 同一来源); 都无 = CardHarnessUnresolved;
      - 项目未声明 execution(或未给 governance_root)= card.schema intent_face.harness.default_by_task_mode[task_mode]
        (缺 task_mode = enums.schema task_mode.missing_default.key, 唯一兜底 next_resolver._task_mode_entry)。
    执行方式声明形不合 = ExecutionDeclarationError(ValueError)上抛; 缺省表缺条目 = SchemaLoadError。"""
    from tools.aipos_cli.machine_zone import default_harness_for_task_mode

    face = str(task_fm.get("harness") or "").strip()
    if face:
        return face
    if governance_root is not None:
        from tools.aipos_cli.audit_derivation import is_audit_card
        from tools.aipos_cli.workspace_config import EXECUTION_MODE_PI, card_execution_mode, project_execution, project_execution_routing

        execution = project_execution(Path(governance_root))
        routing = project_execution_routing(Path(governance_root))
        if audit_card is None:
            audit_card = is_audit_card(task_id or str(task_fm.get("task_id") or ""), task_fm)
        mode = card_execution_mode(execution, task_fm, audit_card=bool(audit_card), routing=routing)
        if mode == EXECUTION_MODE_PI:
            return EXECUTION_MODE_PI
        if mode is not None:
            from tools.aipos_cli.enrollment import card_dispatch_advisor, dispatch_harness

            instance = str(task_fm.get("assigned_to") or "").strip() or str((execution or {}).get("subagent_executor") or "").strip()
            harness = str(dispatch_harness(Path(governance_root), advisor=card_dispatch_advisor(task_fm), executor=instance or None)["harness"]
                          or "").strip()
            if not harness:
                raise CardHarnessUnresolved(
                    f"卡面无 harness, 本卡执行方式 = {mode}(project.json execution), 派发顾问 {card_dispatch_advisor(task_fm) or '(无)'} 无登记 harness, "
                    f"执行者实例 {instance or '(无)'} 亦无子 agent 模式接入登记(land 事件无 harness=), harness 不可推导。出口: lybra queue amend "
                    "给卡补 harness(claude-code|codex), 或 lybra roles redeclare 登记顾问 harness, 或按 "
                    "lybra onboarding guide --executor-mode subagent 重接入该实例")
            return harness
    return default_harness_for_task_mode(str(task_fm.get("task_mode") or ""))


def _wait_instance(governance_root: Path, card: str, task_fm: dict[str, Any]) -> str:
    """等待目标卡该由哪个实例干活(AIPOS-F308: 唯一推导 = claim_identity.effective_claim_identity——本轮补正 > 本轮 claim 记录 > 卡面
    claimed_by / agent_instance / assigned_to; 审计卡 / 执行卡同一口径, 无可推导 = "")。"""
    from tools.aipos_cli.claim_identity import effective_claim_identity

    return str(effective_claim_identity(governance_root, card, task_fm, allow_card_fallback=True)["instance"] or "").strip()


def wait_instance_is_subagent(governance_root: Path, card: str, task_fm: dict[str, Any]) -> bool:
    """AIPOS-F157 件③(gap #125): 等待目标实例(_wait_instance)是无工位的子 agent 执行者——判定只经 enrollment.instance_enrollment
    (governance_root_mode, AIPOS-F146 唯一判定)。plan_launch 的开工提示与 loop_run_record.run_execution_mode 的顾问下一动作同读此判定,
    子 agent 执行者的等待 / 等交回超时一律子 agent 口径(不出工位 /go)。实例为空 / 接入登记读不出 = False(按既有口径, 不猜)。"""
    from tools.aipos_cli.enrollment import instance_enrollment
    from tools.schema_loader import SchemaLoadError

    instance = _wait_instance(governance_root, card, task_fm)
    if not instance:
        return False
    try:
        return bool(instance_enrollment(governance_root, instance)["governance_root_mode"])
    except (ValueError, OSError, SchemaLoadError):
        return False


def _render_manual_hint(decl: dict[str, Any], *, harness: str, instance: str, location: dict[str, Any],
                        subagent: bool = False, card: str = "") -> str:
    """手工模式等待提示(声明 verbs.schema lybra_loop.launch.manual_hint 唯一来源)。AIPOS-F146 件②: subagent = 等待目标实例为无工位的
    子 agent 执行者(instance_enrollment governance_root_mode)→ manual_hint.subagent(顾问派子 agent 按卡执行并写交回, 非工位 /go)。"""
    from tools.schema_loader import SchemaLoadError

    hints = decl["manual_hint"]
    if subagent:
        if not isinstance(hints.get("subagent"), str) or not hints["subagent"]:
            raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.manual_hint.subagent 未声明")
        template = str(hints["subagent"])
    elif location.get("found") and location.get("transport") == "local":
        template = str(hints["local"])
    elif location.get("found"):
        template = str(hints["remote"])
    else:
        template = str(hints["unlocated"])
    values = {"dir": str(location.get("dir") or ""), "host": str(location.get("host") or ""), "harness": harness or "(未知 harness)",
              "instance": instance or "(未知实例)", "reason": str(location.get("reason") or ""), "card": card or "(未知卡)"}
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template


def workstation_kickoff(governance_root: Path, workstation: str, card: str, *,
                        remote: bool = False, instance: str = "") -> tuple[str, str]:
    """该工位 `my-tasks --workstation <dir> --task-id <等待目标卡> --json` 的 next_card.kickoff(与工位 `/go <卡号>` 同一产品输出,
    进程内同一 CLI 实现)。

    AIPOS-F111 件①: 按卡号取开工提示——只核验等待目标卡这一张(判据 next_resolver.kickoff_refusal, 与 /go <卡号> 同一判据:
    非 claimed/非本实例认领/已结案/产物已交 → 拒), 不再要求该卡是工位 next_card 选卡结果, 同一工位同时在办多张卡可各自拉起。
    返回 (kickoff, refusal): 产品拒因(原样转述) / kickoff 空 / 工位治理根 ≠ 本治理根 / 产品输出与指向不一致 = refusal 非空。

    AIPOS-F110 件②: remote=True = 跨机工位(门机读不到远端工位目录): 身份 = land 事件实例 → 同一 CLI
    `--workspace-root <本治理根> my-tasks --actor <实例> --task-id <卡> --remote-workstation --json`(同一 kickoff_refusal /
    选卡 / 开工提示渲染单源, 产品附门机材料段), 本函数不另渲染、不另判。"""
    from tools.aipos_cli.aipos_cli import main as cli_main

    if remote:
        argv = ["--workspace-root", str(governance_root), "my-tasks", "--actor", instance, "--task-id", card,
                "--remote-workstation", "--json"]
    else:
        argv = ["my-tasks", "--workstation", workstation, "--task-id", card, "--json"]
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli_main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    if rc != 0:
        return "", f"工位 my-tasks --task-id {card} 失败(exit {rc}): {err.getvalue().strip()[-300:]}"
    try:
        data = json.loads(out.getvalue())
    except ValueError as exc:
        return "", f"工位 my-tasks --task-id {card} 输出非 JSON: {exc}"
    if not remote:
        ws_root = str((data.get("workstation") or {}).get("governance_root") or "")
        if not ws_root or Path(ws_root).resolve() != Path(governance_root).resolve():
            return "", f"工位治理根 {ws_root or '(未解析)'} ≠ 本 loop 治理根 {governance_root}"
    elif str(data.get("actor") or "") != instance:
        return "", f"my-tasks --actor {instance} 输出 actor={data.get('actor')}, 与 land 事件实例不一致"
    next_card = data.get("next_card")
    if not isinstance(next_card, dict):
        excluded = [e for e in (data.get("next_card_excluded") or []) if isinstance(e, dict)]
        reasons = "; ".join(f"{e.get('task_id')} {e.get('code')}: {e.get('reason')}" for e in excluded)
        return "", f"工位 my-tasks --task-id {card} 拒开工({reasons or '产品未给出拒因'})"
    if str(next_card.get("task_id") or "") != card:  # --task-id 只核验这一张; 不等 = 产品输出与指向不一致(fail-closed)
        return "", f"工位 my-tasks --task-id {card} 返回 next_card={next_card.get('task_id')}, 与指向不一致"
    kickoff = next_card.get("kickoff")
    if not isinstance(kickoff, str) or not kickoff.strip():
        return "", f"工位 my-tasks --task-id {card} next_card 缺 kickoff"
    return kickoff, ""


def executor_mode_facts(governance_root: Path, card: str, fm: dict[str, Any]) -> dict[str, Any]:
    """等待目标卡的执行者事实(plan_launch 拉起判定前段, 抽出供 AIPOS-F275 例行拒重拉的执行体种类同读, 禁第二实现):
    harness(card_harness 唯一推导; 推不出 = harness_error)、instance(_wait_instance)、location(instance_enrollment 的 workstation)、
    subagent(实例接入模式 governance_root_mode, AIPOS-F146)、enrollment_mode、by_declaration(本卡执行方式 = subagent, AIPOS-F156 件①)。"""
    from tools.aipos_cli.audit_derivation import is_audit_card
    from tools.aipos_cli.enrollment import instance_enrollment
    from tools.aipos_cli.workspace_config import ExecutionDeclarationError, card_execution_mode, project_execution, project_execution_routing
    from tools.schema_loader import SchemaLoadError

    facts: dict[str, Any] = {"harness": "", "harness_error": "", "instance": "", "location": {}, "subagent": False,
                             "enrollment_mode": "", "by_declaration": False}
    try:
        # AIPOS-F211 件③: 缺省由本卡执行方式推出(card_harness 唯一推导, 与收件箱授权建议 / kickoff 同读)
        facts["harness"] = card_harness(fm, governance_root, task_id=card)
    except (SchemaLoadError, ValueError, OSError) as exc:
        facts["harness_error"] = str(exc)
    facts["instance"] = _wait_instance(governance_root, card, fm)
    try:
        # AIPOS-F146 件②: 实例身份与模式只经 instance_enrollment 一处判定; 工位位置 = 其结果中的 workstation_location(同一读取口)
        if facts["instance"]:
            view = instance_enrollment(governance_root, facts["instance"])
            facts["subagent"], facts["enrollment_mode"] = bool(view["governance_root_mode"]), str(view.get("mode") or "")
            facts["location"] = view["workstation"]
        else:
            facts["location"] = {"found": False, "reason": f"{card} 无 assigned_to/认领实例"}
    except (ValueError, OSError, SchemaLoadError) as exc:
        facts["location"] = {"found": False, "reason": f"工位位置读取失败: {exc}"}
    # AIPOS-F156 件①: 本卡执行方式(只读 F143 声明, workspace_config.card_execution_mode 唯一判定)= 子 agent 时, 开工提示同为子 agent 口径
    # (执行者实例无子 agent 接入登记也不出「在工位敲 /go」的 pi 口径); 声明读不出 / 不合 = 不据声明改口径, 照接入模式判定
    try:
        facts["by_declaration"] = card_execution_mode(project_execution(governance_root), fm,
                                                      audit_card=is_audit_card(card, fm),
                                                      routing=project_execution_routing(governance_root)) == "subagent"
    except (ExecutionDeclarationError, OSError, ValueError):
        facts["by_declaration"] = False
    return facts


def relaunch_executor_kind(governance_root: Path, card: str) -> dict[str, Any]:
    """AIPOS-F275 件③: 例行拒修法文案的执行体种类(loop status 同读; 不连门、不起进程)——事实同 plan_launch(executor_mode_facts):
    子 agent(接入模式或本卡执行方式)= subagent; 卡 harness 有 launch 模板(enums.schema harness.launch)= launchable; 无模板 = manual;
    卡找不到 / 读不出 / harness 推不出 = unknown(调用方按现行修法, 不猜)。返回 {kind, harness, instance, reason}。"""
    from tools.aipos_cli.autonomy_policy import launchable_harnesses
    from tools.schema_loader import SchemaLoadError

    out = {"kind": "unknown", "harness": "", "instance": "", "reason": ""}
    task_path, _queue = _find_task_in_queue(governance_root, card)
    if not task_path:
        return {**out, "reason": f"队列中找不到 {card}"}
    try:
        fm = _read_frontmatter(task_path)
    except FrontmatterReadError as exc:
        return {**out, "reason": str(exc)}
    facts = executor_mode_facts(governance_root, card, fm)
    out.update(harness=facts["harness"], instance=facts["instance"])
    if facts["subagent"] or facts["by_declaration"]:
        return {**out, "kind": "subagent"}
    if facts["harness_error"]:
        return {**out, "reason": facts["harness_error"]}
    try:
        template = launchable_harnesses().get(facts["harness"])
    except SchemaLoadError as exc:
        return {**out, "reason": f"harness 声明读取失败: {exc}"}
    launchable = bool(template) and isinstance(template.get("argv"), list) and bool(template["argv"])
    return {**out, "kind": "launchable" if launchable else "manual"}


def plan_launch(governance_root: Path, card: str, *, policy: dict[str, Any] | None, no_launch: bool,
                decl: dict[str, Any], already_launched: set[str], resume_session: str = "",
                resume_kickoff: str = "") -> LaunchPlan:
    """拉起判定(全部条件 AND, 任一不满足 = refusal + 手工提示)。只读, 不起进程。
    AIPOS-F180B item 2: resume_session = resume that recorded fixed session with resume_kickoff as the instruction (report-header
    fix, verbs.schema lybra_loop.launch.report_fix); only the workstation kickoff and the once-per-run rule are skipped."""
    import shutil

    from tools.aipos_cli.autonomy_policy import envelope_authorizes_launch, launchable_harnesses
    from tools.aipos_cli.charter_render import WorkstationIdentityError, workstation_identity
    from tools.schema_loader import SchemaLoadError

    plan = LaunchPlan(card=card)
    task_path, _queue = _find_task_in_queue(governance_root, card)
    if not task_path:
        plan.refusal = plan.manual_hint = f"队列中找不到 {card}"
        return plan
    try:
        fm = _read_frontmatter(task_path)
    except FrontmatterReadError as exc:
        # AIPOS-F100 件②: 卡读不出 = 不拉起(手工模式点名拒因), 不按空卡面猜 harness/实例
        plan.refusal = plan.manual_hint = str(exc)
        return plan
    facts = executor_mode_facts(governance_root, card, fm)  # AIPOS-F275: 与例行拒重拉的执行体种类判定同一实现
    plan.harness, plan.instance, plan.location = facts["harness"], facts["instance"], facts["location"]
    if facts["harness_error"]:
        plan.refusal = f"卡 harness 不可推导: {facts['harness_error']}"
    subagent, by_declaration = facts["subagent"], facts["by_declaration"]
    from tools.aipos_cli.audit_derivation import is_audit_card
    from tools.aipos_cli.workspace_config import ExecutionDeclarationError

    plan.manual_hint = _render_manual_hint(decl, harness=plan.harness, instance=plan.instance, location=plan.location,
                                           subagent=subagent or by_declaration, card=card)
    if subagent or by_declaration:  # AIPOS-F284: 能力例外卡 = 手工提示写明主机与所需能力(在该主机顾问会话派子 agent, 图形会话终端内执行)
        from tools.aipos_cli.execution_division import capability_line
        from tools.aipos_cli.i18n import resolve_language

        try:
            cap_hint = capability_line(governance_root, {**fm, "task_id": card}, kind="manual_hint", instance=plan.instance,
                                       lang=resolve_language())
        except ValueError as exc:  # 卡面能力声明 / 执行声明形坏 = 不拉起, 拒因原文(fail-closed)
            plan.refusal = plan.manual_hint = f"{plan.manual_hint}; AIPOS-F284: {exc}"
            return plan
        if cap_hint:
            plan.manual_hint = f"{plan.manual_hint}; {cap_hint}"
    if (subagent or by_declaration) and not plan.refusal and not cap_hint and not is_audit_card(card, fm):
        if _plan_subagent_launch(governance_root, plan, {**fm, "task_id": card}, policy=policy, decl=decl,
                                 blocked="--no-launch" if no_launch else f"{card} 本次运行已拉起过" if card in already_launched else ""):
            return plan
    if subagent:  # 无工位可拉起: 不拉起, 等待提示 = 顾问派子 agent(信封是否授权拉起均同)
        plan.refusal = plan.refusal or f"实例 {plan.instance} 为子 agent 执行者(接入模式 {facts['enrollment_mode']}, 无工位), loop 不拉起"
    elif by_declaration:
        plan.refusal = plan.refusal or "本卡执行方式 = 顾问派子 agent(project.json execution, AIPOS-F143), loop 不拉起"

    def refuse(reason: str) -> LaunchPlan:
        plan.refusal = plan.refusal or reason
        return plan

    if plan.refusal:
        return plan
    if no_launch:
        return refuse("--no-launch")
    if card in already_launched and not resume_session:
        return refuse(f"本次 loop 运行已拉起过 {card}, 不自动重试(重跑 loop = 显式再拉起)")
    plan.resumed_session = bool(resume_session)
    try:
        template = launchable_harnesses().get(plan.harness)
    except SchemaLoadError as exc:
        return refuse(f"harness 声明读取失败: {exc}")
    if not template or not isinstance(template.get("argv"), list) or not template["argv"]:
        return refuse(f"harness {plan.harness} 无 launch 模板(enums.schema harness.launch=null, 只支持手工)")
    authorized, why = envelope_authorizes_launch(policy, plan.harness)
    if not authorized:
        # AIPOS-F309 件②: 项目授权缺拉起授权 = 手工提示附精确补授出口(grant extend --launch-harness, 渲染唯一 autonomy_policy.launch_grant_fix_hint);
        # 拒因原文不变(F95 口径), 出口经 manual_hint 进 loop 输出 / 运行记录 hint / loop status 下一动作。旧信封不附(出口仍是信封续签)。
        from tools.aipos_cli.autonomy_policy import launch_grant_fix_hint

        fix = launch_grant_fix_hint(policy, plan.harness)
        if fix:
            plan.manual_hint = f"{plan.manual_hint}; {fix}" if plan.manual_hint else fix
        return refuse(why)
    if not plan.location.get("found"):
        return refuse(f"工位位置定位不到: {plan.location.get('reason')}")
    if not plan.location.get("supported"):
        return refuse(f"transport {plan.location.get('transport')} 已声明未支持(enums.schema workstation_transport)")
    workstation = str(plan.location["dir"])
    argv_template = [str(a) for a in template["argv"]]
    unknown = [a for a in argv_template if "{" in a and a != "{kickoff}"]
    if unknown or "{kickoff}" not in argv_template:
        return refuse(f"harness {plan.harness} launch.argv 占位非法(仅允许整参数 {{kickoff}}): {argv_template}")
    plan.events = str(template.get("events") or "")
    # AIPOS-F165 件③: 拉起禁提权判定(唯一实现 harness_launch.privilege_guard_state; check-workstation 同读); 声明不合 = 不拉起
    from tools.aipos_cli.harness_launch import privilege_guard_state

    try:
        plan.privilege_guard = privilege_guard_state(decl, governance_root, plan.location.get("transport"))
    except (ValueError, OSError, SchemaLoadError) as exc:
        return refuse(f"拉起禁提权声明不可用(fail-closed, 不拉起): {exc}")
    # AIPOS-F169: 模型参数唯一注入处(local 与 remote 同一 argv 模板)。声明 = project.json execution.pi_models(pi_model_for_role 唯一判定,
    # 审计卡 = auditor, 其余 = executor); 未声明 = 不追加(pi 自身缺省); 声明不合 / 模板缺 model 声明 = 不拉起(fail-closed)
    from tools.aipos_cli.harness_launch import model_launch_args
    from tools.aipos_cli.workspace_config import pi_model_for_role

    try:
        plan.model = pi_model_for_role(governance_root, "auditor" if is_audit_card(card, fm) else "executor")
        if plan.model["model"]:
            argv_template = argv_template + model_launch_args(template, plan.harness, plan.model["model"])
    except (ExecutionDeclarationError, ValueError, OSError, SchemaLoadError) as exc:
        return refuse(f"pi 模型声明不可用(fail-closed, 不拉起): {exc}")
    # AIPOS-F171B 件②: 固定会话 id 唯一注入处(模型参数之后; local 与 remote 同一 argv 模板)。模板 session 声明(enums.schema)缺 = 不固定、不续接;
    # 续接上限 = project.json launch_resume_max(唯一读取口), 续接指令 = verbs.schema lybra_loop.launch.resume.prompt; 任一不合 = 不拉起(fail-closed)
    from tools.aipos_cli.harness_launch import session_launch_args
    from tools.aipos_cli.workspace_config import launch_resume_max

    try:
        session = session_launch_args(template, plan.harness, card, session_id=resume_session or None)
        if session is None and resume_session:
            return refuse(f"harness {plan.harness} 模板无 session 声明, 会话 {resume_session} 不可续接")
        if session is not None:
            plan.session_id, session_args = session
            plan.resume_max = launch_resume_max(governance_root)
            plan.resume_prompt = resume_prompt_template(decl)
            argv_template = argv_template + session_args
    except (ValueError, OSError, SchemaLoadError) as exc:
        return refuse(f"pi 会话 / 续接声明不可用(fail-closed, 不拉起): {exc}")
    if plan.location.get("transport") == "remote":
        return _plan_remote_launch(governance_root, plan, decl, argv_template, refuse, resume_kickoff=resume_kickoff if resume_session else "")
    try:
        identity = workstation_identity(workstation)
    except WorkstationIdentityError as exc:
        return refuse(f"工位身份不可解析: {exc}")
    if identity.get("instance") != plan.instance:
        return refuse(f"工位 {workstation} 的实例 {identity.get('instance')} ≠ 卡实例 {plan.instance}")
    if not shutil.which(argv_template[0]):
        return refuse(f"harness 可执行 {argv_template[0]} 不在驱动方 PATH")
    kickoff, why = (resume_kickoff, "") if resume_session else workstation_kickoff(governance_root, workstation, card)
    if why:
        return refuse(why)
    plan.kickoff = kickoff
    plan.argv = [kickoff if a == "{kickoff}" else a for a in argv_template]
    plan.cwd = workstation
    return plan


def _subagent_launch_text(decl: dict[str, Any], key: str, /, **values: Any) -> str:
    from tools.aipos_cli.i18n import block_localize, check_block, voice

    where = "verbs.schema.json lybra_loop.launch.subagent.texts"
    return voice(block_localize(check_block(decl["subagent"]["texts"], where=where), key, values, where=where), where=where)


def _plan_subagent_launch(governance_root: Path, plan: LaunchPlan, fm: dict[str, Any], *, policy: dict[str, Any] | None,
                          decl: dict[str, Any], blocked: str) -> bool:
    """AIPOS-F352: 项目声明了自动拉起子 agent(workspace_config.project_subagent_launch)且本卡适用 = 填好 plan 并返回 True。
    没声明 = False, 一字不改(照旧由顾问派); 声明了而这次不能拉起 = False, 原因附在手工提示后。"""
    import shutil

    from tools.aipos_cli.autonomy_policy import envelope_authorizes_launch, launch_grant_fix_hint, subagent_launch_templates
    from tools.aipos_cli.harness_launch import privilege_guard_state
    from tools.aipos_cli.next_resolver import card_needs_worktree
    from tools.aipos_cli.subagent_kickoff import KickoffRefused, render_kickoff_brief
    from tools.aipos_cli.workspace_config import ExecutionDeclarationError, project_subagent_launch

    try:
        chosen = project_subagent_launch(governance_root)
    except (ExecutionDeclarationError, OSError, ValueError):
        return False  # 执行声明不合: 照旧手工, 拒因由既有读取处给出
    if chosen is None or blocked:
        return False

    def no(reason: str) -> bool:
        plan.manual_hint = f"{plan.manual_hint}; {reason}"
        return False

    template = subagent_launch_templates()[chosen["harness"]]
    argv = [*template["argv"], *chosen["args"]]
    if not card_needs_worktree(governance_root, fm):
        return no(_subagent_launch_text(decl, "not_code"))
    granted, why = envelope_authorizes_launch(policy, chosen["harness"])
    if not granted:
        return no(launch_grant_fix_hint(policy, chosen["harness"]) or why)
    if not shutil.which(argv[0]):
        return no(_subagent_launch_text(decl, "not_installed", program=argv[0]))
    try:
        brief = render_kickoff_brief(governance_root, plan.card, role="executor")
        plan.privilege_guard = privilege_guard_state(decl, governance_root, "local")
    except (KickoffRefused, ValueError, OSError) as exc:
        return no(_subagent_launch_text(decl, "kickoff", detail=str(exc)[:300]))
    plan.harness, plan.single_try, plan.kickoff = chosen["harness"], True, str(brief["text"])
    plan.argv = [plan.kickoff if a == "{kickoff}" else a for a in argv]
    plan.cwd, plan.unset_env = str(brief["values"]["worktree_path"]), list(template.get("unset_env") or [])
    plan.model = {"model": None, "source": "", "role": "executor"}
    return True


def _plan_remote_launch(governance_root: Path, plan: LaunchPlan, decl: dict[str, Any], argv_template: list[str],
                        refuse: Callable[[str], LaunchPlan], *, resume_kickoff: str = "") -> LaunchPlan:
    """AIPOS-F110: transport=remote 的拉起判定(plan_launch 内分支, 同一 refusal → 手工提示出口)。

    ①身份 = land 事件实例(门机读不到远端 .lybra/role; workstation_location 按实例取最新 land 事件, 实例即 plan.instance);
    ②材料 = project.json workstations.<实例>(gate_ssh_alias / material_access), 未声明/含凭据 = 拒并提示补声明;
    ③kickoff = 同一 my-tasks(--actor <实例> --task-id --remote-workstation: 同一 render_kickoff 附门机材料段);
    ④ssh 探测可达 + 远端工位目录 + 远端 harness 可执行(不可达 = 不拉起, 退回手工并提示原因);
    ⑤argv = ssh 前缀 + [host, 远端固定脚本 + 引号化参数], kickoff 只走 stdin。"""
    import shutil

    from tools.aipos_cli.harness_launch import probe_remote, remote_declaration, remote_launch_command
    from tools.aipos_cli.workspace_config import WorkstationDeclarationError, project_workstation

    host, workstation = str(plan.location.get("host") or ""), str(plan.location["dir"])
    try:
        remote_decl = remote_declaration(decl)
        project_workstation(governance_root, plan.instance)  # 材料声明先核(my-tasks --remote-workstation 渲染时同一读取口)
    except WorkstationDeclarationError as exc:
        return refuse(f"跨机工位 {host}:{workstation} 开工材料未声明齐({exc}); 补声明: lybra project set-workstation <项目名> "
                      f"--instance {plan.instance} --gate-ssh-alias <门机别名> --material-access <材料访问说明>")
    except (ValueError, OSError) as exc:
        return refuse(f"跨机拉起声明读取失败: {exc}")
    ssh_exe = str(remote_decl["ssh_argv"][0])
    if not shutil.which(ssh_exe):
        return refuse(f"ssh 执行器 {ssh_exe} 不在驱动方 PATH")
    kickoff, why = ((resume_kickoff, "") if resume_kickoff
                    else workstation_kickoff(governance_root, workstation, plan.card, remote=True, instance=plan.instance))
    if why:
        return refuse(why)
    try:
        argv = remote_launch_command(remote_decl, host, workstation, argv_template)
    except ValueError as exc:
        return refuse(f"跨机拉起命令不可构造: {exc}")
    unreachable = probe_remote(remote_decl, host, workstation, argv_template[0])
    if unreachable:
        return refuse(unreachable)
    plan.kickoff, plan.argv, plan.cwd = kickoff, argv, workstation
    plan.remote = {"host": host, "dir": workstation, "identity_source": "land_event"}
    return plan


def charter_refusal_text(fresh: dict[str, Any]) -> str:
    """AIPOS-F164: 章程不新鲜的原因 + 修法(check-workstation FAIL 详情 / loop 章程拒因同一措辞; 命令唯一渲染 distribution_sync.render_sync_command)。"""
    return f"{fresh['state']}: {fresh['detail']}; 修法: {fresh['repair_command']}(复核: {fresh['verify_command']})"


def check_charter(project_root: Path, workstation: str, check: Callable[[str, bool, str], bool]) -> dict[str, Any]:
    """AIPOS-F164 件①: check-workstation 章程项——判定只经 distribution_sync.charter_freshness(= `lybra sync --dry-run` 同一实现,
    F66B 三指纹, 零写入)。最新 / 无章程件 / 会话拉取 = ✓; 未渲染 / 指纹过期 / 缺失 / 核不了 = ✗ 并给修法(sync 命令)。"""
    from tools.aipos_cli.distribution_sync import charter_freshness

    fresh = charter_freshness(workstation, project_root)
    if fresh["fresh"]:
        check("章程新鲜度", True, f"{fresh['state']}: {fresh['detail']}")
    else:
        check("章程新鲜度", False, charter_refusal_text(fresh))
    return fresh


def _charter_before_launch(index: int, step: LoopStep, plan: LaunchPlan, governance_root: Path, result: LoopResult, *,
                           contract: dict[str, Any], say: Callable[[str], None], recorder: LoopRunRecorder) -> bool:
    """AIPOS-F164 件②: 拉起 pi 前核该工位章程新鲜度(挂在唯一拉起口 _launched_wait 起点)。返回 True = 不拉起, loop 以 result 出口返回。

    判定 = distribution_sync.charter_freshness(`lybra sync --dry-run` 同一实现); 最新 = 不 sync 直接拉起; 不新鲜(未渲染 / 过期 / 缺失 /
    核不了)且 project.json charter_auto_sync(缺省 true)= 先 sync 本工位(distribution_sync.sync_workstation_charter = `lybra sync` 同一实现,
    只本工位, 之后复核)再拉起; sync 失败 = 不拉起, 结束原因 charter_sync_failed; 自动 sync 关闭(或声明不合)= 不拉起, 结束原因
    charter_not_fresh。两者例行(lybra_loop_status next_action routine_rejections.end_reasons: advisor_fix, 连败计数同一实现)。
    每次判定进运行记录 charter_checks(detail)并在日志留一行(say)。remote 工位: 门机不跨机读写工位文件, 不核(日志一行说明)。"""
    from tools.aipos_cli.distribution_sync import charter_freshness, sync_workstation_charter
    from tools.aipos_cli.workspace_config import charter_auto_sync
    from tools.schema_loader import SchemaLoadError

    ws = plan.cwd
    entry = {"card": plan.card, "instance": plan.instance, "workstation": ws}
    if plan.location.get("transport") == "remote":
        detail = f"跨机工位 {plan.location.get('host')}:{ws}: 门机不跨机读写工位文件, 章程不在此核(在工位所在机 lybra sync --dry-run 核)"
        recorder.charter_check({**entry, "outcome": "not_applicable", "detail": detail})
        say(f"[{index}] charter: {detail}")
        return False
    fresh = charter_freshness(ws, governance_root)
    entry["repair_command"] = fresh["repair_command"]
    if fresh["fresh"]:
        detail = f"{fresh['state']}: {fresh['detail']}"
        recorder.charter_check({**entry, "outcome": "fresh", "detail": detail})
        say(f"[{index}] charter: {plan.instance} @ {ws} 章程新鲜({detail}), 不 sync, 直接拉起")
        return False
    try:
        auto, off_reason = charter_auto_sync(governance_root), "project.json charter_auto_sync=false"
    except (OSError, ValueError, SchemaLoadError) as exc:
        auto, off_reason = False, f"声明读不出 / 不合, 按不自动 sync: {exc}"
    stale = f"{fresh['state']}: {fresh['detail']}"
    if auto:
        say(f"[{index}] charter: {plan.instance} @ {ws} 章程不新鲜({stale}) → 自动 sync 本工位: {fresh['repair_command']}")
        synced = sync_workstation_charter(ws, governance_root)
        if synced["ok"]:
            recorder.charter_check({**entry, "outcome": "synced", "detail": f"{stale} → {synced['detail']}"})
            say(f"[{index}] charter: 已 sync {ws}({synced['detail']}), 拉起")
            return False
        reason, outcome = "charter_sync_failed", "sync_failed"
        msg = (f"工位 {ws} 章程不新鲜({stale}), 自动 sync 失败({synced['detail']}), 不拉起 {plan.harness}({plan.card}); "
               f"修法: {fresh['repair_command']}(复核: {fresh['verify_command']}), 修好用原命令重跑 loop")
    else:
        reason, outcome = "charter_not_fresh", "refused"
        msg = (f"工位 {ws} 章程不新鲜({stale}), 自动 sync 未开({off_reason}), 不拉起 {plan.harness}({plan.card}); "
               f"修法: {fresh['repair_command']}(复核: {fresh['verify_command']}), 修好用原命令重跑 loop")
    recorder.charter_check({**entry, "outcome": outcome, "detail": msg})
    step.ok, step.message = False, msg
    step.launch = {**(step.launch or {}), "launched": False, "refusal": msg}  # 未起进程(拉起判定已过, 章程拦下)
    say(f"[{index}] exit {exit_code_for(contract, 'not_derivable')} — {msg}")
    result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
    result.suggested_action, result.reason = fresh["repair_command"], reason
    return True


def context_budget_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F231 件⑤: verbs.schema lybra_loop.launch.context_budget(fail-closed: 键齐 / 比例 ∈ (0,1] / 窗口与系数为正)。"""
    from tools.schema_loader import SchemaLoadError

    decl = (launch_declaration(contract).get("context_budget"))
    keys = ("bytes_per_token", "safe_ratio", "default_window_tokens", "model_windows", "harness_overhead_tokens", "charter_files",
            "remote_charter_bytes", "compact_heading", "compact_note", "end_reason", "line")
    if not isinstance(decl, dict) or any(k not in decl for k in keys):
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.context_budget 未声明齐 {list(keys)}")
    if (not 0 < float(decl["safe_ratio"]) <= 1 or float(decl["bytes_per_token"]) <= 0 or int(decl["default_window_tokens"]) <= 0
            or not isinstance(decl["model_windows"], dict) or decl["end_reason"] not in contract["run_record"]["end_reasons"]):
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.context_budget: safe_ratio ∈ (0,1], 系数 / 窗口为正, end_reason 须已声明")
    return decl


def early_exit_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F231 件④: verbs.schema lybra_loop.launch.early_exit(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    decl = launch_declaration(contract).get("early_exit")
    keys = ("retry_statuses", "max_retries", "base_seconds", "factor", "max_seconds", "status_pattern", "length_stop_reason",
            "error_stop_reason", "excerpt_chars", "kinds", "end_reasons", "retry_prompt", "line")
    if not isinstance(decl, dict) or any(k not in decl for k in keys):
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.early_exit 未声明齐 {list(keys)}")
    ends = decl["end_reasons"]
    if (not isinstance(ends, dict) or set(ends) != {"provider", "context", "run_context"}
            or any(v not in contract["run_record"]["end_reasons"] for v in ends.values())
            or int(decl["max_retries"]) < 0 or float(decl["base_seconds"]) <= 0 or float(decl["factor"]) < 1 or float(decl["max_seconds"]) <= 0
            or "{artifact}" not in str(decl["retry_prompt"]) or not {"context_overflow", "run_context_overflow"} <= set(decl["kinds"] or {})):
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.early_exit: end_reasons 须恰为 provider / context / run_context 且已声明, "
                              "kinds 含 context_overflow / run_context_overflow, 重试次数 ≥0、退避秒数为正、factor ≥1, retry_prompt 须含 {artifact}")
    _check_run_overflow(decl.get("run_overflow"), contract)
    return decl


_RUN_OVERFLOW_KEYS = ("launch_first_ratio", "top_tool_results", "resume_max", "fresh_max", "resume_kind", "fresh_kind", "summary_max_chars",
                      "points_max_chars", "artifacts_max", "next_end_reasons", "resume_prompt", "fresh_note", "summary_missing", "artifacts_none",
                      "line", "launch_note", "resume_say", "fresh_say", "end_tried", "exits_head", "exits")


def _check_run_overflow(decl: Any, contract: dict[str, Any]) -> None:
    """AIPOS-F240: verbs.schema lybra_loop.launch.early_exit.run_overflow 形校验(fail-closed): 键齐; 比例 ∈ (0,1]; 次数 / 上限为非负整数;
    两种续接类型非空且不同; next_end_reasons ⊆ run_record.end_reasons; resume_prompt 含 {artifact}; exits 为非空串列表。"""
    from tools.schema_loader import SchemaLoadError

    where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.early_exit.run_overflow"
    if not isinstance(decl, dict) or any(k not in decl for k in _RUN_OVERFLOW_KEYS):
        raise SchemaLoadError(f"{where} 未声明齐 {list(_RUN_OVERFLOW_KEYS)}(AIPOS-F240)")
    counts = ("top_tool_results", "resume_max", "fresh_max", "summary_max_chars", "points_max_chars", "artifacts_max")
    if (not 0 < float(decl["launch_first_ratio"]) <= 1 or any(isinstance(decl[k], bool) or not isinstance(decl[k], int) or decl[k] < 0 for k in counts)
            or not str(decl["resume_kind"]).strip() or not str(decl["fresh_kind"]).strip() or decl["resume_kind"] == decl["fresh_kind"]
            or not isinstance(decl["next_end_reasons"], list) or set(decl["next_end_reasons"]) - set(contract["run_record"]["end_reasons"])
            or "{artifact}" not in str(decl["resume_prompt"])
            or not isinstance(decl["exits"], list) or not decl["exits"] or not all(isinstance(x, str) and x.strip() for x in decl["exits"])):
        raise SchemaLoadError(f"{where}: launch_first_ratio ∈ (0,1], 次数 / 上限为非负整数, resume_kind ≠ fresh_kind 且非空, "
                              "next_end_reasons ⊆ run_record.end_reasons, resume_prompt 含 {artifact}, exits 为非空串列表")


def provider_backoff_seconds(early: dict[str, Any], attempt: int) -> float:
    """第 attempt(1 起)次退避秒数 = min(max_seconds, base_seconds × factor^(attempt-1))(唯一算法)。"""
    return min(float(early["max_seconds"]), float(early["base_seconds"]) * float(early["factor"]) ** max(0, attempt - 1))


def context_budget_check(governance_root: Path, plan: LaunchPlan, budget: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F231 件⑤ 开局上下文估算(唯一实现, 只读): 开工稿 + 工位章程(charter_files; 跨机 = remote_charter_bytes)+ 必读件(本卡卡面)
    字节 / bytes_per_token 向上取整 + harness 开销, 对模型窗口(model_windows.<模型>, 缺 = default_window_tokens)× safe_ratio。
    → {ok, estimate, limit, window, model, parts{kickoff, charter, cards, overhead}}(单位 = 词元)。"""
    import math

    per = float(budget["bytes_per_token"])

    def tokens(n: int) -> int:
        return int(math.ceil(n / per)) if n > 0 else 0

    kickoff = len(str(plan.kickoff or "").encode("utf-8"))
    charter = 0
    if plan.location.get("transport") == "remote":
        charter = int(budget["remote_charter_bytes"])
    else:
        for name in budget["charter_files"]:
            path = Path(plan.cwd or ".") / str(name)
            if path.is_file():
                charter += path.stat().st_size
    task_path, _queue = _find_task_in_queue(governance_root, plan.card)
    cards = Path(task_path).stat().st_size if task_path and Path(task_path).is_file() else 0
    overhead = int((budget["harness_overhead_tokens"] or {}).get(plan.harness) or 0)
    model = str((plan.model or {}).get("model") or "")
    window = int((budget["model_windows"] or {}).get(model) or budget["default_window_tokens"])
    parts = {"kickoff": tokens(kickoff), "charter": tokens(charter), "cards": tokens(cards), "overhead": overhead}
    estimate = sum(parts.values())
    limit = int(window * float(budget["safe_ratio"]))
    return {"ok": estimate <= limit, "estimate": estimate, "limit": limit, "window": window,
            "model": model or "(pi 缺省, 未声明窗口)", "parts": parts,
            "line": str(budget["line"]).format(estimate=estimate, kickoff=parts["kickoff"], charter=parts["charter"], cards=parts["cards"],
                                               overhead=overhead, model=model or "(pi 缺省)", window=window, ratio=budget["safe_ratio"], limit=limit)}


def _context_before_launch(index: int, step: LoopStep, plan: LaunchPlan, governance_root: Path, result: LoopResult, *,
                           contract: dict[str, Any], say: Callable[[str], None], recorder: LoopRunRecorder) -> bool:
    """AIPOS-F231 件⑤: 首次拉起前开局体积守卫(挂在唯一拉起口 _launched_wait 起点, 章程判定之后)。返回 True = 不拉起, loop 以 result 出口返回。
    超上限 = 先精简(开工稿首个 compact_heading 起各节存运行记录旁 <run_id>.kickoff-<卡>.log, 开工稿只留头部 + 路径; 跨机不精简), 仍超 = 拒拉起。"""
    budget = context_budget_declaration(contract)
    check = context_budget_check(governance_root, plan, budget)
    entry = {"card": plan.card, "estimate": check["estimate"], "limit": check["limit"], "window": check["window"], "model": check["model"],
             "parts": check["parts"], "kickoff_file": None}
    if check["ok"]:
        recorder.context_check({**entry, "outcome": "ok"})
        return False
    heading = str(budget["compact_heading"])
    cut = plan.kickoff.find("\n" + heading)
    if plan.location.get("transport") != "remote" and cut > 0:
        saved = recorder.path.with_name(f"{recorder.run_id}.kickoff-{plan.card}.log")
        rest = plan.kickoff[cut + 1:]
        saved.write_text(plan.kickoff, encoding="utf-8")
        note = str(budget["compact_note"]).format(bytes=len(rest.encode("utf-8")), path=saved)
        old = plan.kickoff
        plan.kickoff = f"{old[:cut]}\n\n{note}"
        plan.argv = [plan.kickoff if a == old else a for a in plan.argv]
        compact = context_budget_check(governance_root, plan, budget)
        say(f"[{index}] context: {check['line']} → 超上限, 已精简(大节存 {saved}, 开工稿只给路径): {compact['line']}")
        entry.update({"kickoff_file": str(saved), "estimate": compact["estimate"], "parts": compact["parts"]})
        if compact["ok"]:
            recorder.context_check({**entry, "outcome": "compacted"})
            return False
        check = compact
    recorder.context_check({**entry, "outcome": "refused"})
    msg = (f"开局上下文超出模型窗口安全上限, 不拉起 {plan.harness}({plan.card}): {check['line']}"
           + (f"(已精简, 大节存 {entry['kickoff_file']})" if entry["kickoff_file"] else "(开工稿无可精简的大节 / 跨机工位不精简)")
           + "; 出口: 精简工位章程 / 卡面必读件 / 开工稿, 或声明窗口更大的模型(project.json execution.pi_models)后用原命令续跑 loop")
    step.ok, step.message = False, msg
    step.launch = {**(step.launch or {}), "launched": False, "refusal": msg}
    say(f"[{index}] exit {exit_code_for(contract, 'not_derivable')} — {msg}")
    result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
    result.reason = str(budget["end_reason"])
    return True


def _backoff_wait(governance_root: Path, recorder: LoopRunRecorder, seconds: float) -> bool:
    """AIPOS-F231 件④: 401 / 429 退避等待——经唯一等待原语 agent_watch_fs.run_fs_watch(等的是本运行停线请求文件; 禁 sleep 自旋),
    至多 seconds 秒。返回 True = 等待中收到停线请求(调用方按停线收口)。"""
    from tools.aipos_cli.agent_watch_fs import run_fs_watch
    from tools.aipos_cli.loop_run_record import stop_request_path

    target = stop_request_path(recorder.path)
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink):
        run_fs_watch(_watch_args(recorder.dir, [target.name], max_wait=max(0.1, float(seconds)), interval=0.2),
                     expect_ready=lambda _m: recorder.stop_request() is not None)
    return recorder.stop_request() is not None


def card_paused_stop(governance_root: Path, task_id: str) -> dict[str, Any] | None:
    """AIPOS-F231 件①: 本卡已被 Owner 暂停(判定唯一 owner_inbox.card_pause_state)→ 推导硬停形(derivable False, action.type = end_reason paused,
    suggested_action = 恢复命令); 否则 None。loop 起跑 / 每步推导前与 lybra next --task-id 同读。读不出 = 向上(fail-closed)。"""
    from tools.aipos_cli.owner_inbox import card_pause_state

    pause = card_pause_state(Path(governance_root), task_id)
    if pause is None:
        return None
    reason = pause["end_reason"]
    return {"task_id": task_id, "derivable": False, "current_node": None, "current_state": reason, "triggered_by": "owner", "command": "",
            "verb": "", "missing_records": [pause["line"]], "suggested_action": pause["resume_command"],
            "notes": "AIPOS-F231 件①: Owner 暂停本卡 = 暂停期间 loop 与顾问不续跑(声明 verbs.schema lybra_queue_pause)", "pause": pause,
            "action": {"type": reason, "card": task_id, "end_reason": reason}}


def _stop_requested_end(index: int, governance_root: Path, result: LoopResult, *, contract: dict[str, Any], recorder: LoopRunRecorder,
                        say: Callable[[str], None], steps: list[LoopStep] | None = None, saved: list[dict[str, Any]] | None = None) -> bool:
    """AIPOS-F231 件②: 本运行收到停线请求(recorder.stop_request)→ 存现场(未先存 = 按运行记录 launches 存)→ 有界清理(唯一实现
    loop_run_record.stop_cleanup, 只动核实属本卡者)→ 无残留 = stopped_by_owner(请求带 Owner 原话)/ stop_requested, 有残留 = stop_incomplete
    (资源 residual 不释放); 出口 exit_codes.stop_requested。返回 True(调用方以 result 返回)。"""
    from tools.aipos_cli.loop_run_record import stop_cleanup, stop_declaration, stop_report_lines, stop_snapshot

    decl = stop_declaration(contract)
    req = recorder.stop_request() or {}
    if not (recorder.meta.get("stop") or {}).get("saved"):
        recorder.stop_saved(saved if saved is not None else
                            [stop_snapshot(x, unknown=str(decl["unknown"])) for x in recorder.meta.get("launches") or [] if isinstance(x, dict)],
                            note=str(req.get("note") or ""))
    cleanup = stop_cleanup(governance_root, recorder.meta, timeout=float(req.get("timeout") or decl["default_timeout_seconds"]))
    # 本运行收尾时已按 TERM → 等 → KILL 终止的拉起进程组(含组内孙进程)一并列入已清理(stop_cleanup 随后复核组内无残留)
    cleanup["cleaned"] = [{"pid": x.get("pid"), "pgid": x.get("pgid"), "host": x.get("host"), "how": x.get("termination"),
                           "why": f"拉起 {x.get('harness')} {x.get('card')} 进程组 {x.get('remote_pgid') or x.get('pgid')}(收尾终止整组)"}
                          for x in recorder.meta.get("launches") or [] if isinstance(x, dict) and x.get("outcome") == "stopped"] + cleanup["cleaned"]
    incomplete = bool(cleanup["residual"])
    reason = str(decl["end_reasons"]["incomplete" if incomplete else ("owner" if req.get("owner_words") else "advisor")])
    recorder.stop_finished(cleanup, "incomplete" if incomplete else "stopped")
    text = decl["texts"]["incomplete" if incomplete else "stopped"]
    msg = (str(text).replace("{reason}", reason) + f"(请求 {req.get('requested_at')} by {req.get('requested_by') or '-'}"
           + (f", 原因: {req['reason']}" if req.get("reason") else "") + ")")
    say(f"[{index}] stop: {msg}")
    for line in stop_report_lines(recorder.meta):
        say(line)
    if steps is not None:
        steps.append(LoopStep(index, "stop", None, None, recorder.meta.get("task_id") or "", ok=not incomplete, message=msg))
    result.outcome, result.exit_code, result.message = "stopped", exit_code_for(contract, "stop_requested"), msg
    result.reason = reason
    return True


def check_workstation(project_root: Path, instance: str, harness: str) -> dict[str, Any]:
    """AIPOS-F110 件③: `lybra project check-workstation` —— loop 拉起前置的逐项只读检查(与 plan_launch 同一读取口/同一 ssh 代码路径):
    land 事件位置 → (local) 工位身份 + harness 可执行在本机 PATH; (remote) 材料声明 + 门机→工位 ssh 探测(目录 + harness 可执行)
    + 工位→门机反向可达(远端经声明的 gate_ssh_alias 以同一 ssh 前缀 `test -d <门机治理根>`)。不起 harness、不写任何文件。
    AIPOS-F164 件①: (local) 另核章程新鲜度(check_charter: 与 `lybra sync --dry-run` 同一实现, 零写入); remote 工位目录在他机,
    门机不跨机读写工位文件, 本项不核(章程在工位所在机 `lybra sync --dry-run` 核)。"""
    import shutil

    from tools.aipos_cli.autonomy_policy import launchable_harnesses
    from tools.aipos_cli.charter_render import WorkstationIdentityError, workstation_identity
    from tools.aipos_cli.enrollment import instance_enrollment
    from tools.aipos_cli.harness_launch import probe_remote, remote_check_reverse, remote_declaration
    from tools.aipos_cli.workspace_config import WorkstationDeclarationError, project_workstation
    from tools.schema_loader import SchemaLoadError

    checks: list[dict[str, Any]] = []
    guard: dict[str, Any] = {}  # AIPOS-F165 件③: 拉起禁提权状态(与 plan_launch 同一判定 harness_launch.privilege_guard_state)
    model: dict[str, Any] = {}  # AIPOS-F169: 该工位下次拉起将用的模型与来源(与 plan_launch 同一判定 pi_model_for_role)

    def check(name: str, ok: bool, detail: str) -> bool:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    def report() -> dict[str, Any]:
        return {"ok": all(c["ok"] for c in checks), "instance": instance, "harness": harness, "checks": checks,
                "privilege_guard": guard or None, "pi_model": model or None}

    try:
        # AIPOS-F146 件②: 身份与模式经 instance_enrollment 一处判定; 工位位置 = 其 workstation(workstation_location 同一读取口)
        view = instance_enrollment(project_root, instance)
        loc = view["workstation"]
        if view["governance_root_mode"]:  # 子 agent 执行者: 无工位, 拉起检查不适用(明确出口 = 子 agent 等待提示, 声明 manual_hint.subagent)
            hint = _render_manual_hint(launch_declaration(load_loop_contract()), harness=harness, instance=instance, location=loc,
                                       subagent=True, card="<卡号>")
            check("接入模式", False, f"实例 {instance} 为子 agent 执行者(接入模式 {view['mode']}, 无工位), loop 不拉起、无工位可检查; "
                                   f"等待时: {hint}")
            return report()
    except (ValueError, OSError, SchemaLoadError) as exc:
        check("land 事件位置", False, f"读取失败: {exc}")
        return report()
    from tools.aipos_cli.harness_launch import privilege_guard_state

    try:
        guard.update(privilege_guard_state(launch_declaration(load_loop_contract()), project_root,
                                           loc.get("transport") if loc.get("found") else None))
    except (ValueError, OSError, SchemaLoadError) as exc:  # 声明不合 = 拉起会被拒(plan_launch 同一判定)
        check("拉起禁提权声明", False, f"{exc}(loop 将拒拉起)")
    if harness == "pi":
        _check_pi_model(project_root, instance, loc, model, check, land_role=view.get("role"))
    if not check("land 事件位置", bool(loc.get("found")),
                 f"{loc.get('host') or '(本机, 存量缺 host)'}:{loc.get('dir')} transport={loc.get('transport')}" if loc.get("found")
                 else str(loc.get("reason"))):
        return report()
    check("transport 已支持", bool(loc.get("supported")), f"{loc.get('transport')}(enums.schema workstation_transport)")
    try:
        template = launchable_harnesses().get(harness)
    except SchemaLoadError as exc:
        check("harness launch 模板", False, f"声明读取失败: {exc}")
        return report()
    if not template or not isinstance(template.get("argv"), list) or not template["argv"]:
        check("harness launch 模板", False, f"{harness}: launch=null 或缺 argv(只支持手工)")
        return report()
    check("harness launch 模板", True, f"{harness}: {template['argv']}")
    exe = str(template["argv"][0])
    workstation = str(loc["dir"])
    if loc.get("transport") != "remote":
        try:
            identity = workstation_identity(workstation)
            check("工位身份", identity.get("instance") == instance, f"{workstation}/.lybra/role instance={identity.get('instance')}")
        except WorkstationIdentityError as exc:
            check("工位身份", False, str(exc))
        check("harness 可执行(本机 PATH)", bool(shutil.which(exe)), exe)
        check_charter(project_root, workstation, check)
        return report()
    host = str(loc.get("host") or "")
    try:
        material = project_workstation(project_root, instance)
        check("材料声明", True, f"gate_ssh_alias={material['gate_ssh_alias']}; material_access={material['material_access']}")
    except WorkstationDeclarationError as exc:
        material = None
        check("材料声明", False, f"{exc}; 补声明: lybra project set-workstation")
    try:
        remote_decl = remote_declaration(launch_declaration(load_loop_contract()))
    except (ValueError, SchemaLoadError) as exc:
        check("remote 声明", False, str(exc))
        return report()
    forward = probe_remote(remote_decl, host, workstation, exe)
    if not check(f"门机→工位 ssh {host}(目录 + {exe})", not forward, forward or "可达, 目录在, 可执行在远端 PATH"):
        return report()
    if material is not None:
        gov = str(Path(project_root).resolve())
        reverse = remote_check_reverse(remote_decl, host, str(material["gate_ssh_alias"]), gov)
        check(f"工位→门机 ssh {material['gate_ssh_alias']}(治理根 {gov})", not reverse, reverse or "可达, 门机治理根在")
    return report()


def _check_pi_model(project_root: Path, instance: str, loc: dict[str, Any], model: dict[str, Any],
                    check: Callable[[str, bool, str], bool], *, land_role: Any = None) -> None:
    """AIPOS-F169: check-workstation 的模型项——该工位下次拉起将用的模型与来源(pi_model_for_role, 与 plan_launch 同一判定;
    角色 = 本实例是 execution.auditor → auditor / execution.pi_executor → executor, 未在声明中 = 接入 land 事件 role, 再缺 = executor)。
    只在出问题时记 ✗ 项(声明不合 = loop 将拒拉起; 本机工位声明的模型不在 pi 已配置清单 / 清单取不到 = 拉起后 pi 会失败),
    正常时只填 model(CLI 单独一行显示, 不增检查项)。"""
    from tools.aipos_cli.harness_launch import harness_model_catalog, near_models
    from tools.aipos_cli.workspace_config import (
        ExecutionDeclarationError,
        pi_model_for_role,
        pi_models_declaration,
        project_execution,
    )
    from tools.schema_loader import SchemaLoadError

    try:
        execution = project_execution(project_root) or {}
        roles = pi_models_declaration()["roles"]
        role = ("auditor" if execution.get("auditor") == instance else "executor" if execution.get("pi_executor") == instance
                else str(land_role) if land_role in roles else "executor")
        model.update(pi_model_for_role(project_root, role))
    except (ExecutionDeclarationError, ValueError, OSError, SchemaLoadError) as exc:
        check("pi 模型声明", False, f"{exc}(loop 将拒拉起)")
        return
    if not model["model"]:
        return
    if loc.get("found") and loc.get("transport") == "remote":
        model["availability"] = "跨机工位: 本机不核该机 pi 配置(在工位所在机 pi --list-models 核)"
        return
    try:
        catalog = harness_model_catalog("pi")
    except (ValueError, SchemaLoadError) as exc:
        check("pi 模型可用", False, f"模型清单声明不可用: {exc}")
        return
    if not catalog["ok"]:
        check("pi 模型可用", False, f"{model['model']}: 本机 pi 已配置模型清单取不到({catalog['detail']})")
    elif model["model"] not in catalog["models"]:
        near = near_models(model["model"], catalog["models"], int(pi_models_declaration()["near_match_limit"]))
        check("pi 模型可用", False, f"{model['model']} 不在本机 pi 已配置模型中({catalog['detail']}); 相近可用模型: {', '.join(near) or '(无)'}"
                                  "; 改声明: lybra project set-model")
    else:
        model["availability"] = f"在本机 pi 已配置模型中({catalog['detail']})"


def _session_event(governance_root: Path, card: str, actor: str, label: str, detail: str) -> str:
    """拉起/收尾事件追加进该卡既有 session record 的 Events(task_progress_writer 同一 writer, 不新建记录类型)。返回失败原因或空串。"""
    from tools.aipos_cli.task_progress_writer import append_session_event

    try:
        append_session_event(governance_root, card, actor=actor, event_label=label, detail=detail)
    except (RuntimeError, OSError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def _launched_wait(index: int, step: LoopStep, plan: LaunchPlan, governance_root: Path, result: LoopResult, *,
                   contract: dict[str, Any], decl: dict[str, Any], watch: Callable[..., int], watch_args: SimpleNamespace,
                   ready: Callable[[list[str]], bool], say: Callable[[str], None], actor: str, envelope_id: str,
                   wait_patterns: list[str], recorder: LoopRunRecorder) -> bool:
    """拉起一次 harness 并经唯一哨兵等待产物(进程退出也唤醒), 结束即清进程组。返回 True = loop 应以 result 出口返回。

    产物就绪 → 宽限 grace_seconds 后终止进程组, 继续推导; 进程早退而产物未就绪 → exit 3 附 stderr 末尾;
    等待超时 → 终止进程组, exit 3; 收到 SIGINT/SIGTERM/SIGHUP(harness_launch.loop_signals)→ 终止进程组, 抛 LoopInterrupted;
    拉起事件写不进 session record → 终止, exit 4。
    AIPOS-F107 件①: 信号处置覆盖拉起全程——Popen 期间到的信号先记下(拉起后按中断处理), 拉起起至清组+收尾留痕止
    中断处置不撤(清理与留痕期间到的信号记下, 清完再抛), 不留「默认处置直接终止 loop、进程组成孤儿」的窗口。
    AIPOS-F131: 拉起/收尾与进程活动(只类别与时间)进运行记录; 等待期 sleeper 每轮读输出后按节流落盘(静默期也落最后一条)。
    AIPOS-F171B 件②: 进程 exit 0 而产物未就绪(半途停笔)且计划固定了会话(plan.session_id)= 以同一会话续接(plan.resumed, 指令
    plan.resume_prompt), 至多 plan.resume_max 次, 等待总时长仍为同一 --max-wait(续接用剩余时长); 用尽 / 无剩余时长才判早退。
    非 0 退出 / 被信号终止 / 超时不续接(_should_resume 唯一判定)。"""
    def _attached() -> str:  # AIPOS-F348: 接续的会话在跑 = 等它, 不另拉起(每次拉起 / 续接 / 重试之前都看)
        return _continued_session_wait(index, step, plan.card, governance_root, result, contract=contract, decl=decl, watch=watch,
                                       watch_args=watch_args, ready=ready, say=say, recorder=recorder, manual=False)

    if found := _attached():
        return found == "ended"
    if not plan.single_try and _charter_before_launch(index, step, plan, governance_root, result, contract=contract, say=say, recorder=recorder):
        return True  # AIPOS-F164 件②: 章程不新鲜且未能 sync = 不拉起
    if not plan.resumed_session and not plan.single_try:
        if _context_before_launch(index, step, plan, governance_root, result, contract=contract, say=say, recorder=recorder):
            return True  # AIPOS-F231 件⑤: 开局上下文超模型窗口安全上限(精简后仍超)= 不拉起
    wait_timeout = exit_code_for(contract, "wait_timeout")
    deadline = utc_now() + timedelta(seconds=float(watch_args.timeout))  # 续接共用同一 --max-wait(F73D: 本模块不计时自旋)
    # AIPOS-F237 件③: 到上限仍在干活 = 续等至硬上限(hard_cap_factor × 上限, 从等待开始计; 判定 wait_extension_decision)
    extension = {**_wait_extension(contract, float(watch_args.timeout)), "soft": deadline}
    artifact = str(Path(str(watch_args.workspace_root)) / wait_patterns[0]) if wait_patterns else "(产物落点)"
    attempt, resume, retries = plan, 0, 0
    early = early_exit_declaration(contract)
    overflow = early["run_overflow"]
    # AIPOS-F240: base = 当前会话的拉起计划(新会话重拉后换成新计划; 同会话续接 / 退避重试都从它派生); 运行中超限续接 / 新会话重拉各自计数,
    # 与半途停笔续接(resume)/ 退避重试(retries)分开; offset = 新会话之前的拉起次数(新会话首次拉起的续接序号从 0 起)
    base, ctx_resumes, fresh, offset = plan, 0, 0, 0
    launch_kind, launch_why = "", ""
    diag: dict[str, Any] = {}
    with _signals_raise_interrupt():
        while True:
            relaunch = resume + retries + ctx_resumes + fresh
            if relaunch and (found := _attached()):
                return found == "ended"
            args = watch_args if relaunch == 0 else SimpleNamespace(**{**vars(watch_args), "timeout": (deadline - utc_now()).total_seconds()})
            why = launch_why or (f"模型服务 {diag.get('status')} 退避重试 {retries}/{early['max_retries']}"
                                 if retries and diag.get("kind") in early["retry_statuses"].values() else "")
            run = _launch_once(index, step, attempt, governance_root, result, contract=contract, decl=decl, watch=watch,
                               watch_args=args, ready=ready, say=say, actor=actor, envelope_id=envelope_id, recorder=recorder,
                               resume=relaunch - offset, resume_why=why, extension=extension, resume_kind=launch_kind)
            launch_kind, launch_why = "", ""
            if run["outcome"] == "artifact_ready":
                return False
            if run["outcome"] == "stopped":  # AIPOS-F231 件②: 等待中收到停线请求(进程组已在收尾时终止, 现场已存)
                _stop_requested_end(index, governance_root, result, contract=contract, recorder=recorder, say=say)
                return True
            if run["outcome"] not in ("early_exit", "timeout"):
                return True  # 拉起失败 / 拉起事件写不进: _launch_once 已按出口填 result
            if plan.single_try:  # AIPOS-F352: 自动拉起的子 agent 没交回 = 停给顾问, 不重试
                tail = " | ".join(x for x in (*(run.get("stderr_tail") or []), run.get("last_words")) if x) or _subagent_launch_text(decl, "no_output")
                step.ok = False
                step.message = (_subagent_launch_text(decl, "exited", harness=plan.harness, code=run["returncode"], tail=tail)
                                if run["outcome"] == "early_exit" else _subagent_launch_text(decl, "timeout", harness=plan.harness))
                say(f"[{index}] exit {wait_timeout} — {step.message}")
                result.outcome, result.exit_code, result.message = "wait_timeout", wait_timeout, step.message
                result.reason = str(decl["subagent"]["end_reason"])
                return True
            diag = {}
            if run["outcome"] == "early_exit":
                # AIPOS-F231 件④: 早退先读会话记录的真实原因(401 / 429 / length / 其他), 写进运行记录与 loop status
                from tools.aipos_cli.loop_run_record import diagnosis_line, session_diagnosis

                diag = session_diagnosis(plan.harness, base.session_id, early)
                diag["line"] = diagnosis_line(diag, early)
                recorder.launch_diagnosis(diag)
                say(f"[{index}] early_exit: {diag['line']}")
                remaining = (deadline - utc_now()).total_seconds()
                if diag["kind"] in early["retry_statuses"].values() and retries < int(early["max_retries"]):
                    backoff = provider_backoff_seconds(early, retries + 1)
                    if backoff < remaining:
                        retries += 1
                        recorder.provider_retry({"attempt": retries, "max": int(early["max_retries"]), "status": diag.get("status"),
                                                 "kind": diag["kind"], "provider": diag.get("provider"), "backoff_seconds": backoff})
                        say(f"[{index}] retry: 模型服务 {diag.get('status')}({early['kinds'][diag['kind']]}, provider {diag.get('provider')}) → "
                            f"退避 {backoff:g}s 后第 {retries}/{early['max_retries']} 次重试" + (f"(同会话 {base.session_id})" if base.session_id else ""))
                        if _backoff_wait(governance_root, recorder, backoff):
                            _stop_requested_end(index, governance_root, result, contract=contract, recorder=recorder, say=say)
                            return True
                        prompt = str(early["retry_prompt"]).replace("{artifact}", artifact).replace("{status}", str(diag.get("status"))).replace(
                            "{kind}", str(early["kinds"][diag["kind"]]))
                        attempt = base.resumed(prompt) if base.session_id else base
                        continue
                if diag["kind"] == "run_context_overflow":
                    # AIPOS-F240 件②: 运行中累积超 = 会话已压缩则同会话续接, 无压缩则新会话附上次运行摘要重拉一次; 用尽 = 出口全集结束
                    comp = diag.get("compaction") or {}
                    why_not = ""
                    if base.session_id and comp.get("after_overflow") and ctx_resumes < int(overflow["resume_max"]) and remaining > 0:
                        ctx_resumes += 1
                        values = _overflow_values(governance_root, base, artifact, overflow)
                        launch_kind = str(overflow["resume_kind"])
                        launch_why = str(overflow["resume_say"]).format(session_id=base.session_id, count=ctx_resumes, max=overflow["resume_max"])
                        step.launch = {**(step.launch or {}), "session_id": base.session_id, "context_resumes": ctx_resumes}
                        say(f"[{index}] resume: {launch_why}")
                        attempt = base.resumed(str(overflow["resume_prompt"]).format(artifact=artifact, **values))
                        continue
                    if base.session_id and not comp.get("after_overflow") and fresh < int(overflow["fresh_max"]) and remaining > 0:
                        fresh_plan, why_not = _fresh_session_plan(governance_root, plan, base, artifact, overflow, diag)
                        if fresh_plan is not None:
                            fresh += 1
                            offset = resume + retries + ctx_resumes + fresh
                            launch_kind = str(overflow["fresh_kind"])
                            launch_why = str(overflow["fresh_say"]).format(old=base.session_id, session_id=fresh_plan.session_id, count=fresh,
                                                                           max=overflow["fresh_max"])
                            step.launch = {**(step.launch or {}), "session_id": fresh_plan.session_id, "fresh_sessions": fresh}
                            say(f"[{index}] fresh: {launch_why}")
                            if _context_before_launch(index, step, fresh_plan, governance_root, result, contract=contract, say=say,
                                                      recorder=recorder):
                                return True  # AIPOS-F231 件⑤ 同一开局估算: 附摘要后仍超窗口安全上限 = 不拉起
                            base = attempt = fresh_plan
                            continue
                    if remaining <= 0:
                        why_not = why_not or "等待已无剩余时长"
                    tried = str(overflow["end_tried"]).format(resumes=ctx_resumes, resume_max=overflow["resume_max"], fresh=fresh,
                                                              fresh_max=overflow["fresh_max"], why=f"({why_not})" if why_not else "")
                    exits = str(overflow["exits_head"]) + " / ".join(str(x).format(model=diag.get("model") or "?") for x in overflow["exits"])
                    step.ok = False
                    step.message = f"拉起的 {plan.harness} 进程早退(exit {run['returncode']}): {diag['line']}{tried}{exits}"
                    say(f"[{index}] exit {wait_timeout} — {step.message}")
                    result.outcome, result.exit_code, result.message = "wait_timeout", wait_timeout, step.message
                    result.reason = str(early["end_reasons"]["run_context"])
                    return True
                if diag["kind"] in early["retry_statuses"].values() or diag["kind"] == "context_overflow":
                    end = early["end_reasons"]["context" if diag["kind"] == "context_overflow" else "provider"]
                    tried = (f"; 已退避重试 {retries}/{early['max_retries']} 次仍失败(额度 / 凭据问题, 归顾问: 查 provider {diag.get('provider')} 的额度 / 凭据)"
                             if diag["kind"] != "context_overflow" else str(overflow["launch_note"]))
                    step.ok = False
                    step.message = f"拉起的 {plan.harness} 进程早退(exit {run['returncode']}): {diag['line']}{tried}"
                    say(f"[{index}] exit {wait_timeout} — {step.message}")
                    result.outcome, result.exit_code, result.message, result.reason = "wait_timeout", wait_timeout, step.message, str(end)
                    return True
            if run["outcome"] == "early_exit" and _should_resume(base, run["returncode"], resume, (deadline - utc_now()).total_seconds()):
                resume += 1
                step.launch = {**(step.launch or {}), "session_id": base.session_id, "resumes": resume, "provider_retries": retries}
                say(f"[{index}] resume: {plan.harness} {plan.card} exit 0 而产物未就绪(半途停笔) → 同会话 {base.session_id} 续接 "
                    f"{resume}/{base.resume_max}(等的是 {artifact})")
                attempt = base.resumed(base.resume_prompt.replace("{artifact}", artifact))
                continue
            step.ok = False
            if run["outcome"] == "early_exit":
                tail = "\n".join(f"    {line}" for line in run["stderr_tail"]) or "    (stderr 无输出)"
                resumed = (f"(同会话 {base.session_id} 已续接 {resume}/{base.resume_max} 次仍未写出)"
                           if base.session_id and run["returncode"] == 0 else "")
                step.message = (f"拉起的 {plan.harness} 进程已退出(exit {run['returncode']})而产物未就绪{resumed}: 等的是 {wait_patterns}\n"
                                + (f"  {diag['line']}\n" if diag.get("line") else "") + f"  stderr 末尾:\n{tail}")
            else:
                ended = f"; {run['extension_end']}" if run.get("extension_end") else ""  # AIPOS-F237 件③: 续等终止原因
                step.message = f"等待产物超时(watch exit {run['watch_rc']}), 已终止拉起的 {plan.harness} 进程组: 等的是 {wait_patterns}{ended}"
            say(f"[{index}] exit 3 — {step.message}")
            result.outcome, result.exit_code, result.message = "wait_timeout", wait_timeout, step.message
            result.reason = "launch_early_exit" if run["outcome"] == "early_exit" else "launch_timeout"
            return True


def _extend_wait(index: int, card: str, governance_root: Path, rc: int, *, exited: Callable[[], bool],
                 last_event_at: Callable[[], str | None], recorder: LoopRunRecorder,
                 say: Callable[[str], None], watch: Callable[..., int], watch_args: SimpleNamespace, ready: Callable[[list[str]], bool],
                 stop_when: Callable[[], bool], sleeper: Callable[[float], None] | None, watch_out: io.StringIO,
                 extension: dict[str, Any], unstick: Callable[[], bool] | None = None) -> tuple[int, str]:
    """AIPOS-F237 件③: 唯一哨兵到上限(timeout 且已到上限时刻)而拉起进程仍存活时, 按 wait_extension_decision 续等(同一哨兵、同一 sleeper),
    每次续等进运行记录 launches[].wait_extensions 与日志一行; 不再续等 = launches[].wait_extension_end。哨兵提前结束(未到上限时刻,
    如注入的靶场 watch)/ 进程已退 / 停线请求 = 原判不续等。返回 (最终哨兵退出码, 不再续等的人读原因 | "")。
    AIPOS-F348: exited / last_event_at = 所等进程的判活与最近输出(本 loop 拉起的, 或接续的会话); unstick = 判 idle(本来要终止整个会话)时
    先只结束没有动静的那条命令(stuck_command.end_stuck), 结束成 = 再等一步, 仍受硬上限约束。"""
    from tools.aipos_cli.clock import iso_z

    timeout_rc = declared_exit_code("lybra_agent_watch", "timeout")
    msgs = extension["decl"]["messages"]
    slack = float(watch_args.interval) + 1.0
    count = 0
    expected_end = extension["soft"]  # 本轮哨兵应结束的时刻(首轮 = 上限时刻; 续等轮 = 续等开始 + 续等秒数)
    while rc == timeout_rc and recorder.stop_request() is None and not exited():
        now = utc_now()
        if (expected_end - now).total_seconds() > slack:
            return rc, ""  # 哨兵未到本轮时刻即结束(另有原因, 如注入的靶场 watch)= 原判, 不续等
        decision = wait_extension_decision(governance_root, card, decl=extension["decl"], last_event_at=last_event_at(),
                                           now=now, hard_deadline=extension["hard"], max_wait=extension["max_wait"], slack=slack)
        left = (extension["hard"] - now).total_seconds()
        if decision["kind"] == "idle" and unstick is not None and left > slack and unstick():
            decision = {**decision, "extend": True, "seconds": min(float(extension["decl"]["extension"]["step_seconds"]), left),
                        "hard_cap": float(extension["decl"]["extension"]["hard_cap_factor"]) * float(extension["max_wait"])}
        if not decision["extend"]:
            recorder.wait_extension_end(decision["kind"], decision["reason"])
            say(f"[{index}] extend_end: {decision['line']}")
            return rc, str(decision["line"])
        count += 1
        recorder.wait_extended({"seconds": round(float(decision["seconds"]), 1), "count": count, "reason": decision["reason"],
                                "hard_cap_at": iso_z(extension["hard"])})
        say(f"[{index}] extend: " + str(msgs["extended"]).format(seconds=decision["seconds"], count=count, hard_cap=decision["hard_cap"],
                                                                  reason=decision["reason"]))
        expected_end = utc_now() + timedelta(seconds=float(decision["seconds"]))
        with contextlib.redirect_stdout(watch_out):
            rc = watch(SimpleNamespace(**{**vars(watch_args), "timeout": float(decision["seconds"])}), expect_ready=ready,
                       stop_when=stop_when, **({"sleeper": sleeper} if sleeper is not None else {}))
    return rc, ""


def _wait_extension(contract: dict[str, Any], max_wait: float) -> dict[str, Any]:
    """AIPOS-F237 件③: 续等口径(到上限仍在干活 = 续等至硬上限 hard_cap_factor × 上限, 从此刻起算)。"""
    decl = wait_limits_declaration(contract)
    return {"decl": decl, "soft": utc_now() + timedelta(seconds=max_wait), "max_wait": max_wait,
            "hard": utc_now() + timedelta(seconds=float(decl["extension"]["hard_cap_factor"]) * max_wait)}


def _new_continuation_wakeup(governance_root: Path, recorder: LoopRunRecorder, card: str, contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F348: {"stop_when": 出现了比此刻更新的接续会话} | {}(本卡没有固定会话的拉起记录 = 无从接续)。"""
    from tools.aipos_cli.loop_run_record import latest_launch_session

    if latest_launch_session(governance_root, recorder.meta["task_id"], card, own={}, contract=contract) is None:
        return {}
    probe = ContinuedSession(governance_root, recorder.meta["task_id"], card, contract)
    before = (probe.now() or {}).get("run_id")
    return {"stop_when": lambda: (probe.now() or {"run_id": before})["run_id"] != before}


class ContinuedSession:
    """AIPOS-F348: 本卡接续会话(`lybra session continue`)的此刻实况, 供 loop 等待; 判定唯一 loop_run_record.newest_continuation。"""

    def __init__(self, governance_root: Path, task_id: str, card: str, contract: dict[str, Any]) -> None:
        self.root, self.task_id, self.card, self.contract = governance_root, task_id, card, contract
        self._cache: dict[str, dict[str, Any]] = {}

    def now(self) -> dict[str, Any] | None:
        from tools.aipos_cli.loop_run_record import newest_continuation

        return newest_continuation(self.root, self.task_id, self.card, contract=self.contract, cache=self._cache)

    def starting(self) -> bool:
        """接续命令正持锁(正在拉起, 运行记录还没写出)。"""
        import socket

        from tools.aipos_cli.loop_run_record import latest_launch_session
        from tools.aipos_cli.session_control import _inspect_lock_holder, session_continue_lock_path

        last = latest_launch_session(self.root, self.task_id, self.card, own={}, contract=self.contract)
        return last is not None and _inspect_lock_holder(session_continue_lock_path(self.root, self.card, last["session_id"]),
                                                         socket.gethostname())[0]

    def told(self, cont: dict[str, Any], own_run_id: str) -> bool:
        """接续的会话退出之后已有另一次 loop 收过尾 = 已提示过, 不再因同一件事停下。"""
        from tools.aipos_cli.loop_run_record import _run_files, is_continuation, loop_runs_dir, read_run, run_record_declaration

        decl = run_record_declaration(self.contract)
        for path in _run_files(loop_runs_dir(self.root, self.task_id)):
            meta = self._cache.get(str(path)) or read_run(path, decl)
            if (meta.get("run_id") != own_run_id and not is_continuation(meta) and meta.get("ended_at")
                    and str(meta["ended_at"]) >= str(cont.get("ended_at") or "")):
                return True
        return False


def _continued_session_wait(index: int, step: LoopStep, card: str, governance_root: Path, result: LoopResult, *, contract: dict[str, Any],
                            decl: dict[str, Any], watch: Callable[..., int], watch_args: SimpleNamespace,
                            ready: Callable[[list[str]], bool], say: Callable[[str], None], recorder: LoopRunRecorder,
                            manual: bool) -> str:
    """AIPOS-F348: 等待执行体 / 审计体之前(与手工等待途中)先认本卡接续的会话, 不另拉起。返回:
    "" = 没有接续的会话要等(调用方照常拉起 / 手工等); "ready" = 报告已就绪, 继续推导; "ended" = 已按出口填 result(停线 / 会话已退出而报告
    没写好 / 等到上限)。在跑 = 经唯一哨兵等(会话退出也唤醒), 到上限按 F237 续等; loop 从不因超时结束它。报告就绪后宽限 grace_seconds,
    仍未退 = 请它的看护进程收尾(SIGTERM)。已退而报告没写好 = 立即停下(session_continue_exited); 手工等待时只为同一次退出停一次(told)。"""
    from tools.aipos_cli.session_control import continue_texts, session_line
    from tools.aipos_cli.session_supervisor import supervisor_declaration
    from tools.aipos_cli.stuck_command import stuck_declaration, stuck_texts

    probe = ContinuedSession(governance_root, recorder.meta["task_id"], card, contract)
    wait_timeout, changed = exit_code_for(contract, "wait_timeout"), declared_exit_code("lybra_agent_watch", "change")
    cont = probe.now()
    if (cont is None or not cont["live"]) and probe.starting():
        grace = {**vars(watch_args), "timeout": float(supervisor_declaration()["result_grace_seconds"])}
        with contextlib.redirect_stdout(io.StringIO()):
            watch(SimpleNamespace(**grace), expect_ready=lambda _m: False,
                  stop_when=lambda: recorder.stop_request() is not None or bool((probe.now() or {}).get("live")) or not probe.starting())
        cont = probe.now()
    if cont is None:
        return ""
    texts = continue_texts("zh")  # loop 输出与运行记录同文(运行记录用缺省语言)
    end_reason = str(supervisor_declaration()["end_reasons"]["exited"])

    def _end(message: str, reason: str) -> str:
        step.ok, step.message = False, message
        say(f"[{index}] exit {wait_timeout} — {message}")
        result.outcome, result.exit_code, result.message, result.reason = "wait_timeout", wait_timeout, message, reason
        return "ended"

    def _died(now: dict[str, Any]) -> str:
        diag = ((now.get("launch") or {}).get("diagnosis") or {}).get("line")
        return _end(str(texts["loop_died"]).format(line=session_line(now, card_id=card, lang="zh")) + (f"{diag}" if diag else ""), end_reason)

    if not cont["live"]:
        if cont["report_ready"] or not manual or ready([]):
            return ""
        if probe.told(cont, recorder.run_id):
            say(f"[{index}] session: " + str(texts["loop_told"]).format(line=session_line(cont, card_id=card, lang="zh")))
            return ""
        return _died(cont)

    say(f"[{index}] session: " + str(texts["loop_waiting"]).format(line=session_line(cont, card_id=card, lang="zh")))
    step.launch = {**(step.launch or {}), "continued_run": cont["run_id"], "pid": cont["pid"], "session_id": cont["session_id"]}
    recorder.meta["current_step"].update(mode="attached", hint=None)
    recorder.flush(force=True)
    seen: dict[str, Any] = {"cont": cont, "stuck": None}

    def _look() -> dict[str, Any]:
        now = probe.now()
        if now is not None:
            seen["cont"] = now
            stuck = (now.get("launch") or {}).get("stuck_command") if now["live"] else None
            if stuck and stuck.get("pid") != seen["stuck"]:
                seen["stuck"] = stuck.get("pid")
                say(f"[{index}] " + str(stuck_texts(stuck_declaration(contract), "zh")["status"]).format(
                    task_id=recorder.meta["task_id"], **{k: stuck.get(k) for k in ("programs", "tool", "pid", "since")}))
        return seen["cont"]

    def _stop_when() -> bool:
        return recorder.stop_request() is not None or not _look()["live"]

    extension = _wait_extension(contract, float(watch_args.timeout))
    watch_out = io.StringIO()
    with contextlib.redirect_stdout(watch_out):
        rc = watch(watch_args, expect_ready=ready, stop_when=_stop_when)
    rc, why = _extend_wait(index, card, governance_root, rc, exited=lambda: not _look()["live"], last_event_at=lambda: _look()["last_event_at"],
                           recorder=recorder, say=say, watch=watch, watch_args=watch_args, ready=ready, stop_when=_stop_when, sleeper=None,
                           watch_out=watch_out, extension=extension)
    step.exit_code, step.output = int(rc), watch_out.getvalue().strip()
    if rc != changed and recorder.stop_request() is not None:
        step.ok, step.message = False, "等待中收到停线请求"
        _stop_requested_end(index, governance_root, result, contract=contract, recorder=recorder, say=say)
        return "ended"
    if rc != changed:
        if _look()["live"]:
            return _end(str(texts["loop_still_running"]) + (f"; {why}" if why else ""),
                        str(supervisor_declaration()["end_reasons"]["waiting"]))
        return "ready" if ready([]) else _died(_look())
    how = _collect_continued(watch, watch_args, _look, recorder, decl, texts)
    step.ok, step.message = True, str(texts["loop_collect"]).format(how=how)
    say(f"[{index}] ready: {step.message}")
    return "ready"


def _collect_continued(watch: Callable[..., int], watch_args: SimpleNamespace, look: Callable[[], dict[str, Any]], recorder: LoopRunRecorder,
                       decl: dict[str, Any], texts: dict[str, Any]) -> str:
    """AIPOS-F348: 报告已就绪, 与 loop 自己拉起的同一口径收尾: 宽限 grace_seconds 等会话自行退出; 仍在 = 核对启动指纹后给它的看护进程发 SIGTERM
    (看护进程按 TERM → 等 → KILL 清会话进程组并写退出记录)。返回一句话结果。"""
    import signal

    from tools.aipos_cli.loop_run_record import process_alive

    def _settle(seconds: float) -> dict[str, Any]:
        with contextlib.redirect_stdout(io.StringIO()):
            watch(SimpleNamespace(**{**vars(watch_args), "timeout": seconds, "interval": min(1.0, float(watch_args.interval))}),
                  expect_ready=lambda _m: False, stop_when=lambda: not look()["live"] or recorder.stop_request() is not None)
        return look()

    now, asked = look(), False
    if now["live"]:
        now = _settle(float(decl["grace_seconds"]))
    if now["live"] and process_alive(now["supervisor_pid"], now["supervisor_fingerprint"]):
        try:
            os.kill(int(now["supervisor_pid"]), signal.SIGTERM)
            asked = True
        except ProcessLookupError:  # 刚好自行收尾
            asked = False
        now = _settle(3 * float(decl["terminate_wait_seconds"]))
    if now["live"]:
        return str(texts["loop_collect_left"]).format(pid=now["pid"])
    return str(texts["loop_collect_ended"]).format(seconds=decl["grace_seconds"]) if asked else str(texts["loop_collect_self"])


def _report_slot_listing(artifact: str, overflow: dict[str, Any]) -> str:
    """AIPOS-F240: 本卡报告落点(等待产物所在目录)已有产物清单(相对路径 + 字节数, 至多 artifacts_max 项; 无 = artifacts_none)。只列名, 不读内容。"""
    slot = Path(artifact).parent
    limit = int(overflow["artifacts_max"])
    try:
        files = sorted(p for p in slot.rglob("*") if p.is_file()) if slot.is_dir() else []
        shown = [f"{p.relative_to(slot)}({p.stat().st_size} 字节)" for p in files[:limit]]
    except OSError as exc:  # 清单读不出 = 写明原因(出声), 不阻断续接
        return f"(报告落点 {slot} 产物清单读不出: {type(exc).__name__}: {exc})"
    if len(files) > limit:
        shown.append(f"…另 {len(files) - limit} 项")
    return f"{slot}/ " + "; ".join(shown) if shown else str(overflow["artifacts_none"])


def _overflow_values(governance_root: Path, plan: LaunchPlan, artifact: str, overflow: dict[str, Any]) -> dict[str, str]:
    """AIPOS-F240: 运行中上下文超限续接指令 / 新会话摘要的占位值——卡面路径、本卡此刻要点(推导核 derive_next_step 唯一推导的建议动作,
    含返工 / 复核要点; 截 points_max_chars 字)、报告落点已有产物清单、读法纪律(subagent_kickoff.read_discipline_rule 唯一渲染)。
    推导出错 = 要点处写明原因(不吞, 不阻断续接)。"""
    from tools.aipos_cli.next_resolver import derive_next_step
    from tools.aipos_cli.subagent_kickoff import read_discipline_rule
    from tools.schema_loader import SchemaLoadError

    card_path, _queue = _find_task_in_queue(governance_root, plan.card)
    try:
        derived = derive_next_step(plan.card, governance_root)
        points = str(derived.get("suggested_action") or derived.get("notes") or "(推导核未给建议)")
    except (OSError, ValueError, LookupError, SchemaLoadError) as exc:
        points = f"(本卡此刻要点推导出错: {type(exc).__name__}: {exc}; 以卡面为准)"
    limit = int(overflow["points_max_chars"])
    points = points[:limit] + ("…(已截断, 全文见 lybra next)" if len(points) > limit else "")
    return {"card_path": str(card_path or plan.card), "points": points, "artifacts": _report_slot_listing(artifact, overflow),
            "read_discipline": f"大文件读法: {read_discipline_rule()}"}


def _fresh_session_plan(governance_root: Path, plan: LaunchPlan, base: LaunchPlan, artifact: str, overflow: dict[str, Any],
                        diag: dict[str, Any]) -> tuple[LaunchPlan | None, str]:
    """AIPOS-F240 件②: 无压缩记录的运行中超限 = 新会话重拉计划: 新会话 id(harness 模板 session 声明, harness_launch.session_launch_args
    唯一铸造)+ 原开工稿(plan.kickoff, 不叠加)后附 fresh_note(上次会话最近一条压缩摘要经打码截断; 无 = summary_missing)。
    铸不出新会话 id = (None, 原因)。"""
    from tools.aipos_cli.autonomy_policy import launchable_harnesses
    from tools.aipos_cli.harness_launch import session_launch_args
    from tools.aipos_cli.loop_run_record import session_compaction_summary, top_tool_results_text
    from tools.schema_loader import SchemaLoadError

    try:
        session = session_launch_args(launchable_harnesses().get(base.harness) or {}, base.harness, base.card)
    except (ValueError, SchemaLoadError) as exc:
        return None, f"新会话 id 铸不出: {exc}"
    if session is None:
        return None, f"harness {base.harness} 模板无 session 声明, 无从新开会话"
    summary = (session_compaction_summary(base.harness, base.session_id, int(overflow["summary_max_chars"]))
               or str(overflow["summary_missing"]).format(top=top_tool_results_text(diag)))
    values = _overflow_values(governance_root, base, artifact, overflow)
    note = str(overflow["fresh_note"]).format(session_id=base.session_id, summary=summary, artifacts=values["artifacts"],
                                              read_discipline=values["read_discipline"])
    return base.fresh_session(session[0], f"{plan.kickoff}\n\n{note}"), ""


def _end_stuck_command(index: int, card: str, governance_root: Path, recorder: LoopRunRecorder, stuck: Any, say: Callable[[str], None]) -> bool:
    """AIPOS-F348: 只结束会话里没有动静的那条命令(次数受 stuck_command.end_max_per_launch 约束), 记 launches[].commands_ended; True = 已结束。"""
    from tools.aipos_cli.stuck_command import describe, end_stuck

    launch = recorder.active_launch() or {}
    done = end_stuck(launch, stuck.decl, already_ended=len(launch.get("commands_ended") or []))
    if done is None:
        return False
    if not done["ended"]:
        say(f"[{index}] stuck_command: " + describe(done, stuck.decl, "end_failed", task_id=card, governance_root=governance_root, lang="zh",
                                                  residual=done["residual"], detail=done["detail"]))
        return False
    recorder.command_ended({"pid": done["pid"], "programs": done["programs"], "tool": done["tool"], "by": "loop"})
    say(f"[{index}] stuck_command: " + describe(done, stuck.decl, "ended_at_limit", task_id=card, governance_root=governance_root, lang="zh"))
    return True


def _should_resume(plan: LaunchPlan, returncode: Any, resumed: int, remaining_seconds: float) -> bool:
    """AIPOS-F171B 件②: 是否同会话续接(唯一判定)——固定了会话、进程以 exit 0 自行结束(非 0 / 被信号终止 = 维持早退原判)、
    续接未达上限、等待仍有剩余时长。"""
    return bool(plan.session_id) and returncode == 0 and resumed < int(plan.resume_max) and remaining_seconds > 0


def _launch_once(index: int, step: LoopStep, plan: LaunchPlan, governance_root: Path, result: LoopResult, *,
                 contract: dict[str, Any], decl: dict[str, Any], watch: Callable[..., int], watch_args: SimpleNamespace,
                 ready: Callable[[list[str]], bool], say: Callable[[str], None], actor: str, envelope_id: str,
                 recorder: LoopRunRecorder, resume: int, resume_why: str = "", extension: dict[str, Any] | None = None,
                 resume_kind: str = "") -> dict[str, Any]:
    """一次拉起(resume=0)或同会话第 resume 次续接: 起进程 → 留痕 → 经唯一哨兵等待 → 收尾清进程组(调用方须已在 _signals_raise_interrupt 内)。
    返回 {outcome: artifact_ready | early_exit | timeout | launch_failed | record_failed, returncode, watch_rc, stderr_tail};
    launch_failed / record_failed 已按出口填 result。"""
    wait_timeout = exit_code_for(contract, "wait_timeout")
    terminate_wait = float(decl["terminate_wait_seconds"])
    where = f"{plan.location.get('host') or '本机'}:{plan.cwd}"
    harness: LaunchedHarness | None = None
    launch_error: OSError | None = None
    outcome = "error"
    session = f"; session={plan.session_id}; resume={resume}/{plan.resume_max}" if plan.session_id else ""
    try:
        with _signals_deferred() as early:  # Popen 期间不被打断(打断 = 子进程已起而无人持有 → 孤儿)
            try:
                harness = LaunchedHarness(plan, decl, say)
            except OSError as exc:
                launch_error = exc
        if harness is None:
            if early:
                raise LoopInterrupted(early[0])
            step.ok, step.message = False, f"拉起 {plan.harness} 失败({type(launch_error).__name__}: {launch_error}); 手工模式: {plan.manual_hint}"
            say(f"[{index}] exit 3 — {step.message}")
            result.outcome, result.exit_code, result.message = "wait_timeout", wait_timeout, step.message
            result.reason = "launch_failed"
            return {"outcome": "launch_failed"}
        step.launch = {**(step.launch or {}), "pid": harness.pid, "pgid": harness.pgid, "remote_pgid": harness.remote_pgid}
        remote_part = f" remote_pgid={harness.remote_pgid}(经 ssh, kickoff 经 stdin)" if plan.remote else ""
        what = (f"同会话续接 {resume}/{plan.resume_max} 指令" if resume
                else f"工位 my-tasks --task-id {plan.card} next_card.kickoff" + (f" + 上次运行摘要({resume_kind})" if resume_kind else ""))
        say(f"[{index}] launch: {plan.harness} @ {where} pid={harness.pid} pgid={harness.pgid}{remote_part}(信封 {envelope_id} launch_harnesses 授权; "
            f"kickoff = {what}; 禁提权 {harness.privilege_guard['state']}: {harness.privilege_guard['detail']}; "
            f"模型 {model_label(plan.model)}" + (f"; 会话 {plan.session_id}" if plan.session_id else "") + ")")
        recorder.launch_started(plan, harness, resume=resume, resume_why=resume_why, resume_kind=resume_kind)
        if early:
            raise LoopInterrupted(early[0])
        failure = _session_event(governance_root, plan.card, actor, "harness_launch",
                                 f"harness={plan.harness}; transport={plan.location.get('transport')}; host={plan.location.get('host') or '(本机, 存量缺 host)'}; "
                                 f"workstation={plan.cwd}; pid={harness.pid}; pgid={harness.pgid}; remote_pgid={harness.remote_pgid}; envelope={envelope_id}; "
                                 f"privilege_guard={harness.privilege_guard['state']}({harness.privilege_guard['detail']}); "
                                 f"model={(plan.model or {}).get('model') or '(未传, pi 缺省)'}({(plan.model or {}).get('source')}){session}")
        if failure:
            outcome = "record_failed"
            step.ok, step.message = False, f"拉起事件写不进 {plan.card} session record({failure}), 已终止进程组; 拉起须留痕(fail-closed)"
            say(f"[{index}] exit 4 — {step.message}")
            result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), step.message
            result.reason = "launch_record_failed"
            return {"outcome": "record_failed"}
        running = harness

        def _pump(seconds: float) -> None:  # 唯一哨兵的 sleeper: 读拉起进程输出(select 事件驱动), 再按节流落运行记录
            running.pump(seconds)
            recorder.flush()
            stuck.check()

        def _unstick() -> bool:  # AIPOS-F348: 到上限而会话卡在一条命令上 = 先只结束这条命令
            return _end_stuck_command(index, plan.card, governance_root, recorder, stuck, say)

        stuck = StuckWatch(recorder, governance_root=governance_root, task_id=recorder.meta["task_id"],
                           say=lambda line: say(f"[{index}] stuck_command: {line}"), contract=contract)
        watch_out = io.StringIO()

        def _stop_when() -> bool:  # 进程退出或本运行收到停线请求(AIPOS-F231 件②)都唤醒
            return running.exited() or recorder.stop_request() is not None

        with contextlib.redirect_stdout(watch_out):
            rc = watch(watch_args, expect_ready=ready, stop_when=_stop_when, sleeper=_pump)
        extension_end = ""
        if extension is not None:  # AIPOS-F237 件③: 到上限仍在干活 = 续等(不先杀)
            rc, extension_end = _extend_wait(index, plan.card, governance_root, rc, exited=harness.exited,
                                             last_event_at=recorder.launch_last_event_at, recorder=recorder, say=say, watch=watch,
                                             watch_args=watch_args, ready=ready, stop_when=_stop_when, sleeper=_pump,
                                             watch_out=watch_out, extension=extension, unstick=_unstick)
        step.exit_code, step.output = int(rc), watch_out.getvalue().strip()
        if rc != declared_exit_code("lybra_agent_watch", "change") and recorder.stop_request() is not None:
            # AIPOS-F231 件②: 先存现场(进程仍在 = 退出状态 unknown), finally 收尾按 TERM → 等 → KILL 终止整个进程组
            from tools.aipos_cli.loop_run_record import stop_declaration, stop_snapshot

            unknown = str(stop_declaration(contract)["unknown"])
            recorder.flush(force=True)
            snaps = [stop_snapshot(x, unknown=unknown) for x in recorder.meta.get("launches") or [] if isinstance(x, dict)]
            if snaps:
                snaps[-1] = stop_snapshot(recorder.meta["launches"][-1], unknown=unknown, stderr_tail=list(harness.stderr_tail))
                if not harness.exited():
                    snaps[-1]["returncode"] = unknown
            recorder.stop_saved(snaps, note=str((recorder.stop_request() or {}).get("note") or ""))
            outcome = "stopped"
            step.ok, step.message = False, f"等待中收到停线请求, 已存现场, 终止拉起的 {plan.harness} 进程组"
            say(f"[{index}] stop: {step.message}")
            return {"outcome": outcome}
        if rc == declared_exit_code("lybra_agent_watch", "change"):  # AIPOS-F101 件③: 哨兵退出码读声明
            outcome = "artifact_ready"
            harness.pump(float(decl["grace_seconds"]))  # 宽限期内自行退出即收尾(输出照常汇总)
            detail = "宽限期内自行退出" if harness.exited() else f"宽限 {decl['grace_seconds']}s 后终止进程组"
            step.ok, step.message = True, f"产物就绪(拉起的 {plan.harness} 进程: {detail})"
            say(f"[{index}] ready: {step.output}")
            return {"outcome": outcome}
        if harness.exited():
            outcome = "early_exit"
            harness.pump(terminate_wait)  # 进程已退出: 读尽管道余量(EOF 即返回)再取 stderr 末尾
            return {"outcome": outcome, "returncode": harness.proc.returncode, "watch_rc": rc, "stderr_tail": list(harness.stderr_tail), "last_words": harness.last_words()}
        outcome = "timeout"
        return {"outcome": outcome, "returncode": None, "watch_rc": rc, "stderr_tail": [], "extension_end": extension_end}
    except LoopInterrupted as exc:
        if harness is not None:
            outcome = f"interrupted(signal {exc.signum})"
            step.ok, step.message = False, f"loop 收到信号 {exc.signum}: 已终止拉起的 {plan.harness} 进程组"
            say(f"[{index}] interrupted — {step.message}")
        raise
    finally:
        if harness is not None:
            with _signals_deferred() as pending:  # 清进程组与收尾留痕期间不被信号打断; 期间到的信号清完再按 LoopInterrupted 抛
                how = harness.terminate_group(terminate_wait)
                harness.close()
                say(harness.counts_line())
                step.launch = {**(step.launch or {}), "outcome": outcome, "returncode": harness.proc.returncode, "termination": how}
                recorder.launch_ended(outcome, harness.proc.returncode, how)
                failure = _session_event(governance_root, plan.card, actor, "harness_exit",
                                         f"harness={plan.harness}; pid={harness.pid}; outcome={outcome}; returncode={harness.proc.returncode}; "
                                         f"termination={how}{session}")
                if failure:
                    say(f"[{index}] warning — 收尾事件写不进 {plan.card} session record: {failure}")
                    step.launch["exit_event_error"] = failure
            if pending:
                raise LoopInterrupted(pending[0])


# ---------------------------------------------------------------------------
# 件① 主循环
# ---------------------------------------------------------------------------

def run_loop(
    task_id: str,
    governance_root: Path,
    *,
    connection_json: str | None = None,
    actor: str | None = None,
    policy_id: str | None = None,
    max_steps: int | None = None,
    max_wait: float | None = None,
    interval: float | None = None,
    out: TextIO | None = None,
    derive: Callable[[str, Path], dict[str, Any]] = derive_next_step,
    execute: Callable[..., dict[str, Any]] = execute_derived_action,
    watch: Callable[..., int] | None = None,
    now: datetime | None = None,
    no_launch: bool = False,
    deploy_guard: Any | None = None,
    wait_reexec: "WaitReexec | None" = None,
    continues_run: str | None = None,
) -> LoopResult:
    """有界推进一张卡。返回 LoopResult(exit_code 按 verbs.schema lybra_loop.exit_codes)。

    derive/execute/watch 可注入(靶场用), 缺省 = 产品唯一实现。
    AIPOS-F95: no_launch=True = 不拉起 harness(手工模式); 拉起等待期间收到 SIGINT/SIGTERM/SIGHUP → 清进程组后抛 LoopInterrupted。
    AIPOS-F152 件①: deploy_guard 缺省 = 本进程的 deploy_runtime.DeployGuard(运行代码非部署快照 = 不适用, 行为不变); 靶场可注入。
    AIPOS-F166 件①: wait_reexec = 等待步遇部署更新的续等口(CLI 注入 exec_into_snapshot; None = 原 deploy_changed 行为);
    continues_run = 续等关联的上一运行 run_id(re-exec 来的新进程由 --continues-run 带入, 落运行记录 continues_run)。
    """
    out = out or sys.stdout
    governance_root = Path(governance_root)
    contract = load_loop_contract()
    max_steps = int(max_steps if max_steps is not None else parameter_default(contract, "max_steps"))
    # AIPOS-F185 件①: 未显式给 --max-wait 时缺省按本卡执行方式取(loop_wait_limit, 读卡后定); 此处只核显式值
    explicit_wait = None if max_wait is None else float(max_wait)
    max_wait = explicit_wait if explicit_wait is not None else float(parameter_default(contract, "max_wait"))
    interval = float(interval if interval is not None else parameter_default(contract, "interval"))
    if max_steps < 1 or max_wait <= 0 or interval <= 0:
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"),
                          "--max-steps ≥1, --max-wait >0, --interval >0 为硬约束")
    allowed_verbs = set(contract["envelope"].get("allowed_verbs") or [])
    if watch is None:
        from tools.aipos_cli.agent_watch_fs import run_fs_watch as watch  # noqa: F811 — 唯一哨兵

    # AIPOS-F107 件①: 输出端断开(ssh 断线/管道关闭)→ 静默丢弃, 不打断拉起期清理; AIPOS-F131 件③: 记录建好后同写日志
    say = _RunOutput(TolerantOutput(out))

    # AIPOS-F122 件③: 存量冻结卡拒推进(判定唯一实现 legacy_baseline.frozen_tasks, 经推导核同一硬停项 legacy_frozen_stop;
    # 先于找卡与信封校验——冻结卡不该得到「无信封 exit 5」之类误导出口)
    from tools.aipos_cli.next_resolver import legacy_frozen_stop

    frozen_stop = legacy_frozen_stop(governance_root, task_id)
    if frozen_stop is not None:
        msg = "; ".join(frozen_stop["missing_records"])
        say(f"lybra loop {task_id}: exit {exit_code_for(contract, 'not_derivable')} — {msg}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), msg,
                          missing_records=frozen_stop["missing_records"], suggested_action=frozen_stop["suggested_action"])

    # 卡存在性
    task_path, _queue_dir = _find_task_in_queue(governance_root, task_id)
    if not task_path:
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"),
                          f"queue 目录中找不到任务卡 {task_id}", missing_records=[f"任务卡 {task_id}"])
    try:
        task_fm = _read_frontmatter(task_path)
    except FrontmatterReadError as exc:
        # AIPOS-F100 件②: 卡读不出 = 硬停 exit 4 点名文件与出口(不据空卡面找信封/推导)
        stop = frontmatter_unreadable_stop(task_id, exc)
        say(f"lybra loop {task_id}: exit 4 — {exc}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), str(exc),
                          missing_records=stop["missing_records"], suggested_action=stop["suggested_action"])
    # AIPOS-F185 件①: 等交回上限(显式 > 子 agent 执行方式缺省 / 项目覆盖 > 参数缺省), 来源写进首行
    max_wait, wait_source, wait_mode, wait_floor = loop_wait_limit(governance_root, task_id, task_fm, contract=contract,
                                                                   explicit=explicit_wait)
    # AIPOS-F78 前置零②: 驱动方身份=显式 --actor → 工位声明(.lybra/role instance)→ connection.json 驱动方 token 实例; 禁占位 advisor
    driver_actor = actor or _driver_actor(governance_root, connection_json=connection_json)
    if not driver_actor:
        msg = f"驱动方身份解析不到: 缺 {DRIVER_ACTOR_MISSING}(或显式 --actor)"
        say(f"lybra loop {task_id}: exit 4 — {msg}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), msg,
                          missing_records=[DRIVER_ACTOR_MISSING])

    from tools.aipos_cli.handoff_takeover import begin_drive, change_refusal, delegate_connection_json, end_drive, explain_token_refusal

    connection_json = connection_json or delegate_connection_json(governance_root, driver_actor)
    # AIPOS-F134 件①: 驱动方实例须有自己的凭据(按实例挑, 禁回落连接文件里首个驱动方 token——同一治理根多顾问实例时会冒名)
    from tools.aipos_cli.next_resolver import driver_token_refusal

    token_refusal = explain_token_refusal(governance_root, driver_actor, driver_token_refusal(governance_root, driver_actor, connection_json))
    if token_refusal:
        msg = f"驱动方 {driver_actor} 凭据不可用, 拒跑: {token_refusal}"
        say(f"lybra loop {task_id}: exit 4 — {msg}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), msg,
                          missing_records=[f"驱动方实例 {driver_actor} 的凭据条目(connection.json tokens[].agent_instance)"])

    # AIPOS-F306 件②: 受托代位驱动(roles.schema driver.fallback_driver_roles = lybra-advisor)须持有效 Owner 委托(覆盖本项目 +
    # op project_advance; 唯一判定 owner_delegation.resolve_driver_delegation)。拒 = 不起 loop、未建运行记录(零写入);
    # 项目顾问直驱不经此核(driver_mode = project_advisor, 既有路径逐字不变)。
    from tools.aipos_cli.owner_delegation import resolve_driver_delegation
    from tools.aipos_cli.workspace_config import resolve_home_root
    from tools.schema_loader import SchemaLoadError

    try:
        delegation = resolve_driver_delegation(resolve_home_root(), governance_root, driver_actor)
    except (SchemaLoadError, OSError, ValueError, KeyError, TypeError) as exc:  # 声明读不出 / 委托档读不出 = fail-closed
        delegation = {"allowed": False, "code": type(exc).__name__, "message": str(exc)}
    if not delegation.get("allowed"):
        msg = f"驱动方 {driver_actor} 代位委托不成立, 拒跑(fail-closed): [{delegation.get('code')}] {delegation.get('message')}"
        say(f"lybra loop {task_id}: exit 4 — {msg}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), msg, missing_records=[msg])
    driver_trace = (
        {k: delegation.get(k) for k in ("driver_mode", "delegation_id")}
        if str(delegation.get("driver_mode") or "") == "delegated_master_advancer"
        else None
    )

    held = change_refusal(governance_root, task_id, driver_actor, need_takeover=False)  # AIPOS-F353: 别人接手中的卡不推进(零写入)
    if held is not None:
        say(f"lybra loop {task_id}: exit 4 — {held}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), str(held), missing_records=[str(held)])

    # AIPOS-F131 件①③: 运行记录 + 日志(落点 project.json paths.loop_runs_root)。建不起来 = 拒跑 exit 4(运行须可查, 不裸跑)
    try:
        recorder = LoopRunRecorder(governance_root, task_id, driver=driver_actor, contract=contract, warn=say)
    except (LoopRunRecordError, SchemaLoadError) as exc:
        msg = f"loop 运行记录建不起来, 拒跑(运行须可查, fail-closed; 落点声明 project.json paths.loop_runs_root): {exc}"
        say(f"lybra loop {task_id}: exit 4 — {msg}")
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), msg, missing_records=[msg])
    say.recorder = recorder
    if driver_trace:  # AIPOS-F306 件②: 受托代位 → loop_run 记录写 driver_mode + delegation_id(直驱不写)
        recorder.set_driver_delegation(driver_trace["driver_mode"], driver_trace["delegation_id"])
    say(f"lybra loop {task_id}: run_record={recorder.path} log={recorder.log_path}(进度: lybra loop status --task-id {task_id})")
    refused = _single_instance_refusal(task_id, governance_root, recorder, contract=contract, say=say)
    if refused is not None:  # AIPOS-F171B 件①: 同卡已有存活 loop = 拒(未推进任何步)
        return refused
    held, taken_now = begin_drive(governance_root, task_id, driver_actor, lambda line: say(f"lybra loop {task_id}: {line}"))
    if held is not None:
        code = exit_code_for(contract, "not_derivable")
        say(f"lybra loop {task_id}: exit {code} — {held}")
        recorder.end(outcome="not_derivable", exit_code=code, reason="not_derivable", message=str(held))
        return LoopResult(task_id, "not_derivable", code, str(held), missing_records=[str(held)], reason="not_derivable",
                          run_record=str(recorder.path), run_log=str(recorder.log_path))
    try:
        paused = card_paused_stop(governance_root, task_id)  # AIPOS-F231 件①: Owner 暂停的卡 = 拒起(先于信封校验, 未推进任何步)
    except (FrontmatterReadError, OSError, ValueError) as exc:
        msg = f"本卡暂停判定读不出(Owner 决策记录), 拒跑(fail-closed): {type(exc).__name__}: {exc}"
        say(f"lybra loop {task_id}: exit {exit_code_for(contract, 'not_derivable')} — {msg}")
        recorder.end(outcome="not_derivable", exit_code=exit_code_for(contract, "not_derivable"), reason="not_derivable", message=msg)
        return LoopResult(task_id, "not_derivable", exit_code_for(contract, "not_derivable"), msg, missing_records=[msg], reason="not_derivable",
                          run_record=str(recorder.path), run_log=str(recorder.log_path))
    if paused is not None:
        msg = f"本卡已被 Owner 暂停, loop 拒起(未推进任何步, 不派审计、不请求资源): {paused['pause']['line']}"
        code = exit_code_for(contract, "not_derivable")
        say(f"lybra loop {task_id}: exit {code} — {msg}")
        recorder.end(outcome="not_derivable", exit_code=code, reason=str(paused["pause"]["end_reason"]), message=msg)
        return LoopResult(task_id, "not_derivable", code, msg, missing_records=list(paused["missing_records"]),
                          suggested_action=str(paused["suggested_action"]), reason=str(paused["pause"]["end_reason"]),
                          run_record=str(recorder.path), run_log=str(recorder.log_path))
    if continues_run:  # AIPOS-F166 件①: 等待步遇部署更新 re-exec 而来, 与上一运行记录明确关联
        recorder.set_continues(str(continues_run))
        say(f"lybra loop {task_id}: 续等(AIPOS-F166): 接上一运行 {continues_run}(等待中部署已更新, 已 re-exec 到本部署快照, "
            "从同一等待步续等; 已落的步不重复)")
    # AIPOS-F152 件①: 记下本次运行的代码(部署快照 + 提交), 之后每步比对 current
    from tools.aipos_cli.deploy_runtime import DeployGuard

    guard = deploy_guard if deploy_guard is not None else DeployGuard.for_running_process()
    recorder.set_deploy(guard.describe())
    # AIPOS-F225 件②: 起跑环境指纹(验证根声明; 部署提交在 deploy 段)= 自动重新派审变化判据的基线(next_resolver.auto_reaudit_check)
    from tools.aipos_cli.next_resolver import current_env

    recorder.set_env({"validation_roots_digest": current_env(governance_root, guard.describe())["validation_roots_digest"]})
    if guard.applicable:
        say(f"lybra loop {task_id}: 运行部署快照 {guard.running.release}(commit {guard.baseline}); 每步比对 "
            f"{guard.running.describe()['deploy_current']}, 部署一变即停下(deploy_changed)"
            + ("; 手工等待步中部署一变 = 换新快照从同一等待步续等(re-exec, AIPOS-F166); 两步之间部署一变 = 换新快照从当前推导点续跑"
               "(re-exec, AIPOS-F241; 连续换快照超上限才停下)" if wait_reexec is not None else ""))
    holder = LoopResult(task_id, "completed", exit_code_for(contract, "completed"), "")
    try:
        result = _run_enveloped(task_id, governance_root, holder, task_fm=task_fm, driver_actor=driver_actor, policy_id=policy_id,
                                now=now, connection_json=connection_json, contract=contract, max_steps=max_steps, max_wait=max_wait,
                                interval=interval, allowed_verbs=allowed_verbs, say=say, derive=derive, execute=execute,
                                watch=watch, no_launch=no_launch, recorder=recorder, guard=guard, wait_reexec=wait_reexec,
                                wait_source=wait_source, wait_mode=wait_mode, wait_floor=wait_floor)
    except LoopInterrupted as exc:
        recorder.end(outcome="interrupted", exit_code=128 + exc.signum, reason="interrupted", message=f"收到信号 {exc.signum}",
                     steps=holder.steps)
        raise
    except BaseException as exc:  # 记下崩溃原因后原样抛出(不吞)
        recorder.end(outcome="crashed", exit_code=1, reason="crashed", message=f"{type(exc).__name__}: {exc}", steps=holder.steps)
        raise
    recorder.end(outcome=result.outcome, exit_code=result.exit_code, reason=result.reason or result.outcome, message=result.message,
                 steps=result.steps)
    result.run_record, result.run_log = str(recorder.path), str(recorder.log_path)
    end_drive(governance_root, task_id, driver_actor, completed=result.exit_code == exit_code_for(contract, "completed"),
              idle=taken_now and not result.steps, say=lambda line: say(f"lybra loop {task_id}: {line}"))
    if result.exit_code == exit_code_for(contract, "completed"):
        # AIPOS-F147 件①: 出口 0 = 已结案且已落账, 但本次运行记录的终态写在落账之后——补一次落账(N6 同一提交口, 范围已落账 = no-op);
        # 失败不改 loop 结果(推进已完成), 结果行如实输出; 该记录(已结束)在本卡落账判据内, lint / 下次 loop 会再点名
        import subprocess

        from tools.aipos_cli.governance_commit import reland_after_write

        try:
            say(reland_after_write(governance_root, task_id, driver_actor, what="loop 运行记录终态")["line"])
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            say(f"补落账: {task_id} loop 运行记录终态 失败({type(exc).__name__}: {exc}); 出口: lybra loop --task-id {task_id}(推导核派生 N6 落账步)")
    return result


def _revoked_end_reason() -> str:
    """AIPOS-F225: 撤回自动放行后卡停住的结束原因(声明 verbs.schema lybra_owner_inbox.tiers.tier2.auto_release.revoked_end_reason)。"""
    from tools.aipos_cli.owner_inbox import auto_release_declaration

    return str(auto_release_declaration()["revoked_end_reason"])


def _auto_reaudit(index: int, task_id: str, governance_root: Path, *, guard: Any, actor: str, say: Callable[[str], None]) -> bool:
    """AIPOS-F225 件②: 审计连续 BLOCK 时第二档自动重新派审(判定唯一 next_resolver.auto_reaudit_check, 现值 = 本运行部署提交 + 验证根声明)。
    成立 = 落一条自动放行记录(owner_inbox.write_auto_release; 该记录即连续 BLOCK 计数的界, next_resolver.owner_reaudit_ruling 同读)并返回 True
    (调用方续推: 推导核随即派下一轮审计); 不成立 = 输出原因, False(按原结束原因停, loop status 判第二档未变化 = advisor_fix)。"""
    from tools.aipos_cli.next_resolver import auto_reaudit_check, auto_reaudit_declaration, current_env
    from tools.aipos_cli.owner_inbox import write_auto_release

    check = auto_reaudit_check(governance_root, task_id, env=current_env(governance_root, guard.describe()))
    if not check["eligible"]:
        say(f"[{index}] auto_reaudit: 不自动重新派审 — {check['why']}")
        return False
    decl = auto_reaudit_declaration()
    basis = str(decl["texts"]["basis"]).format(audit_task_id=check["audit_task_id"], verdict_id=check["verdict_id"], changes=check["changes"])
    written = write_auto_release(governance_root, task_id, str(decl["kind"]), released_by=actor, basis=basis, verdict_ref=str(check["verdict_id"]),
                                 evidence={"baseline": check["baseline"], "current": check["current"]})
    say(f"[{index}] auto_reaudit: 第二档自动重新派审 {written['auto_release_id']}(记录 {written['path']}; Owner 可撤回) — {basis}")
    return True


def _single_instance_refusal(task_id: str, governance_root: Path, recorder: LoopRunRecorder, *, contract: dict[str, Any],
                             say: Callable[[str], None]) -> LoopResult | None:
    """AIPOS-F171B 件①: 同卡单实例(loop 启动唯一口; 判定唯一实现 loop_run_record.live_run_conflict, 与 lybra loop status 同一 judge_run)。
    本运行记录已落盘后判: 先于本运行的同卡 loop 仍存活 = 本运行以 single_instance.end_reason 结束(exit_codes 同名), 不推进任何步;
    运行记录读不出 = 无从判定, 拒跑(not_derivable, fail-closed)。None = 可继续。"""
    from tools.aipos_cli.loop_run_record import live_run_conflict, single_instance_declaration

    end_reason = str(single_instance_declaration(contract)["end_reason"])
    status_cmd = f"lybra loop status --task-id {task_id} --workspace-root {governance_root}"
    try:
        conflict = live_run_conflict(governance_root, task_id, own=recorder.meta, contract=contract)
    except LoopRunRecordError as exc:
        msg = f"本卡运行记录读不出, 无从判定是否已有 loop 在跑, 拒跑(fail-closed): {exc}"
        code = exit_code_for(contract, "not_derivable")
        say(f"lybra loop {task_id}: exit {code} — {msg}")
        recorder.end(outcome="not_derivable", exit_code=code, reason="not_derivable", message=msg)
        return LoopResult(task_id, "not_derivable", code, msg, missing_records=[msg], reason="not_derivable",
                          run_record=str(recorder.path), run_log=str(recorder.log_path))
    if conflict is None:
        return None
    code = exit_code_for(contract, end_reason)
    say(f"lybra loop {task_id}: exit {code} — {conflict['message']}")
    recorder.end(outcome=end_reason, exit_code=code, reason=end_reason, message=conflict["message"])
    return LoopResult(task_id, end_reason, code, conflict["message"], suggested_action=status_cmd, reason=end_reason,
                      run_record=str(recorder.path), run_log=str(recorder.log_path))


def _run_enveloped(task_id: str, governance_root: Path, result: LoopResult, *, task_fm: dict[str, Any], driver_actor: str,
                   policy_id: str | None, now: datetime | None, connection_json: str | None, contract: dict[str, Any],
                   max_steps: int, max_wait: float, interval: float, allowed_verbs: set[str], say: _RunOutput,
                   derive: Callable[[str, Path], dict[str, Any]], execute: Callable[..., dict[str, Any]],
                   watch: Callable[..., int], no_launch: bool, recorder: LoopRunRecorder, guard: Any,
                   wait_reexec: "WaitReexec | None" = None, wait_source: str = "", wait_mode: str | None = None,
                   wait_floor: dict[str, Any] | None = None) -> LoopResult:
    # 件③ 信封(启动前校验; 无信封 exit 5 带申领出口, 禁裸跑); 身份集合含工位角色名(可为自定义角色)
    # AIPOS-F134 件①: 驱动方角色名按本次驱动方实例取(其凭据条目的 role), 故在 driver_scope 内解析(否则取的是工位声明/首个驱动方)
    with driver_scope(actor=driver_actor, policy_id=policy_id):
        driver_role = _driver_role_name(governance_root, connection_json)
    choice: list[str] = []
    if policy_id:
        # AIPOS-F185 件③(gap #163): 显式 --envelope(续跑命令一律带)已被同驱动方更新信封接替 = 改用接替者(接替判定唯一实现
        # autonomy_policy._supersession, 看板信封页 / 收件箱同读; 接替者范围 ⊇ 旧信封), 旧信封不再被消耗; 接替者仍经同一判据核验
        from tools.aipos_cli.autonomy_policy import envelope_successor

        seen = {str(policy_id)}
        successor = envelope_successor(governance_root, str(policy_id), now=now)
        while successor and successor not in seen:
            choice.append(f"显式信封 {policy_id} 已被同驱动方更新信封 {successor} 接替(看板信封页 / 收件箱同一判定), 改用 {successor}, "
                          f"旧信封不再消耗; 续跑请带 --envelope {successor}")
            seen.add(successor)
            policy_id = successor
            successor = envelope_successor(governance_root, str(policy_id), now=now)
    policy, reasons = find_envelope(
        governance_root, task_id=task_id, task_fm=task_fm, driver_actor=driver_actor, policy_id=policy_id, now=now,
        driver_role=driver_role, notes=choice,
    )
    if policy is None and policy_id:
        # AIPOS-F166 件②: 显式 --envelope(续跑命令一律带)的信封额度用尽 / 已过期 = 专门出口(用量/上限/到期 + 续签命令), 不给泛化申领出口
        ending = _envelope_ending(governance_root, policy_id, task_id=task_id, task_fm=task_fm, driver_actor=driver_actor,
                                  driver_role=driver_role, what="loop 启动校验不过, 未推进任何步", now=now)
        if ending is not None:
            recorder.set_envelope(str(policy_id))
            recorder.set_envelope_state(ending["state"])
            say(f"lybra loop {task_id}: exit {exit_code_for(contract, 'no_envelope')} — {ending['message']}")
            return LoopResult(task_id, "no_envelope", exit_code_for(contract, "no_envelope"), ending["message"], envelope=str(policy_id),
                              suggested_action=ending["suggested_action"], reason=ending["reason"])
    if policy is None:
        # AIPOS-F224 件②: 项目有常设授权而不覆盖本卡 = 授权越界出口(owner_needed, 点名维度 + 一次扩大授权), 不给新开信封的申领出口
        ending = authorization_ending(governance_root, task_id=task_id, task_fm=task_fm, driver_actor=driver_actor, driver_role=driver_role,
                                      what="loop 启动校验不过, 未推进任何步", now=now)
        if ending is not None:
            recorder.set_envelope(str(ending["authorization_id"]))
            recorder.set_envelope_state(ending["state"])
            say(f"lybra loop {task_id}: exit {exit_code_for(contract, 'no_envelope')} — {ending['message']}")
            return LoopResult(task_id, "no_envelope", exit_code_for(contract, "no_envelope"), ending["message"],
                              envelope=str(ending["authorization_id"]), suggested_action=ending["suggested_action"], reason=ending["reason"])
        hint = mint_hint(task_id=task_id, task_fm=task_fm, driver_actor=driver_actor, now=now, governance_root=governance_root)
        msg = "无有效 autonomy 信封, 拒绝裸跑。\n" + "\n".join(f"  - {r}" for r in reasons) + f"\n申领出口(Owner 亲自敲):\n  {hint}"
        say(f"lybra loop {task_id}: exit 5 — {msg}")
        return LoopResult(task_id, "no_envelope", exit_code_for(contract, "no_envelope"), msg, suggested_action=hint)
    envelope_id = str(policy.get("policy_id"))
    recorder.set_envelope(envelope_id)
    # AIPOS-F237 件②: 等交回上限及来历进运行记录(推导依据; 首行同文)
    recorder.set_wait_limit({"seconds": max_wait, "source": wait_source, "mode": wait_mode, "full_runs": wait_floor})
    wait_note = f"(等交回上限: {wait_source})" if wait_source else ""
    say(f"lybra loop {task_id}: envelope={envelope_id} driver={driver_actor} max_steps={max_steps} max_wait={max_wait:g}s{wait_note}")
    for line in choice:  # AIPOS-F185 件③: 写明用的是哪个信封(挑选说明 / 显式信封已被接替而改用)
        say(f"lybra loop {task_id}: 信封: {line}")
    from tools.aipos_cli.autonomy_policy import authorization_notices, is_authorization, project_authorization_declaration

    if is_authorization(policy):  # AIPOS-F224 件②: 授权告知(80% / 到期前 N 天; 第二档, 不阻塞)
        for why in authorization_notices(governance_root, envelope_id, now=now):
            say(f"lybra loop {task_id}: " + project_authorization_declaration()["messages"]["notice"].format(authorization_id=envelope_id, why=why))

    result.envelope = envelope_id
    from tools.aipos_cli.machine_zone import card_owner_refusal

    refusal = card_owner_refusal(governance_root, task_id, task_fm, driver_actor=driver_actor, policy=policy)
    if refusal:  # AIPOS-F156 件②(gap #140): 卡归属 ≠ 驱动方且非总顾问 = 拒(防跑走别人的卡; 例行清单之外, 该停)
        say(f"lybra loop {task_id}: exit {exit_code_for(contract, 'not_derivable')} — {refusal}")
        result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), refusal
        result.reason = "card_owner_mismatch"
        return result
    # AIPOS-F90 件①: 已校验的驱动方身份与信封贯穿推导核与执行体(派生 claim/return/verdict/close 带同一 owner_policy_ref)
    with driver_scope(actor=driver_actor, policy_id=envelope_id):
        try:
            return _drive(task_id, governance_root, result, contract=contract, max_steps=max_steps, max_wait=max_wait,
                          interval=interval, allowed_verbs=allowed_verbs, say=say, derive=derive, execute=execute, watch=watch,
                          connection_json=connection_json, policy=policy, driver_actor=driver_actor, no_launch=no_launch,
                          recorder=recorder, guard=guard, driver_role=driver_role, task_fm=task_fm, now=now, wait_reexec=wait_reexec,
                          wait_mode=wait_mode)
        except FrontmatterReadError as exc:
            # AIPOS-F100 件②: 推导核之外的回读(落账回读 / 结案判据 / 等待实例)遇记录读不出 = 同一硬停 exit 4 点名文件
            stop = frontmatter_unreadable_stop(task_id, exc)
            say(f"lybra loop {task_id}: exit 4 — {exc}")
            result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), str(exc)
            result.missing_records, result.suggested_action = stop["missing_records"], stop["suggested_action"]
            result.reason = "frontmatter_unreadable"
            return result


# AIPOS-F90 件①(缺陷③): 账务步「门侧是否已落」的回读判据——该步对应的门生记录(_read_task_records 唯一读取口)在执行前后是否换了一份。
# verdict 记录挂被审卡(audit_verdicts/<被审卡>), 其余挂目标卡; finalize 不在此表(无回读 = 按门拒处理)。
_LANDED_RECORD = {"claim": "latest_claim", "return": "latest_return", "dispatch": "latest_audit_dispatch",
                  "verdict": "latest_verdict", "close": "latest_closure"}


def _record_card(action_type: str, governance_root: Path, target_card: str) -> str:
    """verdict 记录挂被审卡: 被审卡号 = 审计卡卡面 reviewed_task_id(AIPOS-F112: audit_derivation.audit_card_reviewed_id 唯一口,
    认得复审轮 R2/R3…; 原按号尾去一位, 对 R2 取出 <ID>R)。"""
    if action_type != "verdict":
        return target_card
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.task_loader import find_task_card

    path, _state = find_task_card(governance_root, target_card)
    fm = _read_frontmatter(path) if path else {}
    return audit_card_reviewed_id(target_card, fm) if is_audit_card(target_card, fm) else target_card


def _landed_record(governance_root: Path, action_type: str, target_card: str) -> dict[str, Any] | None:
    key = _LANDED_RECORD.get(action_type)
    if not key:
        return None
    return _read_task_records(governance_root, _record_card(action_type, governance_root, target_card)).get(key)


def _drive(
    task_id: str,
    governance_root: Path,
    result: LoopResult,
    *,
    contract: dict[str, Any],
    max_steps: int,
    max_wait: float,
    interval: float,
    allowed_verbs: set[str],
    say: Callable[[str], None],
    derive: Callable[[str, Path], dict[str, Any]],
    execute: Callable[..., dict[str, Any]],
    watch: Callable[..., int],
    connection_json: str | None,
    policy: dict[str, Any] | None = None,
    driver_actor: str = "",
    no_launch: bool = False,
    recorder: LoopRunRecorder,
    guard: Any = None,
    driver_role: str | None = None,
    task_fm: dict[str, Any] | None = None,
    now: datetime | None = None,
    wait_reexec: "WaitReexec | None" = None,
    wait_mode: str | None = None,
) -> LoopResult:
    steps = result.steps
    launch_decl = launch_declaration(contract)
    local_retries = 0  # AIPOS-F338: audit dispatches redone after their process was stopped at the step time limit
    launched: set[str] = set()  # AIPOS-F95 件③④: 一次 loop 运行对一张卡至多拉起一次
    report_fixes: dict[str, int] = {}  # AIPOS-F180B item 2: report-header fix resumes per audit card in this run
    # AIPOS-F162 件①: 运行证据拒收补做——同一运行内每张审计卡被拒收过的报告指纹(拉起次数上限读声明 runtime_evidence.loop.relaunch_cap)
    evidence_rejected: dict[str, set[str]] = {}
    evidence_loop = _runtime_evidence_loop_declaration()
    from tools.aipos_cli.governance_commit import n6_landing_declaration

    landing_action = str(n6_landing_declaration()["action_type"])  # AIPOS-F94: N6 落账步(声明 transitions nodes.N6.landing)
    from tools.aipos_cli.loop_run_record import card_resources

    try:
        resources = card_resources(task_fm, contract=contract)  # AIPOS-F179 item 2: card.schema resources (single shape check)
    except ValueError as exc:
        msg = f"卡面独占资源声明不合, 拒推进(fail-closed): {exc}"
        say(f"[1] exit {exit_code_for(contract, 'not_derivable')} — {msg}")
        result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
        result.missing_records = [msg]
        return result
    resources_held = False
    from tools.aipos_cli.auto_check import after_merge_line, merged_on_auto_check, spot_check_due
    from tools.aipos_cli.risk_tier import tier_text

    for index in range(1, max_steps + 1):
        recorder.sync_steps(steps)  # AIPOS-F131 件①: 上一轮落定的步立即进运行记录
        # AIPOS-F152 件①: 每步推导前比对部署——本进程跑的快照已不是现部署 = 步间干净停下(不执行下一步), 重跑从断点续做
        change = guard.check() if guard is not None else None
        if change:
            note = ""
            if wait_reexec is not None:
                # AIPOS-F241 件④: 两步之间(本轮推导之前, 无门动词在执行)部署已更新 = 与等待步同一机制换新快照从当前推导点续跑
                # (re-exec 成功不返回); 连续换快照超声明上限 / 新快照不可用 / 余步为 0 / exec 失败 = 照旧 deploy_changed 停下, 原因附结束原文
                note = _step_reexec(index, change, guard, wait_reexec, governance_root=governance_root, task_id=task_id,
                                    contract=contract, recorder=recorder, say=say, actor=driver_actor, args=_reexec_args(
                                        task_id, governance_root, driver_actor=driver_actor,
                                        envelope_id=str((policy or {}).get("policy_id") or ""), remaining=max_steps - index + 1,
                                        max_wait=max_wait, interval=interval, no_launch=no_launch, connection_json=connection_json,
                                        run_id=recorder.run_id))
            return _deploy_changed_end(index, change, result, contract=contract, say=say, recorder=recorder, note=note,
                                       note_label="步间换快照续跑未成(AIPOS-F241)")
        if recorder.stop_request() is not None:  # AIPOS-F231 件②: 停线请求 = 步间停下(存现场 → 清理 → 核无残留释放)
            _stop_requested_end(index, governance_root, result, contract=contract, recorder=recorder, say=say, steps=steps)
            return result
        paused = card_paused_stop(governance_root, task_id)  # AIPOS-F231 件①: 运行中被 Owner 暂停 = 步间停下(不派审计、不请求资源)
        if paused is not None:
            msg = f"本卡已被 Owner 暂停, 步间停下(未执行下一步): {paused['pause']['line']}"
            steps.append(LoopStep(index, "execute", None, paused["current_state"], task_id, ok=False, message=msg))
            say(f"[{index}] exit {exit_code_for(contract, 'not_derivable')} — {msg}")
            result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
            result.missing_records, result.suggested_action = list(paused["missing_records"]), str(paused["suggested_action"])
            result.reason = str(paused["pause"]["end_reason"])
            return result
        # 出口 0: closure 记录存在且治理已落账(AIPOS-F94 件①: 本卡落账范围已提交且已推送); 未落账 → 推导核派生 N6 落账步
        # AIPOS-F162 件②: 已结案卡有在途补充审计 = 未完(推导核派 await_artifact 等补审卡), 结案出口不成立
        # AIPOS-F209: 结案口径唯一判定 task_complexity.closure_state(kind: closure = 门生 closure 记录; conclusion = 顾问复核结案
        # mark-concluded, F207); 原 _has_closure / _closure_kind 私判删除
        closed_kind = closure_state(governance_root, task_id)["kind"]
        if closed_kind and not _supplementary_in_flight(governance_root, task_id) and not spot_check_due(governance_root, task_id):
            landing = _landing(governance_root, task_id)
            if landing is not None and landing.get("landed"):
                how = "closure 记录存在" if closed_kind == "closure" else "顾问复核结案 mark-concluded"
                steps.append(LoopStep(index, "done", "close", "completed", task_id, message=f"{how}, 治理已落账"))
                result.message = (f"{task_id} 已结案({how}), 治理已落账(已提交并推送到 {landing.get('upstream')}), "
                                  f"共 {index} 轮")
                if merged_on_auto_check(governance_root, task_id):  # AIPOS-F336
                    result.message = "; ".join(x for x in (result.message, tier_text("not_audited"),
                                                           after_merge_line(governance_root, task_id)) if x)
                # AIPOS-F187 件③: 结案时 close_task 已清理工作树; 仍保留的(脏 / 承继引用等)报路径与改动计数并进运行记录
                from tools.aipos_cli.worktree_cleanup import residual_line

                residual = residual_line(governance_root, task_id)
                if residual:
                    say(f"[{index}] worktree_cleanup: {residual}")
                    recorder.worktree_cleanup(task_id, residual)
                say(f"[{index}] done: {result.message}")
                return result

        derivation = derive(task_id, governance_root)
        target_card = task_id
        ready_card = task_id  # 就绪谓词重推导的卡(缺省=等待目标; external finalize 时=本卡)
        wait_patterns: list[str] = []
        watch_root = governance_root
        launch_card: str | None = None  # AIPOS-F95: 执行体(N1)/审计体(N3)等待才可拉起; external finalize 等待不拉起
        repo_turn_wait = False  # AIPOS-F135 件①: external 同仓串行等待(就绪 = 本卡不再 await_repo_turn)
        rework_note = ""  # AIPOS-F155 件②: 等返工交回时附在手工等待提示后的返工节要点(推导核 suggested_action)
        evidence_relaunch = False  # AIPOS-F162 件①: 本次等待 = 审计报告缺独立运行证据被拒收, 让审计体补做(可再拉起)
        evidence_report = ""  # 被拒收的那份报告(推导核 action.path), 等待起点指纹的依据
        evidence_detail = ""  # AIPOS-F241 件①: `runtime_evidence: <拒因原文>`(日志 / 运行记录该步 detail / loop status 同文)
        evidence_prompt = ""  # AIPOS-F241 件②: 只补证据指令(新拉起开工稿 / 手工提示附同一条)
        evidence_category = ""

        if not derivation.get("derivable"):
            action = derivation.get("action") or {}
            if action.get("type") == "await_artifact" and action.get("card") and action.get("kind") == "finalize_return":
                # AIPOS-F78B 件②: finalize_mode=external, N4 PASS 后等外部 FINALIZE 卡的 Return(落点读项目声明, 与执行体 Return 同候选);
                # 就绪 = 本卡重推导可推导(派生 artifact ingest 铸 finalization 记录)或硬停(Return 不合规)
                target_card = str(action["card"])
                watch_root, wait_patterns = executor_artifact_watch(governance_root, target_card)
            elif action.get("type") == "await_repo_turn" and action.get("card"):
                # AIPOS-F135 件①: external 同仓合入串行——同 lane 仓先合入卡未落 finalization 记录, 不派本卡 FINALIZE;
                # 等该卡 finalization 记录落盘(不拉起任何 harness), 醒来重推导本卡
                target_card = str(action["card"])
                watch_root, wait_patterns = repo_turn_watch(governance_root, target_card)
                repo_turn_wait = True
            elif action.get("type") == "await_artifact" and action.get("card"):
                # N3: 已派审, 审计体在干活 → 审计卡自身可能已可推导(claim 审计卡 / 提交裁决); 或已硬停(报告不合规/无 claim 记录)
                audit_card = str(action["card"])
                audit_derivation = derive(audit_card, governance_root)
                audit_action = audit_derivation.get("action") or {}
                if (audit_derivation.get("derivable") or audit_action.get("type") in HARD_STOP_ACTIONS
                        or audit_action.get("type") == evidence_loop["declaration_invalid_action"]):
                    # AIPOS-F233 件③: 运行证据声明本身有问题 = 不拉起审计体, 交下方以声明的结束原因结束(advisor_fix)
                    derivation, target_card, action = audit_derivation, audit_card, audit_action
                else:
                    target_card = ready_card = audit_card
                    watch_root, wait_patterns = auditor_artifact_watch(governance_root, audit_card)
                    launch_card = audit_card
                    if audit_action.get("type") == evidence_loop["derivation_action"]:
                        # AIPOS-F162 件①: 报告被运行证据硬门拒收 = 审计产物不合格 → 让审计体补做(拒因附开工/手工提示); 同一运行内
                        # 对同一审计卡因此拉起超过声明上限 = 结束(runtime_evidence_exhausted; AIPOS-F233 件⑤: loop status 档位归第三档 advisor_fix)
                        seen = evidence_rejected.setdefault(audit_card, set())
                        seen.add(_report_fingerprint(audit_action.get("path")))
                        rework_note = str(audit_derivation.get("suggested_action") or "")
                        # AIPOS-F241 件①: 拒因一行原文(推导核 runtime_evidence.line, next 同读)进日志 / 运行记录该步 detail / loop status
                        evidence = audit_derivation.get("runtime_evidence") if isinstance(audit_derivation.get("runtime_evidence"), dict) else {
                            "card": audit_card, "report": str(audit_action.get("path") or ""), "category": audit_action.get("category"),
                            "line": "; ".join(str(r) for r in audit_derivation.get("missing_records") or []), "missing_commands": []}
                        evidence_detail = f"runtime_evidence: {evidence.get('line')}"
                        say(f"[{index}] {evidence_detail}")
                        ev_node, ev_state = audit_derivation.get("current_node"), audit_derivation.get("current_state")
                        if len(seen) > int(evidence_loop["relaunch_cap"]):
                            missing = list(audit_derivation.get("missing_records") or [])
                            msg = (f"审计卡 {audit_card} 报告缺独立运行证据被拒收, 本次运行已让审计体补做 {evidence_loop['relaunch_cap']} 次仍不合格"
                                   f"(声明 relaunch_cap): missing={missing}")
                            steps.append(LoopStep(index, "execute", ev_node, ev_state, audit_card, ok=False, message=msg, detail=evidence_detail))
                            say(f"[{index}] exit 4 — {msg}")
                            result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
                            result.missing_records, result.suggested_action = missing, rework_note
                            result.reason = str(evidence_loop["exhausted_end_reason"])
                            return result
                        # AIPOS-F241 件②: 审计会话可续接 = 同会话只补证据(report_fix.runtime_evidence); 不可续接 = 照原规则新拉起, 开工稿附同一指令
                        fixed = _report_fix(index, task_id, audit_card, governance_root, result, role="auditor", steps=steps,
                                            contract=contract, launch_decl=launch_decl, policy=policy, no_launch=no_launch,
                                            launched=launched, fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval,
                                            say=say, actor=driver_actor, recorder=recorder, node=ev_node, state=ev_state, evidence=evidence)
                        if fixed == "resumed":
                            continue
                        if fixed == "ended":
                            if not steps or steps[-1].index != index:
                                steps.append(LoopStep(index, "execute", ev_node, ev_state, audit_card, ok=False, message=result.message,
                                                      detail=evidence_detail))
                            return result
                        evidence_prompt = runtime_evidence_fix_prompt(contract, evidence)
                        evidence_category = str(evidence.get("category") or audit_action.get("category") or "")
                        evidence_relaunch, evidence_report = True, str(audit_action.get("path") or "")
            node = derivation.get("current_node")
            state = derivation.get("current_state")
            if action.get("type") == _return_rejected_action() and str(action.get("card") or task_id) == task_id:
                # AIPOS-F236 item 2/3: the return was rejected by the artifact entry and nothing changed since (re-running the same
                # return command is bound to be rejected again) = resume the executor session once to fix the artifacts by the
                # rejection (lybra_loop.launch.report_fix.executor.artifact); not resumable / not this kind = end with the legal exits
                fixed = _report_fix(index, task_id, task_id, governance_root, result, role="executor", steps=steps,
                                    contract=contract, launch_decl=launch_decl, policy=policy, no_launch=no_launch,
                                    launched=launched, fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval,
                                    say=say, actor=driver_actor, recorder=recorder, node=node, state=state, artifact_fix=True)
                if fixed == "resumed":
                    continue
                if fixed == "ended":
                    if not steps or steps[-1].index != index:
                        steps.append(LoopStep(index, "execute", node, state, task_id, ok=False, message=result.message))
                    return result
                msg = f"交回入门被拒且拒后报告与产物未变 @ {node}/{state} ({task_id}): {derivation.get('suggested_action', '')}"
                steps.append(LoopStep(index, "execute", node, state, task_id, ok=False, message=msg))
                say(f"[{index}] exit 4 — {msg}")
                result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
                result.missing_records = list(derivation.get("missing_records") or [])
                result.suggested_action = str(derivation.get("suggested_action") or "")
                result.reason = str(artifact_fix_declaration(contract)["end_reason"])
                return result
            if (action.get("type") == "await_rework" and action.get("rejection_id") and str(action.get("card") or task_id) == task_id
                    and isinstance(derivation.get("same_round"), dict)):
                # AIPOS-F238 item 2: the advisor reviewed the rejected return (same round) = resume the executor session with the rejection
                # + the advisor's points (lybra_loop.launch.report_fix.executor.same_round); not resumable = end with the same instruction
                fixed = _report_fix(index, task_id, task_id, governance_root, result, role="executor", steps=steps,
                                    contract=contract, launch_decl=launch_decl, policy=policy, no_launch=no_launch,
                                    launched=launched, fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval,
                                    say=say, actor=driver_actor, recorder=recorder, node=node, state=state,
                                    same_round=derivation["same_round"])
                if fixed == "resumed":
                    continue
                if not steps or steps[-1].index != index:
                    steps.append(LoopStep(index, "execute", node, state, task_id, ok=False, message=result.message))
                return result
            if action.get("type") in HARD_STOP_ACTIONS:
                # AIPOS-F78 件③ / F73E 件①: 产物已落盘但不合规 / 账务记录缺 → 不空等, exit 4 点名缺项(补齐后重跑 loop)
                if action.get("type") == "frontmatter_unreadable":
                    # AIPOS-F232 item 2: the unreadable file is this card's report (YAML error in the report header) = report form
                    # error (routine fix: resume the auditor / executor session once to fix only the header), not investigate;
                    # anything else unreadable (card / record) = hard stop as before (_report_fix returns None)
                    from tools.aipos_cli.audit_derivation import is_audit_card

                    fixed = _report_fix(index, task_id, target_card, governance_root, result,
                                        role="auditor" if is_audit_card(target_card) else "executor", steps=steps,
                                        contract=contract, launch_decl=launch_decl, policy=policy, no_launch=no_launch,
                                        launched=launched, fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval,
                                        say=say, actor=driver_actor, recorder=recorder, node=node, state=state)
                    if fixed == "resumed":
                        continue
                    if fixed == "ended":
                        if not steps or steps[-1].index != index:
                            steps.append(LoopStep(index, "execute", node, state, target_card, ok=False, message=result.message))
                        return result
                if action.get("type") == "artifact_invalid" and target_card == task_id:
                    # AIPOS-F204 item 2: the executor return header is correctably wrong (missing keys / wrong contract) =
                    # resume the recorded executor session once to fix only the header (same mechanism as F180B)
                    fixed = _report_fix(index, task_id, task_id, governance_root, result, role="executor", steps=steps,
                                        contract=contract, launch_decl=launch_decl, policy=policy, no_launch=no_launch,
                                        launched=launched, fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval,
                                        say=say, actor=driver_actor, recorder=recorder, node=node, state=state)
                    if fixed == "resumed":
                        continue
                    if fixed == "ended":
                        if not steps or steps[-1].index != index:  # ended before any resume launch: this round still lands a step
                            steps.append(LoopStep(index, "execute", node, state, target_card, ok=False, message=result.message))
                        return result
                missing = list(derivation.get("missing_records") or [])
                what = {"artifact_invalid": "产物不合规", "frontmatter_unreadable": "frontmatter 读不出"}.get(str(action.get("type")), "记录缺失")
                where = f": {action.get('path')}" if action.get("path") else ""
                msg = f"{what} @ {node}/{state} ({target_card}){where}: missing={missing}; suggested={derivation.get('suggested_action', '')}"
                steps.append(LoopStep(index, "execute", node, state, target_card, ok=False, message=msg))
                say(f"[{index}] exit 4 — {msg}")
                result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
                result.missing_records, result.suggested_action = missing, str(derivation.get("suggested_action") or "")
                result.reason = str(action.get("type"))
                return result
            if derivation.get("derivable") or wait_patterns:
                pass  # 审计卡可推导 → 下方账务步; 已定等待 → 下方 watch
            elif (node == "claim" and state == "claimed") or action.get("type") == "await_rework":
                # N1→N2: 执行体在干活 → 等 Return 落盘(落点读项目声明; 骨架不算, 判据=推导核)
                # AIPOS-F155 件②: N4 非 PASS 裁决已登记返工轮(推导核 await_rework)= 同一执行体等待(等返工修复后的新交回), 不以 not_derivable 结束
                watch_root, wait_patterns = executor_artifact_watch(governance_root, task_id)
                launch_card = task_id
                rework_note = str(derivation.get("suggested_action") or "") if action.get("type") == "await_rework" else ""
            else:
                missing = list(derivation.get("missing_records") or [])
                if action.get("type") == audit_blocked_declaration()["environment_retry"]["wait_action_type"]:
                    # AIPOS-F333: 审计因环境暂时不可用 BLOCK = 等到 retry_at 由推导核重派下一轮(停线请求随时生效, 下一步间收口)
                    line = str(derivation.get("suggested_action") or "")
                    say(f"[{index}] wait: {line}")
                    steps.append(LoopStep(index, "wait", node, state, task_id, message=line))
                    seconds = (datetime.fromisoformat(str(action["retry_at"]).replace("Z", "+00:00")) - utc_now()).total_seconds()
                    _backoff_wait(governance_root, recorder, seconds)
                    continue
                msg = f"不可推导 @ {node}/{state}: missing={missing}; suggested={derivation.get('suggested_action', '')}"
                if action.get("type") == audit_blocked_declaration()["action_type"]:
                    # AIPOS-F179 item 3: audit BLOCK = fix environment then re-audit (advisor_fix, not a consecutive failure);
                    # repeated BLOCK = owner_needed. End reason comes from the derivation (transitions nodes.N4.audit_blocked).
                    msg = f"审计裁决 BLOCK @ {node}/{state}: {derivation.get('suggested_action', '')}"
                    result.reason = str(action.get("end_reason") or "")
                    if result.reason == str(audit_blocked_declaration()["repeated_end_reason"]):
                        # AIPOS-F225 item 2: tier 2 - deploy / validation roots changed since the latest BLOCK = auto re-audit
                        # (record = boundary of the BLOCK count, same F202 path); unchanged = end as before (advisor_fix in loop status)
                        released = _auto_reaudit(index, task_id, governance_root, guard=guard, actor=driver_actor, say=say)
                        if released:
                            continue
                elif action.get("type") == _revoked_end_reason():
                    # AIPOS-F225 item 2: the Owner revoked a tier-2 auto release and has not ruled since = the card stays stopped
                    msg = f"Owner 撤回自动放行, 本卡停住: {derivation.get('suggested_action', '')}"
                    result.reason = str(action.get("end_reason") or "")
                elif action.get("type") == evidence_loop["declaration_invalid_action"]:
                    # AIPOS-F233 item 3: the card's runtime-evidence declaration itself is wrong (unrenderable placeholder / bad shape):
                    # no auditor (re)launch can ever match it = end now as advisor_fix (restricted amend outlet in the suggestion)
                    msg = f"运行证据声明错 @ {node}/{state}({target_card}): {derivation.get('suggested_action', '')}"
                    result.reason = str(action.get("end_reason") or evidence_loop["declaration_invalid_end_reason"])
                elif action.get("type") in candidate_fail_action_types():
                    # AIPOS-F211 item 4 (gap #217): fixed-candidate validation card FAIL = new candidate on a new validation card +
                    # queue supersede this card (advisor_fix, not a consecutive failure, no Owner inbox; transitions nodes.N4.candidate_fail);
                    # AIPOS-F227: audit declared fail_scope=deliverable = same-candidate rework exit (end reason from the derivation)
                    msg = f"固定候选审计 FAIL @ {node}/{state}: {derivation.get('suggested_action', '')}"
                    result.reason = str(action.get("end_reason") or "")
                elif action.get("type") == return_outcome_declaration()["blocked"]["stop_action_type"]:
                    # AIPOS-F252 item 2: the executor's return declared outcome=blocked and the card has been moved to blocked (needs_owner,
                    # Owner inbox) = end with the declared end reason; the message carries the resume command
                    msg = f"交回阻塞 @ {node}/{state}: {'; '.join(missing)}"
                    result.reason = str(action.get("end_reason") or "")
                steps.append(LoopStep(index, "execute", node, state, task_id, ok=False, message=msg))
                say(f"[{index}] exit 4 — {msg}")
                result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
                result.missing_records, result.suggested_action = missing, str(derivation.get("suggested_action") or "")
                return result

        if launch_card is not None:
            # AIPOS-F178 件③: 执行体/审计体等待前核验已认领卡的工作树——缺 = 自动走缺树修复唯一实现(queue repair 同一函数), 记运行记录
            if _claimed_worktree_repair(index, launch_card, governance_root, result, steps=steps, contract=contract,
                                        node=derivation.get("current_node"), state=derivation.get("current_state"),
                                        actor=driver_actor, say=say, recorder=recorder):
                return result
            if resources and not resources_held:
                # AIPOS-F179 item 2: exclusive resources (card.schema resources) are taken before the first executor / auditor
                # wait and held until this run ends; queued behind a live holder (judgement loop_run_record.resource_conflict)
                if _acquire_resources(index, launch_card, governance_root, result, resources=resources, contract=contract,
                                      node=derivation.get("current_node"), state=derivation.get("current_state"), say=say,
                                      recorder=recorder, watch=watch, guard=guard, max_wait=max_wait, interval=interval):
                    return result
                resources_held = True

        if wait_patterns:
            step = LoopStep(index, "wait", derivation.get("current_node"), derivation.get("current_state"), target_card,
                            artifacts=wait_patterns, detail=evidence_detail if evidence_relaunch else "")
            say(f"[{index}] wait: {target_card} 产物 {wait_patterns} (≤{max_wait}s, 经 agent watch)")

            start_report = _report_fingerprint(evidence_report) if evidence_relaunch else ""

            def _ready(_matched: list[str], _card: str = ready_card, _turn: bool = repo_turn_wait, _start: str = start_report) -> bool:
                # 就绪 = 推导核可推导; 或硬停(产物不合规 F78 件③ / 记录缺 F73E 件①)——都该让 loop 醒来判定, 而非空等到超时
                d = derive(_card, governance_root)
                if _turn and (d.get("action") or {}).get("type") != "await_repo_turn":
                    return True  # AIPOS-F135 件①: 同仓轮到本卡(先合入卡 finalization 已落)
                if (d.get("action") or {}).get("type") == evidence_loop["derivation_action"]:
                    # AIPOS-F162 件①: 审计报告(改写后)仍缺独立运行证据 = 醒来重判(补做计数), 未改写不算(防同一份被拒报告空转)
                    return _report_fingerprint((d.get("action") or {}).get("path")) != _start
                # AIPOS-F114: 等待中本轮作废(所审交回过期 / 被下一轮取代)也醒来——重推导被审卡派生重交回, 不空等到超时
                return (bool(d.get("derivable")) or (d.get("action") or {}).get("type") in HARD_STOP_ACTIONS
                        or (d.get("action") or {}).get("type") == evidence_loop["declaration_invalid_action"]  # AIPOS-F233 件③
                        or isinstance(d.get("return_stale"), dict) or isinstance(d.get("superseded_by"), dict))

            plan: LaunchPlan | None = None
            if launch_card is not None:
                plan = plan_launch(governance_root, launch_card, policy=policy, no_launch=no_launch, decl=launch_decl,
                                   already_launched=launched - {launch_card} if evidence_relaunch else launched)
                step.launch = plan.to_dict()
                if plan.refusal and evidence_relaunch and evidence_prompt:
                    # AIPOS-F241 件②: 手工 / 子 agent 审计 = 提示附拒因与只补证据指令(顾问派给审计实例)
                    plan.manual_hint = (f"{plan.manual_hint}。返工: 审计报告被拒收({evidence_category}), "
                                        f"只补证据指令(派给审计实例): {evidence_prompt}")
                elif plan.refusal and rework_note:
                    plan.manual_hint = f"{plan.manual_hint}。返工: {rework_note}"  # AIPOS-F155 件②: 手工提示附返工节要点
                if evidence_relaunch and not plan.refusal and evidence_prompt:
                    # AIPOS-F162 件① / F241 件②: 新拉起的审计体看得到上一轮拒因原文与只补证据指令(不从头重审)
                    plan.append_kickoff_note(str(runtime_evidence_fix_declaration(contract)["fresh_note"]).replace("{prompt}", evidence_prompt))
                if plan.refusal:
                    say(f"[{index}] manual: {plan.manual_hint}(未拉起: {plan.refusal})")
            # AIPOS-F131 件① / F136 件①: 等待步进运行记录(拉起判定之后: 记开工方式, 手工模式附开工提示, 供 loop status 给顾问下一动作)
            launching = plan is not None and not plan.refusal
            recorder.step_started(index, "wait", step.node, step.state, target_card, waiting_for=wait_patterns,
                                  mode="launch" if launching else "manual",
                                  hint=None if launching or plan is None else plan.manual_hint, detail=step.detail or None)
            watch_args = _watch_args(watch_root, wait_patterns, max_wait=max_wait, interval=interval)
            if plan is not None and not plan.refusal:
                launched.add(launch_card)
                return_now = _launched_wait(index, step, plan, governance_root, result, contract=contract, decl=launch_decl,
                                            watch=watch, watch_args=watch_args, ready=_ready, say=say, actor=driver_actor,
                                            envelope_id=str((policy or {}).get("policy_id") or ""), wait_patterns=wait_patterns,
                                            recorder=recorder)
                steps.append(step)
                if return_now:
                    return result
                continue
            watch_out = io.StringIO()
            # AIPOS-F152 件①: 手工等待期每轮比对部署(唯一等待原语的 deploy_guard); 不适用时不传(注入的靶场 watch 签名不变)
            guard_kw = {"deploy_guard": guard} if guard is not None and guard.applicable else {}

            def _ready_or_stop(matched: list[str], _inner: Callable[[list[str]], bool] = _ready) -> bool:
                return recorder.stop_request() is not None or _inner(matched)  # AIPOS-F231 件②: 停线请求也唤醒

            # AIPOS-F348: 先认本卡在跑的接续会话; 有可接续的会话 = 手工等待途中出现新的接续也醒来(没有则不传 stop_when, 注入的靶场 watch 签名不变)
            session_kw = {} if launch_card is None else _new_continuation_wakeup(governance_root, recorder, launch_card, contract)
            attached = "" if not session_kw else _continued_session_wait(
                index, step, launch_card, governance_root, result, contract=contract, decl=launch_decl, watch=watch, watch_args=watch_args,
                ready=_ready, say=say, recorder=recorder, manual=True)
            if not attached:
                with contextlib.redirect_stdout(watch_out):
                    rc = watch(watch_args, expect_ready=_ready_or_stop, **guard_kw, **session_kw)
                if session_kw and rc != declared_exit_code("lybra_agent_watch", "change") and recorder.stop_request() is None \
                        and session_kw["stop_when"]():
                    attached = _continued_session_wait(
                        index, step, launch_card, governance_root, result, contract=contract, decl=launch_decl, watch=watch,
                        watch_args=watch_args, ready=_ready, say=say, recorder=recorder, manual=True) or "ready"
            if attached:
                steps.append(step)
                if attached == "ended":
                    return result
                continue
            step.exit_code, step.output = int(rc), watch_out.getvalue().strip()
            if recorder.stop_request() is not None:
                step.ok, step.message = False, "等待中收到停线请求"
                steps.append(step)
                _stop_requested_end(index, governance_root, result, contract=contract, recorder=recorder, say=say, steps=steps)
                return result
            if guard_kw and rc == declared_exit_code("lybra_agent_watch", "deploy_changed"):
                change = guard.check()
                if change:
                    step.ok, step.message = False, "等待中部署已更新"
                    steps.append(step)
                    note = ""
                    if wait_reexec is not None:
                        # AIPOS-F166 件①: 等待步无副作用 → re-exec 到新快照从同一等待步续等(成功不返回: 本进程已被替换)
                        recorder.sync_steps(steps)
                        note = _wait_reexec(index, change, guard, wait_reexec, recorder=recorder, say=say, args=_reexec_args(
                            task_id, governance_root, driver_actor=driver_actor, envelope_id=str((policy or {}).get("policy_id") or ""),
                            remaining=max_steps - index, max_wait=max_wait, interval=interval, no_launch=no_launch,
                            connection_json=connection_json, run_id=recorder.run_id))
                    return _deploy_changed_end(index, change, result, contract=contract, say=say, recorder=recorder, note=note)
            if rc != declared_exit_code("lybra_agent_watch", "change"):  # AIPOS-F101 件③: 哨兵退出码读声明
                step.ok = False
                step.message = f"等待产物超时/停滞(watch exit {rc}): 等的是 {wait_patterns}"
                from tools.aipos_cli.workspace_config import EXECUTION_MODE_SUBAGENT

                if wait_mode == EXECUTION_MODE_SUBAGENT and target_card == task_id:
                    # AIPOS-F185 件①: 子 agent 执行方式等执行体交回超时 = 人话(执行体可能仍在做, 原命令重跑续等; 文案读声明), 技术细节附后
                    human = str(wait_limits_declaration(contract)["messages"]["timeout_subagent"]).format(card=target_card, max_wait=max_wait)
                    step.message = f"{human}({step.message})"
                steps.append(step)
                say(f"[{index}] exit 3 — {step.message}")
                result.outcome, result.exit_code, result.message = "wait_timeout", exit_code_for(contract, "wait_timeout"), step.message
                result.reason = "wait_timeout"
                return result
            step.message = "产物就绪"
            steps.append(step)
            say(f"[{index}] ready: {step.output}")
            continue

        # 账务步: 信封动词集合 → parser 夹具 → 执行(next --run 同一执行体)
        command = str(derivation.get("command") or "").strip()
        node, state = derivation.get("current_node"), derivation.get("current_state")
        action_type = _action_type_for_command(command) if command and not command.startswith("#") else "manual"
        step = LoopStep(index, "execute", node, state, target_card, action_type=action_type, command=command)
        if action_type == "manual" or action_type == "unknown":
            step.ok, step.message = False, f"需人工介入/无法识别动词: {derivation.get('suggested_action', '')} :: {command}"
            steps.append(step)
            say(f"[{index}] exit 4 — {step.message}")
            result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), step.message
            result.suggested_action = str(derivation.get("suggested_action") or "")
            result.reason = "manual_required"
            return result
        if action_type not in allowed_verbs:
            step.ok, step.message = False, f"信封未授权动词 {action_type}(允许: {sorted(allowed_verbs)})"
            steps.append(step)
            say(f"[{index}] exit 5 — {step.message}")
            result.outcome, result.exit_code, result.message = "no_envelope", exit_code_for(contract, "no_envelope"), step.message
            result.reason = "verb_not_authorized"
            return result
        parses, parse_error = check_command_parses(command)
        if not parses:
            step.ok, step.message = False, f"派生命令解析失败, 禁执行: {parse_error}"
            steps.append(step)
            say(f"[{index}] exit 4 — {step.message}\n  command: {command}")
            result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), step.message
            result.reason = "command_unparseable"
            return result

        if action_type in ("verdict", "return"):  # AIPOS-F335: 报告漏了编号要求 = 先请原会话补一次, 补不成照常往下
            gap = _requirement_gap(governance_root, target_card)
            if gap and _report_fix(index, task_id, target_card, governance_root, result,
                                   role="auditor" if action_type == "verdict" else "executor", steps=steps, contract=contract,
                                   launch_decl=launch_decl, policy=policy, no_launch=no_launch, launched=launched,
                                   fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval, say=say,
                                   actor=driver_actor, recorder=recorder, node=node, state=state, gap=gap) == "resumed":
                continue
        if action_type == "claim" and target_card == task_id:  # AIPOS-F188 件③: 起跑认领前提示同仓车道重叠(只提示不拒)
            _lane_overlap_before_claim(index, task_id, governance_root, task_fm, say=say, recorder=recorder)
        if action_type == "auto_check" and resources and not resources_held:  # AIPOS-F336: the checks may use the card's device or simulator
            if _acquire_resources(index, target_card, governance_root, result, resources=resources, contract=contract, node=node,
                                  state=state, say=say, recorder=recorder, watch=watch, guard=guard, max_wait=max_wait, interval=interval):
                return result
            resources_held = True
        if action_type == "spot_check" and resources_held:  # the card is closed: other cards need not wait for its spot check
            recorder.resource_released()
            resources_held = False
        still = wait_for_running_action(governance_root, (task_id, target_card), say=lambda line: say(f"[{index}] {line}"))  # AIPOS-F338: derived while the gate was still writing = derive again
        if still is not None:
            if not still:
                continue
            steps.append(step)
            result.outcome, result.exit_code, result.reason = "wait_timeout", exit_code_for(contract, "wait_timeout"), "gate_unsettled"
            step.ok, step.message, result.message = False, still, still
            say(f"[{index}] exit {result.exit_code} — {still}")
            return result
        recorder.step_started(index, "execute", node, state, target_card, action=action_type)
        say(f"[{index}] run {action_type} @ {node}/{state} ({target_card}): {command}")
        before = _landed_record(governance_root, action_type, target_card)
        exec_result = execute(derivation, governance_root, connection_json)
        step.ok = bool(exec_result.get("ok"))
        step.exit_code = int(exec_result.get("exit_code") or 0)
        step.output = str(exec_result.get("output") or "")
        step.message = str(exec_result.get("message") or "")
        step.shell_command = str(exec_result.get("shell_command") or derivation.get("shell_command") or "")
        steps.append(step)
        if not step.ok:
            # AIPOS-F90 件①(缺陷③): 执行报失败后先回读该步的门生记录——执行前后换了一份(门侧已落, 如薄壳等门超时的假失败)
            # = 记为已落继续, 绝不重复执行同一步; 未落 = 真门拒, exit 2 透传原文(不重试)
            landed = _landed_record(governance_root, action_type, target_card)
            if landed and landed != before:
                step.ok = True
                step.message = (f"执行端报失败(exit {step.exit_code}), 但回读门生记录已新落 "
                                f"({_LANDED_RECORD[action_type]}: {landed.get('claim_id') or landed.get('return_id') or landed.get('verdict_id') or landed.get('dispatch_id') or landed.get('closure_id') or '新记录'}) = 门侧已落, 不重复执行: {step.message}")
                say(f"[{index}] landed(回读): {step.message}")
                continue
            if gate_unsettled(exec_result):  # AIPOS-F338: no clear answer is not a refusal (no report fix, no relaunch, no rework)
                texts, landing = gate_landing_texts(), gate_landing_declaration()
                words = {"code": landing["unsettled_code"], "action": texts["action"].get(action_type, texts["action"]["other"]), "task_id": target_card,
                         "waited": round(loop_step_timeout_seconds()), "max_retries": landing["max_retries"]}
                stopped = step.exit_code == STEP_TIMEOUT_EXIT
                if stopped and action_type == "dispatch" and local_retries < words["max_retries"]:
                    # the dispatch ran in the stopped process itself, so nothing is still running; it adds only what is missing
                    local_retries += 1
                    step.message = texts["local_retry"].format(retry=local_retries, **words)
                    say(f"[{index}] {step.message}")
                    continue
                if stopped:
                    step.message = texts["local_timeout"].format(**words)
                result.outcome, result.exit_code, result.reason = "wait_timeout", exit_code_for(contract, "wait_timeout"), "gate_unsettled"
                result.message = step.message if stopped else step.output[max(0, step.output.rfind(words["code"])):]
                say(f"[{index}] exit {result.exit_code} — {result.message}")
                return result
            if action_type in ("verdict", "return"):
                # AIPOS-F180B item 2: verdict rejected for a correctable report-header commit_sha = resume the audit session once;
                # AIPOS-F204 item 2: return rejected for a correctable return-header error = resume the executor session once
                fixed = _report_fix(index, task_id, target_card, governance_root, result,
                                    role="auditor" if action_type == "verdict" else "executor", steps=steps, contract=contract,
                                    launch_decl=launch_decl, policy=policy, no_launch=no_launch, launched=launched,
                                    fixes=report_fixes, watch=watch, max_wait=max_wait, interval=interval, say=say,
                                    actor=driver_actor, recorder=recorder, node=node, state=state,
                                    artifact_fix=action_type == "return" and target_card == task_id)
                if fixed == "resumed":
                    continue
                if fixed == "ended":
                    return result
            if target_card == task_id and action_type in routine_relaunch_declaration(contract)["steps"]:
                # AIPOS-F275 item 2: routine gate rejection whose fixer is the executor (verbs.schema routine_rejections codes.<code>.fixer) and the executor is a
                # loop-launchable workstation = relaunch the same workstation with the fix (kickoff + rework points), then retry the return;
                # not applicable (sub-agent / manual / refused / streak exhausted) = end as before (gate_rejected)
                # AIPOS-F278: the same at the finalize step (launch.routine_relaunch.steps); once ready the loop re-derives instead of retrying
                # finalize (the verdict's tip changed = the existing verdict_stale re-return -> next audit round, never bypassing re-audit)
                relaunched = _routine_relaunch(index, task_id, governance_root, result, gate_text=f"{step.message}\n{step.output}".rstrip(),
                                               step_action=action_type,
                                               node=node, state=state, steps=steps, contract=contract, launch_decl=launch_decl,
                                               policy=policy, no_launch=no_launch, launched=launched, watch=watch, max_wait=max_wait,
                                               interval=interval, say=say, actor=driver_actor, recorder=recorder)
                if relaunched == "relaunched":
                    continue
                if relaunched == "ended":
                    return result
            what = "落账拒" if action_type == landing_action else "门拒"
            msg = f"{what} @ {action_type} ({target_card}) exit {step.exit_code}: {step.message}\n{step.output}".rstrip()
            if _is_envelope_rejection(step, contract):
                # AIPOS-F166 件②(gap #152): 拒因属信封且门侧用量真相 = 用尽 / 过期 → 专门出口(不再泛化 gate_rejected)
                ending = _envelope_ending(governance_root, str((policy or {}).get("policy_id") or ""), task_id=task_id,
                                          task_fm=task_fm or {}, driver_actor=driver_actor, driver_role=driver_role,
                                          what=f"{action_type} 步({target_card})被拒, 未执行", now=now)
                if ending is not None:
                    recorder.set_envelope_state(ending["state"])
                    say(f"[{index}] exit {exit_code_for(contract, 'no_envelope')} — {ending['message']}")
                    result.outcome, result.exit_code = "no_envelope", exit_code_for(contract, "no_envelope")
                    result.message = f"{ending['message']}\n  门拒原文: {msg}"
                    result.suggested_action, result.reason = ending["suggested_action"], ending["reason"]
                    return result
            say(f"[{index}] exit 2 — {msg}")
            result.outcome, result.exit_code, result.message = "gate_rejected", exit_code_for(contract, "gate_rejected"), msg
            result.reason = "landing_rejected" if action_type == landing_action else "gate_rejected"
            return result
        say(f"[{index}] ok: {step.message}")
        if action_type == "finalize":
            # AIPOS-F118 件②: finalize 步输出合并后回归检查结果一行(行首/取行唯一出处 post_merge_regression)
            from tools.aipos_cli.post_merge_regression import result_line

            regression_line = result_line(step.output)
            if regression_line:
                say(f"[{index}] {regression_line}")
            if guard is not None:  # AIPOS-F155 件③: 本 loop 自身 finalize 的部署不算外部更新(并入 F152 DeployGuard)
                _adopt_own_deploy(index, guard, governance_root, target_card, say=say, recorder=recorder)
        if action_type == landing_action:
            # AIPOS-F94 件①: 落账步报成功后以判据复核(已提交且已推送); 仍未落账 = 不重试, exit 4 点名缺什么
            landing = _landing(governance_root, target_card)
            if landing is None or not landing.get("landed"):
                reason = (landing or {}).get("reason") or "落账判据读取失败"
                msg = f"落账步报成功但判据仍未落账 ({target_card}): {reason}"
                say(f"[{index}] exit 4 — {msg}")
                result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
                result.missing_records = [reason]
                result.reason = "landing_unverified"
                return result

    msg = f"--max-steps {max_steps} 用尽, 未走到 completed"
    say(f"exit 3 — {msg}")
    result.outcome, result.exit_code, result.message = "wait_timeout", exit_code_for(contract, "wait_timeout"), msg
    result.reason = "max_steps_exhausted"
    return result


def _lane_overlap_before_claim(index: int, card: str, governance_root: Path, task_fm: dict[str, Any] | None, *,
                               say: Callable[[str], None], recorder: LoopRunRecorder) -> None:
    """AIPOS-F188 件③: loop 起跑(本卡认领步执行前)的同仓车道重叠提示——判定唯一实现 lane_overlap.lane_overlaps(发卡同读),
    每条一行 `[轮] lane_overlap: …`(即日志), 有重叠写运行记录 lane_overlaps(loop status 显示)。只提示不拒, 不改推进。"""
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.lane_overlap import lane_overlaps, render_lines
    from tools.aipos_cli.task_loader import find_task_card

    fm = dict(task_fm or {})
    if not fm:
        path, _state = find_task_card(governance_root, card)
        fm = dict(require_frontmatter(path)[0]) if path is not None else {}
    result = lane_overlaps(governance_root, card, fm)
    for line in render_lines(result):
        say(f"[{index}] lane_overlap: {line}")
    if result["overlaps"]:
        recorder.record_lane_overlaps(card, result["overlaps"])


_ROUTINE_RELAUNCH_KEYS = ("steps", "step_texts", "kickoff_release", "fixer", "gate_text_max_chars", "not_ready_categories", "kickoff_note",
                          "return_fields_none", "say", "launched_say", "not_applicable_say", "exhausted_why", "status_line")
_ROUTINE_RELAUNCH_STEP_KEYS = ("rejected", "after", "say", "where", "then")  # AIPOS-F278: step_texts.<步> 各键


def routine_relaunch_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F275: verbs.schema lybra_loop.launch.routine_relaunch(唯一读取口; loop 与 loop status 同读)。缺 / 形不合 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError

    decl = (contract.get("launch") or {}).get("routine_relaunch") if isinstance(contract.get("launch"), dict) else None
    where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.routine_relaunch"
    if not isinstance(decl, dict) or any(k not in decl for k in _ROUTINE_RELAUNCH_KEYS):
        raise SchemaLoadError(f"{where} 未声明齐 {list(_ROUTINE_RELAUNCH_KEYS)}")
    if not isinstance(decl["steps"], list) or not decl["steps"] or any(not isinstance(s, str) or not s for s in decl["steps"]):
        raise SchemaLoadError(f"{where}.steps 须为非空字符串列表(账务动作名)")
    cap = decl["gate_text_max_chars"]
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise SchemaLoadError(f"{where}.gate_text_max_chars 须为 ≥1 整数")
    if not isinstance(decl["not_ready_categories"], list):
        raise SchemaLoadError(f"{where}.not_ready_categories 须为列表")
    needed = ("{attempt}", "{limit}", "{codes}", "{gate_text}", "{steps}", "{return_fields}", "{artifact}", "{step_rejected}", "{step_after}")
    if not isinstance(decl["kickoff_note"], str) or any(n not in decl["kickoff_note"] for n in needed):
        raise SchemaLoadError(f"{where}.kickoff_note 须含 {' '.join(needed)}")
    texts = decl["step_texts"]  # AIPOS-F278: 每个适用步各有一套措辞(键齐、值为字符串; then 可为空串)
    for name in decl["steps"]:
        entry = texts.get(name) if isinstance(texts, dict) else None
        if not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) for k in _ROUTINE_RELAUNCH_STEP_KEYS) \
                or any(not entry[k].strip() for k in _ROUTINE_RELAUNCH_STEP_KEYS if k != "then"):
            raise SchemaLoadError(f"{where}.step_texts.{name} 须含 {list(_ROUTINE_RELAUNCH_STEP_KEYS)}(字符串; 除 then 外非空)")
    from tools.aipos_cli.next_resolver import KICKOFF_REFUSAL_CODES

    release = decl["kickoff_release"]  # AIPOS-F278: 每个适用步一项开工核验放行(推导核动词 + 只放行的那一项拒因)
    for name in decl["steps"]:
        entry = release.get(name) if isinstance(release, dict) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("verb"), str) or not entry["verb"].strip() \
                or entry.get("refusal") not in KICKOFF_REFUSAL_CODES:
            raise SchemaLoadError(f"{where}.kickoff_release.{name} 须含 verb(推导核动词)与 refusal(∈ {sorted(KICKOFF_REFUSAL_CODES)})")
    return decl


def routine_relaunch_step_texts(decl: dict[str, Any], step: str) -> dict[str, str]:
    """AIPOS-F278: 例行拒自动重拉按被拒账务步的措辞(launch.routine_relaunch.step_texts.<步>; loop 与 loop status 同读)。
    step 不在 steps = SchemaLoadError(调用方只对 steps 所列步调用)。"""
    from tools.schema_loader import SchemaLoadError

    if step not in [str(s) for s in decl["steps"]]:
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.routine_relaunch.steps 不含 {step!r}")
    return {k: str(decl["step_texts"][step][k]) for k in _ROUTINE_RELAUNCH_STEP_KEYS}


def _routine_relaunch(index: int, task_id: str, governance_root: Path, result: LoopResult, *, gate_text: str, step_action: str, node: Any,
                      state: Any, steps: list[LoopStep], contract: dict[str, Any], launch_decl: dict[str, Any], policy: dict[str, Any] | None,
                      no_launch: bool, launched: set[str], watch: Callable[..., int], max_wait: float, interval: float,
                      say: Callable[[str], None], actor: str, recorder: LoopRunRecorder) -> str | None:
    """AIPOS-F275 件②(verbs.schema lybra_loop.launch.routine_relaunch): 本卡交回步被门拒, 拒因码(extract_end_codes 同一抽取)全属例行清单且
    修法执行方 = 执行体、本卡执行者是 loop 可拉起的工位(唯一拉起判定 plan_launch)、连败未达上限(routine_streaks 同一实现, AIPOS-F288 按同族计)= 经唯一拉起口
    _launched_wait 重拉同一工位, 开工稿 = 既有开工稿 + 返工要点(各码 executor_fix 经 _routine_fill 同一渲染); 等交回报告按须更新字段改写且
    产物入口同一校验不再判 tip 不符。返回 None = 不适用(调用方照旧以门拒结束), "relaunched" = 已改写(调用方重推导重试交回),
    "ended" = 拉起出口已填 result(早退 / 超时 / 拉起失败 / 章程 / 开局体积)。
    AIPOS-F278: step_action = 被拒账务步(∈ routine_relaunch.steps: return / finalize; 措辞读 step_texts.<步>, 判定与等待判据两步同一实现);
    finalize 步就绪后调用方同样重推导——裁决覆盖的 tip 已变 = 既有 verdict_stale 重交回 → 下一轮审计, 不直接重试 finalize。"""
    from tools.aipos_cli.artifact_ingest import validate_task_artifact
    from tools.aipos_cli.loop_run_record import (_RoutineFixUnrenderable, _routine_fill, card_runs, extract_end_codes,
                                                 relaunch_code_history, routine_executor_fix, routine_family_note, routine_fixer,
                                                 routine_streaks, run_code_history, run_record_declaration, status_contract)
    from tools.aipos_cli.next_resolver import _return_artifact_path, routine_relaunch_kickoff

    decl = routine_relaunch_declaration(contract)
    wording = routine_relaunch_step_texts(decl, step_action)
    routine = status_contract()["next_action"]["routine_rejections"]
    rr_decl = run_record_declaration(contract)
    codes = extract_end_codes(gate_text, rr_decl)
    if not codes or any(c not in routine["codes"] or routine_fixer(routine, c) != str(decl["fixer"]) for c in codes):
        return None  # 非例行 / 修法执行方不是执行体(未入例行清单的门拒码 / fixer 非 executor 的例行码)= 照原规则结束, 不重拉

    def not_applicable(why: str) -> None:
        say(f"[{index}] routine_relaunch: " + str(decl["not_applicable_say"]).format(why=why))
        return None

    limit = int(routine["repeat_owner_needed"])
    try:
        prior = [c for m in card_runs(governance_root, task_id, rr_decl, contract) if m.get("run_id") != recorder.run_id
                 for c in run_code_history(m)]
    except LoopRunRecordError as exc:
        return not_applicable(f"本卡运行记录读不出, 连败计数不可得(fail-closed): {exc}")
    details = routine_streaks(codes, prior + relaunch_code_history(recorder.meta), routine)  # AIPOS-F288 件①: 同族码合并计数
    streaks = {c: d["streak"] for c, d in details.items()}
    worst = max(codes, key=lambda c: streaks[c])
    attempt = streaks[worst]
    if attempt >= limit:
        return not_applicable(str(decl["exhausted_why"]).format(code=worst, streak=attempt, limit=limit,
                                                                family=routine_family_note(routine, details[worst])))
    view = {"task_id": task_id, "driver": actor, "envelope": str((policy or {}).get("policy_id") or "")}
    try:
        values = _routine_fill(view, routine, governance_root)
    except _RoutineFixUnrenderable as exc:
        return not_applicable(f"修法渲染所需事实取不到: {exc}")
    with routine_relaunch_kickoff(task_id):  # 开工核验对本卡放行「交回已落盘」一项(门已例行拒), 其余照旧
        plan = plan_launch(governance_root, task_id, policy=policy, no_launch=no_launch, decl=launch_decl,
                           already_launched=launched - {task_id})
    if plan.refusal:
        return not_applicable(f"本卡执行者不由 loop 拉起: {plan.refusal}")
    report = str(_return_artifact_path(governance_root, task_id))
    fields: list[str] = []
    for code in codes:
        fields += [str(f) for f in routine["codes"][code].get("return_fields") or [] if str(f) not in fields]
    fix_steps = routine_executor_fix(routine, codes, values)
    cap = int(decl["gate_text_max_chars"])
    gate = gate_text if len(gate_text) <= cap else gate_text[:cap] + "…(已截断)"
    plan.append_kickoff_note(str(decl["kickoff_note"]).format(
        attempt=attempt, limit=limit, codes=", ".join(codes), gate_text=gate,
        steps="\n".join(f"{i}) {s}" for i, s in enumerate(fix_steps, 1)),
        return_fields=", ".join(fields) or str(decl["return_fields_none"]), artifact=report, step_rejected=wording["rejected"],
        step_after=wording["after"]))
    first = next((ln.strip() for ln in gate.splitlines() if ln.strip()), "")
    say(f"[{index}] routine_relaunch: 门拒原文 {first}")
    say(f"[{index}] routine_relaunch: " + str(decl["say"]).format(attempt=attempt, limit=limit, codes=", ".join(codes),
                                                                  harness=plan.harness, instance=plan.instance, step_say=wording["say"]))
    position = recorder.routine_relaunch({"attempt": attempt, "limit": limit, "codes": codes, "card": task_id, "step": step_action,
                                          "families": {c: d["family"] for c, d in details.items() if d["family"]},
                                          "harness": plan.harness,
                                          "instance": plan.instance, "pid": None, "outcome": "launching", "gate": first,
                                          "fix": fix_steps, "return_fields": fields})
    start = _report_fingerprint(report)

    def _commit_sha() -> str | None:
        try:
            return str(_read_frontmatter(Path(report)).get("commit_sha") or "").strip()
        except (FrontmatterReadError, OSError):
            return None

    start_sha = _commit_sha()
    not_ready = {str(c) for c in decl["not_ready_categories"]}

    def _ready(_matched: list[str]) -> bool:
        # 交回报告已改写, 且须更新 commit_sha 时已改为与拒前不同的值, 且产物入口同一校验(既有 tip 核对)不再判 tip 不符 / 分支缺 / 读不出
        if _report_fingerprint(report) == start:
            return False
        if "commit_sha" in fields:
            sha = _commit_sha()
            if not sha or sha == start_sha:
                return False
        return str(validate_task_artifact(task_id, governance_root).get("category") or "") not in not_ready

    root, patterns = executor_artifact_watch(governance_root, task_id)
    wait_step = LoopStep(index, "wait", node, state, task_id, artifacts=patterns)
    wait_step.launch = {**plan.to_dict(), "routine_relaunch": attempt}
    recorder.step_started(index, "wait", node, state, task_id, waiting_for=patterns, mode="launch")
    launched.add(task_id)
    return_now = _launched_wait(index, wait_step, plan, governance_root, result, contract=contract, decl=launch_decl, watch=watch,
                                watch_args=_watch_args(root, patterns, max_wait=max_wait, interval=interval), ready=_ready, say=say,
                                actor=actor, envelope_id=str((policy or {}).get("policy_id") or ""), wait_patterns=patterns,
                                recorder=recorder)
    steps.append(wait_step)
    launch = wait_step.launch or {}
    outcome = str(launch.get("outcome") or (result.reason if return_now else "artifact_ready"))
    recorder.routine_relaunch_update(position, pid=launch.get("pid"), outcome=outcome)
    say(f"[{index}] routine_relaunch: " + str(decl["launched_say"]).format(attempt=attempt, limit=limit, pid=launch.get("pid"),
                                                                           outcome=outcome))
    return "ended" if return_now else "relaunched"


def report_fix_declaration(contract: dict[str, Any], role: str = "auditor") -> dict[str, Any]:
    """AIPOS-F180B item 2: verbs.schema lybra_loop.launch.report_fix (single reader). Missing / malformed = SchemaLoadError.
    AIPOS-F204 item 2: role="executor" = the executor return-header sub-declaration report_fix.executor (placeholders
    {artifact} {problem} {fix}); same cap / end_reason checks."""
    from tools.schema_loader import SchemaLoadError

    decl = (contract.get("launch") or {}).get("report_fix") if isinstance(contract.get("launch"), dict) else None
    where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.report_fix"
    if role == "executor":
        decl = decl.get("executor") if isinstance(decl, dict) else None
        where += ".executor"
    elif role != "auditor":
        raise ValueError(f"report_fix_declaration: role={role!r} not in (auditor, executor)")
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{where} not declared")
    cap = decl.get("max_per_run")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        raise SchemaLoadError(f"{where}.max_per_run must be an integer >= 0")
    prompt = decl.get("prompt")
    needed = ("{artifact}", "{problem}", "{fix}") if role == "executor" else ("{artifact}", "{branch}", "{tip}", "{commit_sha}", "{diagnosis}")
    if not isinstance(prompt, str) or any(p not in prompt for p in needed):
        raise SchemaLoadError(f"{where}.prompt must contain {' '.join(needed)}")
    if str(decl.get("end_reason") or "") not in ((contract.get("run_record") or {}).get("end_reasons") or {}):
        raise SchemaLoadError(f"{where}.end_reason must be a declared run_record.end_reasons key")
    return decl


def report_unreadable_fix_prompt(contract: dict[str, Any], artifact: str, problem: dict[str, Any], role: str) -> str:
    """AIPOS-F232 item 2: the report-header-unreadable fix instruction (single rendering: loop resume, loop end message and loop status
    routine hint {header_fix_prompt}); declared verbs.schema lybra_loop.launch.report_fix.unreadable; problem = header_problem from
    artifact_ingest.report_unreadable_problem (line / line text / parse error)."""
    from tools.schema_loader import SchemaLoadError

    decl = ((contract.get("launch") or {}).get("report_fix") or {}).get("unreadable")
    prompt = decl.get("prompt") if isinstance(decl, dict) else None
    who = (decl.get("who") or {}).get(role) if isinstance(decl, dict) and isinstance(decl.get("who"), dict) else None
    if not isinstance(prompt, str) or any(p not in prompt for p in ("{who}", "{artifact}", "{problem}", "{fix}")) or not who:
        raise SchemaLoadError(f"verbs.schema.json verbs.{LOOP_VERB}.launch.report_fix.unreadable(prompt 含 {{who}} {{artifact}} {{problem}} {{fix}}, "
                              f"who.{role})未声明齐(AIPOS-F232)")
    for key, value in (("who", who), ("artifact", artifact), ("problem", problem.get("problem") or ""), ("fix", problem.get("fix") or "")):
        prompt = prompt.replace("{" + key + "}", str(value))
    return prompt


def _return_rejected_action() -> str:
    """AIPOS-F236: 推导核「交回入门被拒且拒后未变」的 action.type(唯一声明 transitions artifact_ingest.return.rejection_record.action_type)。"""
    from tools.aipos_cli.artifact_ingest import return_rejected_declaration

    return str(return_rejected_declaration()["action_type"])


def artifact_fix_declaration(contract: dict[str, Any], role: str = "executor") -> dict[str, Any]:
    """AIPOS-F236 item 3: verbs.schema lybra_loop.launch.report_fix.executor.artifact (single reader). Missing / malformed = SchemaLoadError.
    AIPOS-F239 item 2: role="auditor" = report_fix.artifact (the audit report rejected by the verdict entry for its content); optional
    category_notes {category: extra instruction} must be a mapping of non-empty strings."""
    from tools.schema_loader import SchemaLoadError

    fix = ((contract.get("launch") or {}).get("report_fix") or {})
    if role == "executor":
        decl = (fix.get("executor") or {}).get("artifact") if isinstance(fix.get("executor"), dict) else None
        where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.report_fix.executor.artifact"
    elif role == "auditor":
        decl = fix.get("artifact")
        where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.report_fix.artifact"
    else:
        raise ValueError(f"artifact_fix_declaration: role={role!r} not in (auditor, executor)")
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{where} not declared (AIPOS-F236 / AIPOS-F239)")
    cap = decl.get("max_per_run")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        raise SchemaLoadError(f"{where}.max_per_run must be an integer >= 0")
    prompt = decl.get("prompt")
    if not isinstance(prompt, str) or any(p not in prompt for p in ("{artifact}", "{category}", "{reasons}")):
        raise SchemaLoadError(f"{where}.prompt must contain {{artifact}} {{category}} {{reasons}}")
    if not isinstance(decl.get("categories"), list) or not decl["categories"]:
        raise SchemaLoadError(f"{where}.categories must be a non-empty list")
    notes = decl.get("category_notes", {})
    if not isinstance(notes, dict) or not all(isinstance(v, str) and v.strip() for v in notes.values()):
        raise SchemaLoadError(f"{where}.category_notes must map categories to non-empty strings (AIPOS-F239)")
    if str(decl.get("end_reason") or "") not in ((contract.get("run_record") or {}).get("end_reasons") or {}):
        raise SchemaLoadError(f"{where}.end_reason must be a declared run_record.end_reasons key")
    return decl


def _artifact_fix_prompt(contract: dict[str, Any], artifact: str, check: dict[str, Any], role: str) -> str:
    decl = artifact_fix_declaration(contract, role)
    prompt = str(decl["prompt"])
    reasons = " ".join(str(r) for r in check.get("reasons") or [])
    category = str(check.get("category") or "")
    for key, value in (("artifact", artifact), ("category", category), ("reasons", reasons)):
        prompt = prompt.replace("{" + key + "}", str(value))
    note = (decl.get("category_notes") or {}).get(category)
    return f"{prompt} {note}" if note else prompt


def executor_artifact_fix_prompt(contract: dict[str, Any], artifact: str, check: dict[str, Any]) -> str:
    """AIPOS-F236 item 3: the fix-the-artifacts instruction (single rendering: loop resume and the end message); check = the artifact-entry
    result (validate_task_artifact: category + reasons with the files and the legal-exit commands). AIPOS-F239: + category_notes.<category>."""
    return _artifact_fix_prompt(contract, artifact, check, "executor")


def auditor_artifact_fix_prompt(contract: dict[str, Any], artifact: str, check: dict[str, Any]) -> str:
    """AIPOS-F239 item 2: the fix-the-audit-report instruction (report_fix.artifact; single rendering: loop resume and the end message)."""
    return _artifact_fix_prompt(contract, artifact, check, "auditor")


def same_round_fix_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F238 item 2: verbs.schema lybra_loop.launch.report_fix.executor.same_round (single reader). Missing / malformed = SchemaLoadError."""
    from tools.schema_loader import SchemaLoadError

    decl = (((contract.get("launch") or {}).get("report_fix") or {}).get("executor") or {}).get("same_round")
    where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.report_fix.executor.same_round"
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{where} not declared (AIPOS-F238)")
    cap = decl.get("max_per_run")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        raise SchemaLoadError(f"{where}.max_per_run must be an integer >= 0")
    prompt = decl.get("prompt")
    if not isinstance(prompt, str) or any(p not in prompt for p in ("{artifact_fix}", "{review_id}", "{points}", "{criteria}")):
        raise SchemaLoadError(f"{where}.prompt must contain {{artifact_fix}} {{review_id}} {{points}} {{criteria}}")
    if (not isinstance(decl.get("point_line"), str) or "{item}" not in decl["point_line"]
            or not isinstance(decl.get("no_criteria"), str) or not decl["no_criteria"].strip()):
        raise SchemaLoadError(f"{where}.point_line (with {{item}}) / no_criteria must be declared")
    if str(decl.get("end_reason") or "") not in ((contract.get("run_record") or {}).get("end_reasons") or {}):
        raise SchemaLoadError(f"{where}.end_reason must be a declared run_record.end_reasons key")
    return decl


def executor_same_round_fix_prompt(contract: dict[str, Any], artifact: str, state: dict[str, Any]) -> str:
    """AIPOS-F238 item 2: the same-round fix instruction after a rejected return (single rendering: loop resume and the end message for the
    advisor to dispatch) = the fix-the-artifacts instruction (report_fix.executor.artifact.prompt, rejection = the reviewed rejection record's
    category / reasons) + the advisor's points one per line + the acceptance criteria; state = next_resolver.same_round_state (subject rejection)."""
    decl = same_round_fix_declaration(contract)
    rec = state.get("rejection") or {}
    review = state.get("review") or {}
    artifact_fix = executor_artifact_fix_prompt(contract, artifact, {"category": rec.get("category") or "", "reasons": rec.get("reasons") or []})
    line = str(decl["point_line"])
    points = "".join(line.replace("{item}", str(x)) for x in review.get("focus_items") or [])
    criteria = "".join(line.replace("{item}", str(x)) for x in review.get("acceptance_criteria") or []) or str(decl["no_criteria"])
    prompt = str(decl["prompt"])
    for key, value in (("artifact_fix", artifact_fix), ("review_id", review.get("verdict_id") or review.get("review_id") or ""),
                       ("points", points), ("criteria", criteria)):
        prompt = prompt.replace("{" + key + "}", str(value))
    return prompt


def runtime_evidence_fix_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F241 item 2: verbs.schema lybra_loop.launch.report_fix.runtime_evidence (single reader). Missing / malformed = SchemaLoadError."""
    from tools.schema_loader import SchemaLoadError

    decl = ((contract.get("launch") or {}).get("report_fix") or {}).get("runtime_evidence")
    where = f"verbs.schema.json verbs.{LOOP_VERB}.launch.report_fix.runtime_evidence"
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{where} not declared (AIPOS-F241)")
    cap = decl.get("max_per_run")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        raise SchemaLoadError(f"{where}.max_per_run must be an integer >= 0")
    prompt = decl.get("prompt")
    if not isinstance(prompt, str) or any(p not in prompt for p in ("{artifact}", "{heading}", "{category}", "{problems}", "{commands}")):
        raise SchemaLoadError(f"{where}.prompt must contain {{artifact}} {{heading}} {{category}} {{problems}} {{commands}}")
    if not isinstance(decl.get("command_line"), str) or "{command}" not in decl["command_line"]:
        raise SchemaLoadError(f"{where}.command_line must contain {{command}}")
    if not isinstance(decl.get("fresh_note"), str) or "{prompt}" not in decl["fresh_note"]:
        raise SchemaLoadError(f"{where}.fresh_note must contain {{prompt}}")
    if str(decl.get("end_reason") or "") not in ((contract.get("run_record") or {}).get("end_reasons") or {}):
        raise SchemaLoadError(f"{where}.end_reason must be a declared run_record.end_reasons key")
    return decl


def runtime_evidence_fix_prompt(contract: dict[str, Any], evidence: dict[str, Any]) -> str:
    """AIPOS-F241 item 2: the supplement-the-runtime-evidence-only instruction (single rendering: same-session resume, the fresh launch's
    kickoff note, the manual / sub-agent hint and the end message); evidence = the derivation's runtime_evidence (next_resolver: report /
    category / line / missing_commands)."""
    from tools.aipos_cli.artifact_ingest import runtime_evidence_declaration

    decl = runtime_evidence_fix_declaration(contract)
    line = str(decl["command_line"])
    commands = "".join(line.replace("{command}", str(c)) for c in evidence.get("missing_commands") or [])
    problems = str(evidence.get("line") or "")
    category = str(evidence.get("category") or "")
    if category and problems.startswith(f"{category}: "):
        problems = problems[len(category) + 2:]
    problems = problems.rstrip("。")  # 模板自带句号
    prompt = str(decl["prompt"])
    for key, value in (("artifact", evidence.get("report") or ""), ("heading", runtime_evidence_declaration()["section_heading"]),
                       ("category", category), ("problems", problems), ("commands", commands)):
        prompt = prompt.replace("{" + key + "}", str(value))
    return prompt


def executor_report_fix_prompt(contract: dict[str, Any], artifact: str, problem: dict[str, Any]) -> str:
    """AIPOS-F204 item 2: the executor return-header fix instruction (single rendering: loop resume and loop status
    routine hint {header_fix_prompt}); problem = artifact_ingest.return_header_problem."""
    prompt = str(report_fix_declaration(contract, "executor")["prompt"])
    for key, value in (("artifact", artifact), ("problem", problem.get("problem") or ""), ("fix", problem.get("fix") or "")):
        prompt = prompt.replace("{" + key + "}", str(value))
    return prompt


def _requirement_gap(governance_root: Path, card: str) -> dict[str, Any] | None:
    """AIPOS-F335: 入门校验已通过、但漏说明编号要求的报告 = {report, ids}; 其余(没有编号要求 / 没有缺漏 / 报告本身会被拒)= None。"""
    from tools.aipos_cli.artifact_ingest import validate_task_artifact
    from tools.aipos_cli.card_requirements import report_gap, reviewed_requirement_ids
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.task_loader import find_task_card

    path, _state = find_task_card(governance_root, card)
    fm = require_frontmatter(path)[0] if path is not None else {}
    if not reviewed_requirement_ids(governance_root, fm, task_id=card):
        return None
    check = validate_task_artifact(card, governance_root)
    ids = report_gap(governance_root, card, fm, Path(str(check["path"]))) if check.get("ok") else []
    return {"report": check["path"], "ids": ids} if ids else None


def _report_fix(index: int, task_id: str, card: str, governance_root: Path, result: LoopResult, *, role: str, steps: list[LoopStep],
                contract: dict[str, Any], launch_decl: dict[str, Any], policy: dict[str, Any] | None, no_launch: bool,
                launched: set[str], fixes: dict[str, int], watch: Callable[..., int], max_wait: float, interval: float,
                say: Callable[[str], None], actor: str, recorder: LoopRunRecorder, node: Any, state: Any,
                artifact_fix: bool = False, same_round: dict[str, Any] | None = None,
                evidence: dict[str, Any] | None = None, gap: dict[str, Any] | None = None) -> str | None:
    """AIPOS-F180B item 2 / AIPOS-F204 item 2 (verbs.schema lybra_loop.launch.report_fix[.executor]): the report of `card` was
    rejected for a header error. Diagnosis comes from the same artifact-ingest check (validate_task_artifact: auditor =
    tip_diagnosis of INGEST_TIP_MISMATCH; executor = header_problem), never judged here. Returns None = not this case / not
    correctable (caller keeps the original outcome), "resumed" = the recorded session rewrote the report (caller re-derives),
    "ended" = result filled (the declared end_reason, or the launch exits already set by _launch_once).
    AIPOS-F238 item 2: same_round = next_resolver.same_round_state of a reviewed rejected return (derivation await_rework with rejection_id)
    = resume the executor once per review with the same-round instruction (report_fix.executor.same_round; separate counter from the
    report-header and artifact fixes); never returns None in that mode.
    AIPOS-F241 item 2: evidence = the audit card derivation's runtime_evidence (evidence_rework, judged by runtime_evidence_check) = resume
    the audit session once per run to supplement only the runtime evidence (report_fix.runtime_evidence; separate counter); not resumable =
    returns None after recording not_resumable (caller relaunches by the original rule with the same instruction in the kickoff).
    AIPOS-F335: gap = _requirement_gap (numbered requirements the report does not cover) = ask the same session to add them; anything but
    "resumed" returns None with result untouched (the caller goes on, the ingest records the notice)."""
    from tools.aipos_cli.artifact_ingest import validate_task_artifact
    from tools.aipos_cli.loop_run_record import latest_launch_session

    if gap is not None:
        check: dict[str, Any] = {}
        report, unreadable = str(gap["report"]), False
    elif evidence is not None:
        check: dict[str, Any] = {}
        report = str(evidence.get("report") or "")
        unreadable = False
    elif same_round is not None:
        from tools.aipos_cli.next_resolver import _return_artifact_path

        check: dict[str, Any] = {}
        report = str(_return_artifact_path(governance_root, card))
        unreadable = False
    else:
        check = validate_task_artifact(card, governance_root)
        report = str(check.get("path") or "")
        unreadable = check.get("category") == "INGEST_FRONTMATTER_UNREADABLE"
    fix_key, instruction, fix_label = card, "修头指令", "修报告头"
    exits_text = ""
    extra: dict[str, Any] = {}
    step_detail = ""
    if gap is not None:
        from tools.aipos_cli.card_requirements import coverage_declaration, text

        coverage = coverage_declaration()
        ids = "、".join(gap["ids"])
        decl = {"max_per_run": coverage["resume_max_per_run"]}
        kinds, extra = [str(coverage["notice_code"])], {"kind": "requirements"}
        head = resume_why = text("resume_head", ids=ids)
        prompt = text("resume_prompt", report=report, ids=ids)
        who = "审计" if role == "auditor" else "执行"
        watch_root, patterns = (auditor_artifact_watch if role == "auditor" else executor_artifact_watch)(governance_root, card)
        fix_key, fix_label = f"{card}#requirements", ""
    elif evidence is not None:
        # AIPOS-F241 item 2: runtime evidence rejected by the same judgement as the verdict entry = resume the audit session to supplement
        # only the missing / unequal declared commands and rewrite only the evidence section (one declared template)
        decl = runtime_evidence_fix_declaration(contract)
        category = str(evidence.get("category") or "")
        kinds = [category]
        extra = {"kind": "runtime_evidence"}
        step_detail = f"runtime_evidence: {evidence.get('line') or ''}"
        head = f"审计卡 {card} 报告运行证据不合({evidence.get('line') or category})"
        prompt = runtime_evidence_fix_prompt(contract, evidence)
        what, who = "审计报告运行证据不合", "审计"
        outlet = "让审计体只补缺 / 不等的证据并改写「独立运行证据」节(只补证据指令见下一条)"
        code_outcome = "not_derivable"
        watch_root, patterns = auditor_artifact_watch(governance_root, card)
        resume_why = "AIPOS-F241 只补运行证据"
        fix_key, instruction, fix_label = f"{card}#runtime_evidence", "只补证据指令", "补运行证据"
    elif same_round is not None:
        # AIPOS-F238 item 2: the advisor reviewed the rejected return (same round, not a rework round) = resume the executor with the
        # rejection + the advisor's points + acceptance (one declared template); the re-submission goes through the same artifact entry
        decl = same_round_fix_declaration(contract)
        rec = same_round.get("rejection") or {}
        review = same_round.get("review") or {}
        review_id = str(review.get("verdict_id") or review.get("review_id") or "")
        category = str(rec.get("category") or "")
        kinds = [category]
        extra = {"kind": "same_round", "review_id": review_id}
        say(f"[{index}] 同轮补正 @ {node}/{state} ({card}) 顾问复核 {review_id} 所审交回拒收 {rec.get('rejection_id')}({category})")
        head = f"执行卡 {card} 交回入门被拒 {rec.get('rejection_id')}({category})经顾问复核 {review_id} 同轮补正"
        prompt = executor_same_round_fix_prompt(contract, report, same_round)
        what, who = "同轮补正(交回入门被拒)", "执行"
        outlet = "让执行体按拒因与顾问要点修产物后重写交回报告(同轮补正指令见下一条)"
        code_outcome = "not_derivable"
        watch_root, patterns = executor_artifact_watch(governance_root, card)
        resume_why = "AIPOS-F238 同轮补正(拒因 + 顾问要点)"
        fix_key, instruction, fix_label = f"{card}#same_round:{review_id}", "同轮补正指令", "同轮补正"
        from tools.aipos_cli.next_resolver import legal_exits_for_card

        exits_text = str((legal_exits_for_card(governance_root, card) or {}).get("text") or "")
    elif unreadable:
        # AIPOS-F232 item 2: report header unreadable (YAML error) = same mechanism for both roles; the diagnosis comes from the
        # artifact-ingest check (header_problem via artifact_ingest.report_unreadable_problem), never judged here
        problem = check.get("header_problem")
        if not isinstance(problem, dict) or not problem.get("correctable"):
            return None  # not this card's report (card / record unreadable) = the original hard stop
        decl = report_fix_declaration(contract, role)
        kinds = list(problem.get("kinds") or [])
        say(f"[{index}] 报告头读不出 @ {node}/{state} ({card}) {check.get('category')}: {problem.get('problem')}")
        head = f"{'审计' if role == 'auditor' else '执行'}卡 {card} 报告头读不出({problem.get('problem')})"
        prompt = report_unreadable_fix_prompt(contract, report, problem, role)
        what = "报告头读不出(报告格式错)"
        who = "审计" if role == "auditor" else "执行"
        outlet = f"让{who}体只修报告头使其可解析(修头指令见下一条)"
        code_outcome = "gate_rejected" if role == "auditor" else "not_derivable"
        watch_root, patterns = (auditor_artifact_watch if role == "auditor" else executor_artifact_watch)(governance_root, card)
        resume_why = "AIPOS-F232 修报告头(读不出)"
    elif role == "executor" and not isinstance(check.get("header_problem"), dict):
        if not artifact_fix:
            return None  # AIPOS-F236: artifact fixes only for a rejected return step / the return_rejected derivation
        # AIPOS-F236 item 3: the artifact entry rejected the return for its artifacts (category in report_fix.executor.artifact.categories;
        # the header is fine) = resume the executor once to fix the artifacts by the rejection; other categories = not this case
        decl = artifact_fix_declaration(contract)
        category = str(check.get("category") or "")
        if check.get("ok") or category not in [str(c) for c in decl["categories"]]:
            return None
        kinds = [category]
        say(f"[{index}] 交回被产物入口拒收 @ {node}/{state} ({card}) {category}")
        head = f"执行卡 {card} 交回被产物入口拒收 {category}"
        prompt = executor_artifact_fix_prompt(contract, report, check)
        what, who, outlet = "交回被产物入口拒收", "执行", "让执行体按拒因修产物后重写交回报告(修产物指令见下一条), 或按合法出口择一"
        code_outcome = "not_derivable"
        watch_root, patterns = executor_artifact_watch(governance_root, card)
        resume_why = "AIPOS-F236 按交回拒因修产物"
        fix_key, instruction, fix_label = f"{card}#artifact", "修产物指令", "修产物"
        from tools.aipos_cli.next_resolver import legal_exits_for_card

        exits = legal_exits_for_card(governance_root, card)
        exits_text = str((exits or {}).get("text") or "")
    elif role == "executor":
        problem = check.get("header_problem")
        decl = report_fix_declaration(contract, "executor")
        kinds = list(problem.get("kinds") or [])
        say(f"[{index}] 交回被拒 @ {node}/{state} ({card}) {check.get('category')}: " + " ".join(str(r) for r in check.get("reasons") or []))
        if not problem.get("correctable"):
            detail = f"交回报告头: {problem.get('problem')}; 不可更正(补法: {problem.get('fix')}), 按原规则结束"
            recorder.report_fix({"card": card, "role": role, "outcome": "not_correctable", "kinds": kinds, "session_id": None, "detail": detail})
            say(f"[{index}] report_fix: {card} {detail}")
            return None
        head = f"执行卡 {card} 交回报告头不合本卡交回契约({problem.get('problem')}; 补法: {problem.get('fix')})"
        prompt = executor_report_fix_prompt(contract, report, problem)
        what, who, outlet = "交回报告头不合契约", "执行", "让执行体只改交回报告头(修头指令见下一条)"
        code_outcome = "not_derivable"
        watch_root, patterns = executor_artifact_watch(governance_root, card)
        resume_why = "AIPOS-F204 修交回报告头"
    elif role == "auditor" and not check.get("ok") and str(check.get("category") or "") in [
            str(c) for c in artifact_fix_declaration(contract, "auditor")["categories"]]:
        # AIPOS-F239 item 2: the verdict entry rejected the audit report for its content (e.g. a plaintext credential; the rejection
        # lists file / line / kind only) = resume the audit session once to fix the report (report_fix.artifact)
        decl = artifact_fix_declaration(contract, "auditor")
        category = str(check.get("category") or "")
        kinds = [category]
        say(f"[{index}] 审计报告被裁决入口拒收 @ {node}/{state} ({card}) {category}")
        head = f"审计卡 {card} 审计报告被裁决入口拒收 {category}"
        prompt = auditor_artifact_fix_prompt(contract, report, check)
        what, who, outlet = "审计报告被裁决入口拒收", "审计", "让审计体按拒因只修审计报告后重新入门(修报告指令见下一条)"
        code_outcome = "gate_rejected"
        watch_root, patterns = auditor_artifact_watch(governance_root, card)
        resume_why = "AIPOS-F239 按裁决拒因修审计报告"
        fix_key, instruction = f"{card}#artifact", "修报告指令"
    else:
        diag = check.get("tip_diagnosis")
        if check.get("category") != "INGEST_TIP_MISMATCH" or not isinstance(diag, dict):
            return None
        decl = report_fix_declaration(contract)
        kinds = list(diag.get("kinds") or [])
        say(f"[{index}] 门拒 @ verdict ({card}) INGEST_TIP_MISMATCH: " + " ".join(str(r) for r in check.get("reasons") or []))
        if not diag.get("correctable"):
            detail = f"形式诊断: {diag['text']}; 不续接(真审错了产物), 按原规则须对当前 tip 重审"
            recorder.report_fix({"card": card, "role": role, "outcome": "not_correctable", "kinds": kinds, "session_id": None, "detail": detail})
            say(f"[{index}] report_fix: {card} {detail}")
            return None
        head = f"审计卡 {card} 报告头 commit_sha={diag['commit_sha']} ≠ 被审分支 tip={diag['tip']}(形式诊断: {diag['text']})"
        prompt = str(decl["prompt"])
        for key, value in (("artifact", report), ("branch", diag.get("branch") or ""), ("commit_sha", diag["commit_sha"]),
                           ("tip", diag["tip"]), ("diagnosis", diag["text"])):
            prompt = prompt.replace("{" + key + "}", str(value))
        what, who, outlet = "审计报告头形式错误", "审计", "让审计体只更正报告头 commit_sha"
        code_outcome = "gate_rejected"
        watch_root, patterns = auditor_artifact_watch(governance_root, card)
        resume_why = "AIPOS-F180B 修报告头 commit_sha"

    def end(outcome: str, why: str, session_id: str | None = None) -> str | None:
        recorder.report_fix({"card": card, "role": role, "outcome": outcome, "kinds": kinds, "session_id": session_id, "detail": f"{why}; {head}",
                             **extra})
        if gap is not None:
            say(f"[{index}] report_fix: {card} " + text("resume_continue", ids=ids, why=why))
            return None
        code = exit_code_for(contract, code_outcome)
        msg = (f"{what}, {why}: {head}。出口(advisor_fix, 不升 Owner): {outlet}, "
               f"见 lybra loop status --task-id {task_id} --workspace-root {governance_root} 的下一条")
        if role == "executor" or unreadable or fix_key != card:  # AIPOS-F232: 读不出的审计报告同样把修头指令带进结束原文(子 agent 审计时顾问派给审计实例); AIPOS-F239: 审计报告修报告指令同此; AIPOS-F241: 只补证据指令同此
            msg += f"\n  {instruction}(会话不可续接时顾问派给本卡{who}实例): {prompt}"
        if exits_text:  # AIPOS-F236: 交回入门拒收 = 附合法出口全集(修后重交 / 换新主体 / 撤卡 / 改范围)
            msg += f"\n  {exits_text}"
        say(f"[{index}] exit {code} — {msg}")
        result.outcome, result.exit_code, result.message, result.reason = code_outcome, code, msg, str(decl["end_reason"])
        return "ended"

    def not_resumable(why: str, session_id: str | None = None) -> str | None:
        if evidence is None:
            return end("not_resumable", why, session_id)
        # AIPOS-F241 item 2: not resumable = the original rule (fresh launch, relaunch_cap) with the same instruction in the kickoff
        recorder.report_fix({"card": card, "role": role, "outcome": "not_resumable", "kinds": kinds, "session_id": session_id,
                             "detail": f"{why}; 照原规则新拉起(开工稿附只补证据指令); {head}", **extra})
        say(f"[{index}] report_fix: {card} {why}, 照原规则新拉起审计体(开工稿附上一轮拒因与只补证据指令)")
        return None

    used, cap = fixes.get(fix_key, 0), int(decl["max_per_run"])
    if used >= cap:
        return end("exhausted", f"本运行已续接{who}会话{fix_label} {used}/{cap} 次仍被拒")
    try:
        session = latest_launch_session(governance_root, task_id, card, own=recorder.meta, contract=contract)
    except LoopRunRecordError as exc:
        return not_resumable(f"运行记录读不出, 找不到{who}会话: {exc}")
    if session is None:
        return not_resumable(f"{who}会话不可续接(本卡运行记录无该{who}卡的固定会话 id)")
    sid = session["session_id"]
    plan = plan_launch(governance_root, card, policy=policy, no_launch=no_launch, decl=launch_decl, already_launched=launched,
                       resume_session=sid, resume_kickoff=prompt)
    if plan.refusal:
        return not_resumable(f"{who}会话 {sid} 不可续接: {plan.refusal}", sid)
    if session.get("workstation") and str(session["workstation"]) != str(plan.cwd):
        return not_resumable(f"{who}会话 {sid} 记录在工位 {session['workstation']}, 该{who}实例现工位 {plan.cwd}", sid)
    fixes[fix_key] = used + 1
    step = LoopStep(index, "wait", node, state, card, artifacts=patterns, detail=step_detail)
    step.launch = {**plan.to_dict(), "report_fix": fixes[fix_key]}
    start = _report_fingerprint(report)
    say(f"[{index}] report_fix: {head} → 同会话 {sid} 续接{fix_label} {fixes[fix_key]}/{cap}")
    recorder.step_started(index, "wait", node, state, card, waiting_for=patterns, mode="launch", detail=step_detail or None)
    watch_args = _watch_args(watch_root, patterns, max_wait=max_wait, interval=interval)

    def _ready(_matched: list[str]) -> bool:
        return _report_fingerprint(report) != start  # rewritten report only (the rejected one does not count)

    untouched = (result.outcome, result.exit_code, result.message, result.reason)
    with _signals_raise_interrupt():
        run = _launch_once(index, step, plan, governance_root, result, contract=contract, decl=launch_decl, watch=watch,
                           watch_args=watch_args, ready=_ready, say=say, actor=actor,
                           envelope_id=str((policy or {}).get("policy_id") or ""), recorder=recorder,
                           resume=int(session["launches"]), resume_why=resume_why)
    steps.append(step)
    if run["outcome"] == "artifact_ready":
        recorder.report_fix({"card": card, "role": role, "outcome": "resumed", "kinds": kinds, "session_id": sid,
                             "detail": f"同会话 {sid} 续接后报告已改写, 重新入门; {head}", **extra})
        return "resumed"
    if run["outcome"] not in ("early_exit", "timeout"):
        if gap is not None:
            result.outcome, result.exit_code, result.message, result.reason = untouched
            return end("not_resumable", run["outcome"], sid)
        return "ended"  # launch_failed / record_failed: _launch_once already filled result
    step.ok = False
    why = (f"续接后报告未改写({who}进程已退出)" if run["outcome"] == "early_exit"
           else f"续接后等待报告改写超时(已终止{who}进程组)")
    return end("not_rewritten", f"同会话 {sid} {why}", sid)


def _claimed_worktree_repair(index: int, card: str, governance_root: Path, result: LoopResult, *, steps: list[LoopStep],
                             contract: dict[str, Any], node: Any, state: Any, actor: str, say: Callable[[str], None],
                             recorder: LoopRunRecorder) -> bool:
    """AIPOS-F178 件③: 等待目标卡已认领、须建树(next_resolver.card_needs_worktree)而工作树不在落点 = 等待前自动补建(唯一实现
    next_resolver.repair_missing_worktree, 与 `lybra queue repair --confirm` 同一函数, 写修复记录), 运行记录 worktree_repairs 记一条、
    loop 输出一行 `[轮] worktree_repair: …`; 补建成功 / 无需补建(未认领 / 不须建树 / 已在落点 / 判不出——交既有等待与开工核验出声)
    = 返回 False 照常进入等待。补建失败 = 本运行以 worktree_repair_failed 结束(not_derivable 退出码), 结束原文给修复命令, 返回 True。"""
    from tools.aipos_cli.next_resolver import repair_missing_worktree, worktree_repair_command

    who = actor or "loop"
    preview = repair_missing_worktree(governance_root, card, who, confirm=False)
    if not preview.get("applicable"):
        return False
    repaired = repair_missing_worktree(governance_root, card, who, confirm=True)
    created = repaired.get("action") == "created"
    preview_cmd = worktree_repair_command(card, who, governance_root)
    recorder.worktree_repair({"card": card, "outcome": "created" if created else "failed",
                              "worktree_path": repaired.get("worktree_path"), "repair_command": preview_cmd,
                              "detail": str(repaired.get("message") or "")})
    if created:
        say(f"[{index}] worktree_repair: {repaired.get('message')}")
        return False
    msg = (f"已认领卡 {card} 缺卡工作树, 自动补建失败: {repaired.get('message')}; 出口: {preview_cmd} 预演看拒因, "
           f"修好后加 --confirm, 再用原命令重跑 loop")
    steps.append(LoopStep(index, "execute", node, state, card, action_type="worktree_repair",
                          command=worktree_repair_command(card, who, governance_root, confirm=True), ok=False, exit_code=1, message=msg))
    say(f"[{index}] exit 4 — {msg}")
    result.outcome, result.exit_code, result.message = "not_derivable", exit_code_for(contract, "not_derivable"), msg
    result.missing_records, result.suggested_action = [f"卡工作树 {repaired.get('worktree_path') or ''}"], preview_cmd
    result.reason = "worktree_repair_failed"
    return True


def _acquire_resources(index: int, card: str, governance_root: Path, result: LoopResult, *, resources: list[str],
                       contract: dict[str, Any], node: Any, state: Any, say: Callable[[str], None], recorder: LoopRunRecorder,
                       watch: Callable[..., int], guard: Any, max_wait: float, interval: float) -> bool:
    """AIPOS-F179 item 2: take the card's exclusive resources (verbs.schema lybra_loop.resource_lock) or queue for them.
    The request is written first, then judged (loop_run_record.resource_conflict, same liveness as single instance);
    after marking held the judgement runs once more (an earlier-ordered holder that appeared meanwhile wins, we go back
    to waiting), so two simultaneous requests never both hold. Busy = wait through the single waiting primitive (agent
    watch over paths.loop_runs_root, re-judged each poll) within max_wait in total; acquired = return False (caller
    proceeds to the wait step). Still busy at the bound = this run ends with resource_lock.end_reason (wait_timeout exit
    code) and True is returned. Unreadable run records = fail-closed (not_derivable)."""
    from tools.aipos_cli.loop_run_record import loop_runs_root, resource_conflict, resource_lock_declaration

    decl = resource_lock_declaration(contract)
    names = ", ".join(resources)
    recorder.resource_request(resources, card)
    started = utc_now()
    root = loop_runs_root(governance_root)
    guard_kw = {"deploy_guard": guard} if guard is not None and getattr(guard, "applicable", False) else {}
    queued = False
    failure: list[str] = []

    def judge() -> dict[str, Any] | None:
        return resource_conflict(governance_root, recorder.meta, contract=contract)

    def stop(outcome: str, reason: str, msg: str) -> bool:
        say(f"[{index}] exit {exit_code_for(contract, outcome)} — {msg}")
        result.outcome, result.exit_code, result.message = outcome, exit_code_for(contract, outcome), msg
        result.reason = reason
        return True

    def unreadable(why: str) -> bool:
        return stop("not_derivable", "not_derivable", f"运行记录读不出, 无从判定独占资源 {names} 是否被占, 拒推进(fail-closed): {why}")

    def ready(_matched: list[str]) -> bool:
        if recorder.stop_request() is not None:  # AIPOS-F231 件②: 排队中收到停线请求 = 醒来收口(未持有, 无可释放)
            return True
        try:
            current = judge()
        except LoopRunRecordError as exc:
            failure.append(str(exc))
            return True
        if current is not None:
            recorder.resource_waiting(current)
            return False
        return True

    for _attempt in range(3):
        try:
            conflict = judge()
            if conflict is None:
                recorder.resource_held()
                conflict = judge()  # re-check after holding: an earlier-ordered holder wins
        except LoopRunRecordError as exc:
            return unreadable(str(exc))
        if conflict is None:
            waited = int((utc_now() - started).total_seconds())
            note = f"; 排队 {waited}s 后获得(占用者已结束)" if queued else ""
            say(f"[{index}] resource: " + str(decl["acquired_message"]).replace("{resources}", names).replace("{waited}", note))
            return False
        recorder.resource_waiting(conflict)
        if not queued:
            say(f"[{index}] resource_wait: {conflict['message']}")
            recorder.step_started(index, str(decl["wait_kind"]), node, state, card,
                                  waiting_for=[f"resource:{r}" for r in resources], hint=conflict["message"])
            queued = True
        remaining = max_wait - (utc_now() - started).total_seconds()
        if remaining <= 0:
            break
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink):
            rc = watch(_watch_args(root, ["*/looprun_*.md"], max_wait=remaining, interval=interval), expect_ready=ready, **guard_kw)
        if recorder.stop_request() is not None:
            return _stop_requested_end(index, governance_root, result, contract=contract, recorder=recorder, say=say)
        if failure:
            return unreadable(failure[0])
        if rc != declared_exit_code("lybra_agent_watch", "change"):
            break
    try:
        last = judge()
    except LoopRunRecordError as exc:
        return unreadable(str(exc))
    if last is None:
        recorder.resource_held()
        say(f"[{index}] resource: " + str(decl["acquired_message"]).replace("{resources}", names).replace("{waited}", ""))
        return False
    return stop("wait_timeout", str(decl["end_reason"]), f"等独占资源 {names} 超过 {max_wait:g}s 仍被占用: {last['message']}")


def _adopt_own_deploy(index: int, guard: Any, governance_root: Path, task_id: str, *, say: Callable[[str], None],
                      recorder: LoopRunRecorder) -> None:
    """AIPOS-F155 件③(gap #136): 本 loop 的 finalize 步成功后, 以本卡 finalization 记录的合入提交(merge_commit, 推导核派 close 同一字段;
    记录唯一判据 finalization_record.existing_finalization_records)让 DeployGuard 采纳本进程自己引起的部署(DeployGuard.adopt_own_deploy
    唯一实现); 部署链接未指向该提交(未部署 / 部署失败 / 期间他人部署)= 基线不动, 下一步照常比对(非本 loop 引起的变化仍 deploy_changed)。"""
    if not getattr(guard, "applicable", False):
        return
    from tools.aipos_cli.deploy_runtime import short
    from tools.aipos_cli.finalization_record import existing_finalization_records

    records = existing_finalization_records(governance_root, task_id)
    fm = _read_frontmatter(records[0]) if records else {}
    merge_commit = str(fm.get("merge_commit") or fm.get("commit") or "").strip()
    adopted = guard.adopt_own_deploy(merge_commit) if merge_commit else None
    if adopted is None:
        return
    recorder.deploy_adopted(adopted)
    say(f"[{index}] 本 loop finalize 已部署 commit {short(adopted['to'])}(本卡合入提交): 部署比对基线 {short(adopted['from'])} → "
        f"{short(adopted['to'])}, 自身部署不触发 deploy_changed, 继续收尾(收尾仍跑本进程快照 {adopted.get('running_release')} 的代码, "
        "本卡新代码下次 loop 运行生效)")


def _deploy_changed_end(index: int, change: dict[str, Any], result: LoopResult, *, contract: dict[str, Any],
                        say: Callable[[str], None], recorder: LoopRunRecorder, note: str = "",
                        note_label: str = "等待步续等未成(AIPOS-F166)") -> LoopResult:
    """AIPOS-F152 件①: 部署已更新 → end_reason deploy_changed(exit_codes.deploy_changed), 运行记录 deploy 段写新旧提交。
    AIPOS-F166 件①: note = 等待步续等不可行的原因(新快照不可用 / 余步为 0 / exec 失败), 附在结束原文末。"""
    from tools.aipos_cli.deploy_runtime import change_commits

    code = exit_code_for(contract, "deploy_changed")
    msg = (f"部署已更新({change_commits(change)}), 本 loop 跑的是旧版本代码, 已在步间停下(未执行下一步): "
           f"用原命令重跑 loop 从断点续做(已落的步不重复)。快照 {change.get('running_release')}, 部署链接 {change.get('deploy_current')}"
           + (f"。{note_label}: {note}" if note else ""))
    recorder.deploy_changed(change)
    say(f"[{index}] exit {code} — {msg}")
    result.outcome, result.exit_code, result.message, result.reason = "deploy_changed", code, msg, "deploy_changed"
    return result


def _is_envelope_rejection(step: LoopStep, contract: dict[str, Any]) -> bool:
    """AIPOS-F166 件②: 账务步拒因属信封——退出码 = exit_codes.no_envelope(派生命令无覆盖驱动方的有效信封 / 薄壳一阶段被信封门拒,
    AIPOS-F78B 件③), 或拒因原文含 transitions envelope_guards 声明的 ENVELOPE_* 码(autonomy_policy.envelope_guard_codes)。"""
    from tools.aipos_cli.autonomy_policy import envelope_guard_codes

    if int(step.exit_code) == exit_code_for(contract, "no_envelope"):
        return True
    text = f"{step.message}\n{step.output}"
    return any(code in text for code in envelope_guard_codes())


# ---------------------------------------------------------------------------
# AIPOS-F166 件①(gap #151): 等待步遇部署更新 → re-exec 到新部署快照, 从同一等待步续等(声明 verbs.schema
# lybra_loop.deploy_consistency.wait_reexec)。判定 = F152 DeployGuard(check / current_snapshot); 换代码 = F143 子进程新代码机制
# workstation_wiring.lybra_cli_invocation(同一解释器 + 代码树根, 代码树根 = 新快照), os.execve 替换本进程(同一 pid)。
# ---------------------------------------------------------------------------

@dataclass
class WaitReexec:
    """续等口: launcher(参数, 新快照根) 以新快照代码替换本进程(成功不返回; 失败抛 OSError / RuntimeError);
    extra_args = CLI 层旗标(--json / --verbose), 原样带给新进程。"""

    launcher: Callable[[list[str], Path], None]
    extra_args: list[str] = field(default_factory=list)

    def launch(self, args: list[str], target: Path) -> None:
        self.launcher([*args, *self.extra_args], target)


def _reexec_args(task_id: str, governance_root: Path, *, driver_actor: str, envelope_id: str, remaining: int, max_wait: float,
                 interval: float, no_launch: bool, connection_json: str | None, run_id: str) -> list[str]:
    """新进程的 `lybra loop` 参数: 原参数原样(路径一律绝对: 新进程 cwd = 新快照根), --max-steps = 余步, --continues-run = 本 run_id。"""
    args = ["loop", "--task-id", task_id, "--workspace-root", str(Path(governance_root).resolve()), "--actor", driver_actor]
    if envelope_id:
        args += ["--envelope", envelope_id]
    args += ["--max-steps", str(int(remaining)), "--max-wait", f"{float(max_wait):g}", "--interval", f"{float(interval):g}",
             "--continues-run", run_id]
    if no_launch:
        args.append("--no-launch")
    if connection_json:
        args += ["--connection-json", str(Path(connection_json).expanduser().resolve())]
    return args


def _step_reexec(index: int, change: dict[str, Any], guard: Any, wait_reexec: WaitReexec, *, governance_root: Path, task_id: str,
                 contract: dict[str, Any], recorder: LoopRunRecorder, say: Callable[[str], None], actor: str, args: list[str]) -> str:
    """AIPOS-F241 件④: 两步之间部署已更新 → 连续换快照未超声明上限(verbs.schema lybra_loop.deploy_consistency.step_reexec.max_consecutive;
    次数唯一判定 loop_run_record.step_reexec_streak)= 日志写顾问未读更新提示(与 loop status / next 同一提示, 无未读不写)后经 _wait_reexec
    (kind=step)换新快照从当前推导点续跑(成功不返回)。返回 = 不续跑的原因(调用方照 deploy_changed 停, 原因附结束原文)。"""
    from tools.aipos_cli.loop_run_record import step_reexec_streak

    decl = step_reexec_declaration(contract)
    cap = int(decl["max_consecutive"])
    try:
        streak = step_reexec_streak(governance_root, task_id, recorder.meta, contract=contract)
    except LoopRunRecordError as exc:
        return f"运行记录读不出, 连续换快照次数判不出(fail-closed): {exc}"
    if streak >= cap:
        return (f"已连续 {streak} 次步间换快照且其间未落任何一步(声明 step_reexec.max_consecutive={cap}), 部署仍在变, 不再续跑; "
                "部署稳定后用原命令重跑 loop 从断点续做")
    from tools.aipos_cli.advisor_updates_cli import advisor_banner_lines

    for line in advisor_banner_lines(governance_root, actor or None):  # 未读更新提示(无未读 = [], 读不出 = 一行告警原文)
        say(f"[{index}] {line}")
    return _wait_reexec(index, change, guard, wait_reexec, recorder=recorder, say=say, args=args, kind="step",
                        streak=(streak + 1, cap))


def step_reexec_declaration(contract: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F241 件④: verbs.schema lybra_loop.deploy_consistency.step_reexec(唯一读取口); 缺 / 形不合 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError

    decl = (contract.get("deploy_consistency") or {}).get("step_reexec")
    where = f"verbs.schema.json verbs.{LOOP_VERB}.deploy_consistency.step_reexec"
    if not isinstance(decl, dict):
        raise SchemaLoadError(f"{where} 未声明(AIPOS-F241)")
    cap = decl.get("max_consecutive")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise SchemaLoadError(f"{where}.max_consecutive 须为 ≥ 1 的整数")
    if str(decl.get("end_reason") or "") not in ((contract.get("run_record") or {}).get("end_reasons") or {}):
        raise SchemaLoadError(f"{where}.end_reason 须为已声明的 run_record.end_reasons 键")
    return decl


def _wait_reexec(index: int, change: dict[str, Any], guard: Any, wait_reexec: WaitReexec, *, recorder: LoopRunRecorder,
                 say: Callable[[str], None], args: list[str], kind: str = "wait", streak: tuple[int, int] | None = None) -> str:
    """等待步续等: 新快照可用且有余步 → 日志 / 运行记录各一行(本运行以 deploy_reexec 结束, 记录封存)→ launcher 替换本进程(不返回)。
    返回 = 续等不可行的原因(调用方照 deploy_changed 停, 原因附结束原文); launcher 失败 = 解封记录, 由调用方写 deploy_changed 终态。
    AIPOS-F241 件④: kind = step = 两步之间换快照从当前推导点续跑(本轮尚未执行; 同一机制, 日志文案与运行记录 reexec.kind 区分),
    streak = (本次是第几次连续步间换快照, 上限)。"""
    from tools.aipos_cli.deploy_runtime import EntryError, change_commits, short

    remaining = int(args[args.index("--max-steps") + 1])
    if remaining < 1:
        return f"--max-steps 已用尽(本{'等待' if kind == 'wait' else ''}步为第 {index} 轮), 不再续{'等' if kind == 'wait' else '跑'}"
    try:
        target = guard.current_snapshot()
    except EntryError as exc:
        return f"新部署快照不可用: {exc}"
    args = [*args, *wait_reexec.extra_args]
    if kind == "step":
        say(f"[{index}] 部署变更: 两步之间部署已更新({change_commits(change)}); 本轮尚未推导 / 执行(无门动词在执行) → re-exec 到新部署快照 "
            f"{target.name}(commit {short(change.get('to'))}), 从当前推导点续跑(进程号不变; 本运行记录 {recorder.run_id} 以 deploy_reexec 结束, "
            f"新运行记录 continues_run={recorder.run_id}; 余 {remaining} 轮; 连续步间换快照 {streak[0] if streak else 1}/{streak[1] if streak else '-'})")
    else:
        say(f"[{index}] 等待中部署已更新({change_commits(change)}); 本步是等待步(无副作用) → re-exec 到新部署快照 {target.name}"
            f"(commit {short(change.get('to'))}), 从同一等待步续等(进程号不变; 本运行记录 {recorder.run_id} 以 deploy_reexec 结束, "
            f"新运行记录 continues_run={recorder.run_id}; 余 {remaining} 轮)")
    recorder.reexec(change, target=target, kind=kind)
    try:
        wait_reexec.launcher(args, target)
    except (OSError, RuntimeError, EntryError) as exc:
        recorder.reexec_failed(f"{type(exc).__name__}: {exc}")
        return f"re-exec 失败({type(exc).__name__}: {exc})"
    recorder.reexec_failed("launcher 返回而未替换进程")
    return "re-exec 未替换进程(launcher 返回)"


def exec_into_snapshot(args: list[str], target: Path) -> None:
    """以新部署快照的代码替换本进程(同一 pid), 跑 `lybra <args>`。派生构造 = F143 workstation_wiring.lybra_cli_invocation(同一解释器 +
    代码树根前置 PYTHONPATH, 零 PATH 依赖; 代码树根 = target)。cwd 切到快照根: `python -m` 的 sys.path[0] = cwd, 防调用方 cwd 里同名
    tools 包遮蔽快照代码(新进程参数已全为绝对路径)。exec 失败 = cwd 复原后原样抛 OSError(调用方退回 deploy_changed)。"""
    from tools.aipos_cli.workstation_wiring import lybra_cli_invocation

    argv, env = lybra_cli_invocation(list(args), code_root=Path(target))
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):  # 输出端已断开(ssh 断线): 无可冲刷, 照常替换进程
            continue
    cwd = os.getcwd()
    os.chdir(str(target))
    try:
        os.execve(argv[0], argv, env)
    except OSError:
        os.chdir(cwd)
        raise


def run_loop_cli(args: Any) -> int:
    """CLI 入口(`lybra loop`)。参数缺省读 verbs.schema; 输出人读或 --json; 返回声明的退出码。"""
    from tools.aipos_cli.aipos_cli import _find_repo_root_for_args

    milestone = getattr(args, "milestone", None)
    if milestone and getattr(args, "task_id", None):
        from tools.aipos_cli.milestone_loop import text

        print(f"lybra loop: error: {text('both')}", file=sys.stderr)
        return 2
    if not milestone and not getattr(args, "task_id", None):
        # AIPOS-F131: --task-id 由 argparse 必填改为此处校验(父解析器挂了 status 子命令); 文案与退出码同 argparse 必填缺失
        print("lybra loop: error: the following arguments are required: --task-id(看进度: lybra loop status)", file=sys.stderr)
        return 2
    try:
        governance_root = Path(_find_repo_root_for_args(args))  # AIPOS-F144: 唯一薄壳(全局/子命令级 --workspace-root 同义)
    except FileNotFoundError as exc:
        print(f"lybra loop: cannot resolve governance root: {exc}", file=sys.stderr)
        return exit_code_for(load_loop_contract(), "not_derivable")
    json_mode = bool(getattr(args, "json", False))
    sink = io.StringIO() if json_mode else sys.stdout
    try:
        return (_run_milestone_cli if milestone else _run_loop_cli_body)(args, governance_root, json_mode, sink)
    except LoopInterrupted as exc:
        # AIPOS-F95 件③: 拉起的进程组已终止; 按收到的信号退出(不新增退出码)
        import signal as _signal

        err = TolerantOutput(sys.stderr)  # AIPOS-F107: ssh 断线后 stderr 也已断开, 写失败不改按信号退出
        if json_mode:
            err(sink.getvalue())
        err(f"lybra loop {milestone or args.task_id}: 收到信号 {exc.signum}, 已终止拉起的 harness 进程组, 按该信号退出")
        _signal.signal(exc.signum, _signal.SIG_DFL)
        os.kill(os.getpid(), exc.signum)
        return 128 + exc.signum  # 仅当信号被外部屏蔽时到达


def _cli_wait_reexec(args: Any, json_mode: bool, sink: TextIO) -> WaitReexec:
    """AIPOS-F166 件①: CLI 的续等口——新进程带上本进程的 CLI 层旗标(--json / --verbose); --json 模式本进程攒下的人读行先写 stderr
    (stdout 留给新进程的那一份 JSON 结果; 这些行也已在运行日志里)。"""
    extra = (["--json"] if json_mode else []) + (["--verbose"] if getattr(args, "verbose", False) else [])

    def launcher(reexec_args: list[str], target: Path) -> None:
        if json_mode:
            TolerantOutput(sys.stderr)(sink.getvalue())
        exec_into_snapshot(reexec_args, target)

    return WaitReexec(launcher=launcher, extra_args=extra)


def _run_milestone_cli(args: Any, governance_root: Path, json_mode: bool, sink: TextIO) -> int:
    """AIPOS-F352: `lybra loop --milestone <id>`(唯一实现 milestone_loop.run_milestone; 每张卡仍由单卡 loop 推进)。"""
    from tools.aipos_cli.milestone_loop import run_milestone

    result = run_milestone(governance_root, str(args.milestone), actor=args.actor, envelope=args.envelope, connection_json=args.connection_json,
                           max_steps=args.max_steps, max_wait=args.max_wait, interval=args.interval, no_launch=bool(args.no_launch),
                           out=TolerantOutput(sink), reexec=_cli_wait_reexec(args, json_mode, sink).launch)
    if json_mode:
        TolerantOutput(sys.stdout)(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    return result.exit_code


def _run_loop_cli_body(args: Any, governance_root: Path, json_mode: bool, sink: TextIO) -> int:
    result = run_loop(
        args.task_id,
        governance_root,
        connection_json=getattr(args, "connection_json", None),
        actor=getattr(args, "actor", None),
        policy_id=getattr(args, "envelope", None),
        max_steps=getattr(args, "max_steps", None),
        max_wait=getattr(args, "max_wait", None),
        interval=getattr(args, "interval", None),
        out=sink,
        no_launch=bool(getattr(args, "no_launch", False)),
        wait_reexec=_cli_wait_reexec(args, json_mode, sink),
        continues_run=getattr(args, "continues_run", None),
    )
    if json_mode:
        TolerantOutput(sys.stdout)(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    elif result.exit_code != 0:
        TolerantOutput(sys.stderr)(f"lybra loop {result.task_id}: {result.outcome} (exit {result.exit_code})")
    return result.exit_code  # AIPOS-F107: 输出端断开不改声明退出码


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
