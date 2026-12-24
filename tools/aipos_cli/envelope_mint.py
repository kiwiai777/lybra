"""AIPOS-F172 — `lybra envelope mint` 唯一实现(CLI 与看板信封页同调; 原 aipos_cli 内联逻辑原样收口于此, 行为不变)。

- build_mint_payload: 信封 payload 唯一构造(--dry-run 本地预演与 --confirm 门路径同读; 门 envelope 路径只要 decision_id + autonomy_policy)。
  看板调用方另带来源字段(capture_surface / captured_by / decision_rationale, 门 owner_decision_writer 授权记录合成同读), CLI 缺省不带(行为不变)。
- mint_preview: --dry-run = 本地同一 writer(board_adapter.record_owner_decision dry_run=True), 零写入。
- mint_via_gate: --confirm = 逐张经门两阶段签(lybra_owner_decision_record_dry_run → _confirm, OWNER_CONFIRMED), 门生记录经 F158 同一提交口
  governance_commit.land_written_paths 落账。凭据只经 load_role_token(F157 唯一取凭据口)从 connection.json 读, 报告只出指纹。
  不打印: 返回报告(exit_code / error / signed / landing / landing_line), 出声由调用方(CLI 文本 / JSON; 看板应答)。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tools.aipos_cli.clock import iso_z
from tools.schema_constants import Verdict


def build_mint_payload(
    *,
    policy_id: str,
    agent_or_role: str,
    max_tasks: int,
    task_mode: str | None,
    expires_at: str,
    decision_summary: str,
    actor: str,
    launch_harnesses: list[str] | None = None,
    lane_repo: str | list[str] | None = None,
    provenance: dict[str, str] | None = None,
) -> dict[str, Any]:
    """信封 payload 唯一构造。provenance = 可选来源字段 {capture_surface, captured_by, decision_rationale}(看板签发写明来源; 缺省不带)。"""
    from tools.aipos_cli.workspace_config import repo_name_set

    task_selector: dict[str, Any] = {}
    if task_mode:
        task_selector["task_mode"] = task_mode
    lane_repos = repo_name_set(lane_repo)  # AIPOS-F139: 仓集合唯一解析(--lane-repo 可重复)
    if lane_repos:
        # AIPOS-F134 件③: lane 选择器(门 owner_decision_writer._normalize_autonomy_policy 按 resolve_card_repo 逐个校验); 缺省 = 不限 lane
        task_selector["lane_repo"] = lane_repos
    payload: dict[str, Any] = {
        "decision_id": f"envelope-{policy_id}",
        "actor": actor,
        "decided_by_ref": actor,
        "decision_summary": decision_summary,
        "autonomy_policy": {
            "policy_id": policy_id,
            "agent_or_role": agent_or_role,
            "active_from": iso_z(),
            "expires_at": expires_at,
            "max_tasks": max_tasks,
            "task_selector": task_selector,
            # AIPOS-F95 件②(b): 拉起授权(缺省 [] = 只手工 /go); 门 owner_decision_writer 按 enums.schema harness.launch 校验
            "launch_harnesses": list(launch_harnesses or []),
        },
    }
    for key in ("capture_surface", "captured_by", "decision_rationale"):
        value = str((provenance or {}).get(key) or "").strip()
        if value:
            payload[key] = value
    return payload


def grant_ident(payload: dict[str, Any]) -> tuple[str, str]:
    """AIPOS-F224: 一份授予 payload 的 (ID, 覆盖谁) —— 信封 = (policy_id, agent_or_role); 项目授权 = (authorization_id, 「项目授权 r<修订>」)。
    mint_via_gate 的出声 / 拒因 / 落账消息同读(同一门 owner_decision_record 路径, 不另立写口)。"""
    branch = payload.get("branch_initialization")
    if isinstance(branch, dict):
        return str(payload.get("decision_id") or ""), f"local branch {branch.get('repo')}/{branch.get('branch')}"
    block = payload.get("project_authorization")
    if isinstance(block, dict):
        return str(block.get("authorization_id") or ""), f"project grant r{int(block.get('base_revision') or 0) + 1}"
    policy = payload.get("autonomy_policy") or {}
    return str(policy.get("policy_id") or ""), str(policy.get("agent_or_role") or "")


def mint_preview(payloads: list[dict[str, Any]], *, governance_root: Path, actor: str) -> list[dict[str, Any]]:
    """--dry-run: 每张经本地同一 writer 预演(零写入)。异常(FileNotFoundError / OSError / ValueError)照抛, 调用方出声。"""
    from tools.aipos_cli.board_adapter import record_owner_decision

    return [record_owner_decision(payload, dry_run=True, repo_root=governance_root, actor=actor) for payload in payloads]


def mint_via_gate(
    payloads: list[dict[str, Any]],
    *,
    governance_root: Path,
    actor: str,
    connection_json: str | None,
    token_role: str,
    project: str | None = None,
) -> dict[str, Any]:
    """逐张经门两阶段签信封: lybra_owner_decision_record_dry_run(workspace_root=目标治理根, 门按凭据 projects 校验项目范围)
    → _confirm(owner_confirmation_token=OWNER_CONFIRMED; 门另要 owner_confirm scope)。凭据只从 connection.json 读, 只出指纹。
    任一张门拒 = 停在该张(已落的照实列出), exit 1。输出以门生记录为准(performed_writes)。

    返回 report: {ok, exit_code, error, early(凭据 / 门地址未就绪 = True: 未触门, 调用方只出 Error 行), signed, landing, landing_line, ...}。
    AIPOS-F274: project = 显式目标项目(看板写例外传; 两跳都带 project 参数, 门按显式目标判项目域, Owner 角色类对 home 根内已注册项目放宽);
    缺 = 行为不变(CLI)。门写进决策记录的跨项目追溯字段(credential_project / target_project)回带到 signed 各项。"""
    from tools.aipos_cli.confirm_client import (
        GateAddressError,
        GateClient,
        GateError,
        resolve_gate_base_url,
        token_fingerprint,
    )
    from tools.aipos_cli.controlled_execute import OWNER_CONFIRMATION_TOKEN
    from tools.aipos_cli.service_mode import connection_path as workspace_connection_path
    from tools.aipos_cli.two_phase_shell_factory import load_role_token  # AIPOS-F157 件①: 取凭据唯一口(同角色多实例即拒)

    def _early(message: str) -> dict[str, Any]:
        return {"ok": False, "exit_code": 1, "early": True, "error": message, "signed": [], "landing": None, "landing_line": None}

    conn_path = workspace_connection_path(governance_root, connection_target=Path(connection_json) if connection_json else None)
    if not conn_path.is_file():
        return _early(f"凭据文件不存在: {conn_path}(--connection-json 指向持 {token_role} 凭据的 connection.json, 如门的中央凭据库)")
    try:
        token = load_role_token(connection_json_path=str(conn_path), role=token_role)
    except (OSError, ValueError) as exc:
        return _early(f"读不到 {token_role} 凭据({conn_path}): {exc}")
    try:
        # AIPOS-F106 件①: 门基址唯一推导口(委托 ConnectionResolver.resolve_gate_url), 凭据文件须声明 mcp.rpc_url
        base_url = resolve_gate_base_url(connection_json=conn_path, require_declared=True)
    except GateAddressError as exc:
        return _early(str(exc))
    signed: list[dict[str, Any]] = []
    report: dict[str, Any] = {"ok": False, "operation": "envelope_mint", "via": "gate owner_decision_record envelope path",
                              "gate_url": base_url, "credential_role": token_role, "credential_fingerprint": token_fingerprint(token),
                              "governance_root": str(governance_root), "signed": signed, "landing": None,
                              "exit_code": 1, "early": False, "error": None, "landing_line": None}

    def _finish(rc: int, error: str | None = None) -> dict[str, Any]:
        if error:
            report["error"] = error
        # AIPOS-F158 件①: 已签各张的门生记录(performed_writes: 决策记录 / 信封 / decision_log 指针)经 N6 同一提交口落账;
        # 中途门拒 = 已签的照落。落账失败不影响信封生效: 出拒因 + 补账命令, 签发成功时以声明退出码退出(post_write_landing)
        if signed:
            from tools.aipos_cli.governance_commit import land_written_paths
            from tools.schema_loader import SchemaLoadError

            written_all = [p for item in signed for p in item["written"]]
            # AIPOS-F224: 项目授权签发 / 扩大 / 撤销 = 同一门路径, 落账消息用其登记命令(post_write_landing.commands.project_authorization)
            command = "project_authorization" if any(isinstance(p.get("project_authorization"), dict) for p in payloads) else "envelope_mint"
            try:
                landing = land_written_paths(governance_root, written_all, actor,
                                             command=command, policy_ids=" ".join(item["policy_id"] for item in signed))
            except SchemaLoadError as exc:  # 落账声明不可读 = 不落账(fail-closed), 信封已生效: 拒因出声, exit 1
                landing = {"landed": False, "exit_code": 1, "reason": str(exc), "paths": written_all,
                           "line": f"⚠ 落账未完成(写入已生效, 勿重复执行写命令): {exc}"}
            report["landing"] = {k: v for k, v in landing.items() if k != "line"}
            report["landing_line"] = landing["line"]
            if rc == 0 and not landing["landed"]:
                rc = landing["exit_code"]
        report["exit_code"] = rc
        return report

    routing = {"project": str(project).strip()} if str(project or "").strip() else {}
    try:
        client = GateClient(base_url, token)
        client.initialize()
        for payload in payloads:
            ident, covers = grant_ident(payload)
            dry = client.call_tool("lybra_owner_decision_record_dry_run", {**payload, "workspace_root": str(governance_root), **routing})
            if dry.get("verdict") == Verdict.BLOCK or not dry.get("ok", False) or not dry.get("dry_run_token"):
                return _finish(1, _gate_refusal_line(dry, ident, "预演"))
            done = client.call_tool("lybra_owner_decision_record_confirm", {
                "dry_run_token": dry["dry_run_token"],
                "actor": actor,
                "owner_confirmation_token": OWNER_CONFIRMATION_TOKEN,
                "workspace_root": str(governance_root),
                **routing,
            })
            if not done.get("ok", False):
                return _finish(1, _gate_refusal_line(done, ident, "确认"))
            writes = [str(w.get("path")) for w in (done.get("performed_writes") or []) if isinstance(w, dict) and w.get("path")]
            written_files = [governance_root / w for w in writes]
            missing = [str(f) for f in written_files if not f.is_file()]
            if not writes or missing:
                return _finish(1, f"门应答成功但记录未见落盘({ident}): writes={writes} missing={missing}")
            original = ((dry.get("data") or {}).get("original_payload") or {}) if isinstance(dry.get("data"), dict) else {}
            trace = {k: original[k] for k in ("credential_project", "target_project") if isinstance(original, dict) and original.get(k)}
            signed.append({"policy_id": ident, "agent_or_role": covers, "decision_id": payload["decision_id"], "written": writes, **trace})
    except GateError as exc:
        return _finish(1, f"门调用失败: {exc}(已签 {len(signed)} 张, 以门生记录为准; 未签的重跑本命令, 已落的 policy_id 会被门拒「already exists」)")
    report["ok"] = True
    return _finish(0)


def _gate_refusal_line(dry: dict[str, Any], ident: str, stage: str) -> str:
    """门拒一行话。AIPOS-F303A: Tier3 挑战拒因带 challenge_id / confirm_command / 带 --challenge-id 重试提示(顾问据此找 Owner 确认),
    其它拒因照原样截断。"""
    code = str(dry.get("error_code") or "")
    if code == "TIER3_CHALLENGE_REQUIRED" and dry.get("challenge_id"):
        return (
            f"门拒 {ident} {stage}: Tier3 op {dry.get('op')} 需 Owner 挑战确认 → challenge_id={dry.get('challenge_id')}; "
            f"请 Owner 执行 `{dry.get('confirm_command')}`, 确认后带 --challenge-id {dry.get('challenge_id')} 重跑"
        )
    reasons = dry.get("blocking_reasons") or dry.get("errors") or dry.get("message") or dry
    return f"门拒 {ident} {stage}: {json.dumps(reasons, ensure_ascii=False)[:800]}"


def mint_preview_via_gate(
    payloads: list[dict[str, Any]],
    *,
    governance_root: Path,
    connection_json: str | None,
    token_role: str,
    project: str | None = None,
) -> dict[str, Any]:
    """AIPOS-F303A: 受托顾问(带 owner_intent_ref)的预演也经门 —— 只走 dry_run 跳, 不 confirm、不落盘。

    门按委托核定 Tier1/2(三要素追溯); Tier3 在预演即出挑战(challenge_id / confirm_command), 顾问据此找 Owner 确认后再 --confirm。
    凭据只从 connection.json 读, 只出指纹。返回 {ok, exit_code, early, error, previews: [...], challenge: {...} | None, gate_url,
    credential_role, credential_fingerprint}; early=True 表示凭据 / 门地址未就绪(未触门)。"""
    from tools.aipos_cli.confirm_client import (
        GateAddressError,
        GateClient,
        GateError,
        resolve_gate_base_url,
        token_fingerprint,
    )
    from tools.aipos_cli.service_mode import connection_path as workspace_connection_path
    from tools.aipos_cli.two_phase_shell_factory import load_role_token

    report: dict[str, Any] = {"ok": False, "exit_code": 1, "early": False, "error": None, "previews": [], "challenge": None,
                              "gate_url": None, "credential_role": token_role, "credential_fingerprint": None}

    def _early(message: str) -> dict[str, Any]:
        report.update({"early": True, "error": message})
        return report

    conn_path = workspace_connection_path(governance_root, connection_target=Path(connection_json).expanduser() if connection_json else None)
    if not conn_path.is_file():
        return _early(f"凭据文件不存在: {conn_path}(--connection-json 指向持 {token_role} 凭据的 connection.json)")
    try:
        token = load_role_token(connection_json_path=str(conn_path), role=token_role)
    except (OSError, ValueError) as exc:
        return _early(f"读不到 {token_role} 凭据({conn_path}): {exc}")
    try:
        base_url = resolve_gate_base_url(connection_json=conn_path, require_declared=True)
    except GateAddressError as exc:
        return _early(str(exc))
    report.update({"gate_url": base_url, "credential_fingerprint": token_fingerprint(token)})
    routing = {"project": str(project).strip()} if str(project or "").strip() else {}
    try:
        client = GateClient(base_url, token)
        client.initialize()
        for payload in payloads:
            ident, _covers = grant_ident(payload)
            dry = client.call_tool("lybra_owner_decision_record_dry_run", {**payload, "workspace_root": str(governance_root), **routing})
            if not isinstance(dry, dict):
                dry = {}
            entry: dict[str, Any] = {"policy_id": ident, "ok": bool(dry.get("ok", False)), "verdict": str(dry.get("verdict") or ""),
                                    "error_code": dry.get("error_code"), "message": dry.get("message"),
                                    "blocking_reasons": dry.get("blocking_reasons") or [], "planned_writes": dry.get("planned_writes") or []}
            if dry.get("error_code") == "TIER3_CHALLENGE_REQUIRED" and dry.get("challenge_id"):
                report["challenge"] = {k: dry.get(k) for k in ("challenge_id", "confirm_command", "op", "delegation_id") if dry.get(k)}
                entry["challenge"] = report["challenge"]
            for key in ("alternative_delegation_id", "alternative_delegation_hint"):  # AIPOS-F330 件③
                if dry.get(key):
                    entry[key] = dry[key]
            report["previews"].append(entry)
    except GateError as exc:
        report["error"] = f"门调用失败: {exc}(预演未触写; 门不可达时受托顾问无法预演, 不可本地自断)"
        return report
    report["ok"] = all(p["ok"] for p in report["previews"])
    report["exit_code"] = 0 if report["ok"] else 1
    return report


#: AIPOS-F309: 项目已接入 pi 工位(project.json execution auditor / pi_executor)时 `lybra project grant sign` 缺省推导出的拉起 harness
#: (与卡 harness 枚举值 / enums.schema harness.launch 同名; 规则声明 verbs.schema lybra_project_authorization.launch_harnesses_default)。
PI_WORKSTATION_HARNESS = "pi"


def derive_sign_launch_harnesses(governance_root: Path | str, *, explicit: list[str] | None = None,
                                 manual_only: bool = False) -> tuple[list[str], bool]:
    """AIPOS-F309 件①: `lybra project grant sign` 的 launch_harnesses 缺省推导(唯一实现; extend 不经此, 保留既有值)。
    返回 (launch_harnesses, auto_derived): --manual-launch-only = [] (False); 显式 --launch-harness 非空 = 原样(False);
    两者都未给 = 读 project.json execution(唯一读取口 workspace_config.project_execution)——声明了 auditor 或 pi_executor(项目已接入
    pi 工位)且该 harness 有 launch 模板(autonomy_policy.launchable_harnesses)= ["pi"](True); 未声明 execution / 无 pi 工位 / 无模板 = [](False,
    存量行为不变)。execution 形不合 / project.json 读不出 = ValueError(ExecutionDeclarationError) / OSError 原样上抛, 调用方拒(fail-closed, 不猜)。"""
    from tools.aipos_cli.autonomy_policy import launchable_harnesses
    from tools.aipos_cli.workspace_config import project_execution

    if manual_only:
        return [], False
    if explicit:
        return list(explicit), False
    execution = project_execution(governance_root)
    if not execution or not (str(execution.get("auditor") or "").strip() or str(execution.get("pi_executor") or "").strip()):
        return [], False
    if PI_WORKSTATION_HARNESS not in launchable_harnesses():
        return [], False
    return [PI_WORKSTATION_HARNESS], True


def project_execution_launch_note(governance_root: Path | str, project: str, *, lang: str | None = None) -> str:
    """AIPOS-F312: `lybra project set-execution` 声明了 pi 工位后, 对照项目授权的拉起授权出声(只读、不触门)。
    官方向导顺序是 Step 3 先签授权(此时项目尚未声明 pi 工位 → launch_harnesses = [])、Step 9 才声明工位, 不传 --launch-harness 的
    用户要到 loop 拉起时才被拒——这里在声明工位的当下就出声: 缺 pi = 给两条精确出口(重签 sign 不传 --launch-harness = 自本声明
    自动推导 pi, AIPOS-F309; 或 extend --launch-harness pi, 命令渲染 = render_authorization_command 同一实现); 已含 = 一句确认。
    无授权 / 非 active / 读不出 = ""(调用方不附; 不猜)。文案 = config.schema owner_texts.project_grant_launch.set_execution_*
    双语: lang 给定 = 取该语言(CLI 出声点传 resolve_language(args)); 无 lang = i18n.voice 按环境取。"""
    # 分层: 本函数住 envelope_mint(F309 derive_sign_launch_harnesses 同款), autonomy_policy 不得回导入本模块——finalize 预载闭包
    # 静态扫函数体内导入, autonomy_policy → envelope_mint → board_adapter → audit_derivation → … → aipos_cli 会把整个 CLI
    # (含 TUI 可选依赖)牵进合并后预载集(AIPOS-F216 件④ 反例, 本卡实撞)
    from tools.aipos_cli.autonomy_policy import (
        authorization_id_for, envelope_authorizes_launch, load_authorization, render_authorization_command)
    from tools.aipos_cli.i18n import owner_text, pick, voice

    root = Path(governance_root)
    try:
        policy = load_authorization(root, authorization_id_for(project))
    except (OSError, ValueError):
        return ""
    if not policy or str(policy.get("status") or "").strip() != "active":
        return ""

    def say(key: str, **values: Any) -> str:
        text = owner_text("project_grant_launch", key, **values)
        return pick(text, lang) if lang else voice(text, where="project.set-execution")

    granted, _reason = envelope_authorizes_launch(policy, PI_WORKSTATION_HARNESS)
    label = f"{policy.get('authorization_id')} r{policy.get('revision')}"
    if granted:
        return say("set_execution_launch_ok", authorization=label, harness=PI_WORKSTATION_HARNESS)
    project_name = str(project or "").strip()
    command = render_authorization_command(str(policy.get("governance_root") or root), "extend",
                                           [f"--launch-harness {PI_WORKSTATION_HARNESS}",
                                            f'--decision-summary "add launch_harness {PI_WORKSTATION_HARNESS} for {project_name}"'])
    return say("set_execution_launch_missing", authorization=label, launch_harnesses=list(policy.get("launch_harnesses") or []),
               project=project_name, harness=PI_WORKSTATION_HARNESS, command=command)


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
