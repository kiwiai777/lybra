"""AIPOS-F187 件① — `lybra kickoff`: 子 agent 开工稿由产品生成。

一句话: 顾问派执行 / 审计子 agent 时不再手写开工稿, `lybra kickoff --task-id <卡>` 给出一份自足开工稿(顾问可在其后追加本卡特别说明)。

开工稿只给本卡实值, 不重复章程的职责与红线、也不重复卡面(AIPOS-F335)。骨架与句子只在 verbs.schema lybra_kickoff(layout / texts / refusals),
值全部取自既有单源: 卡面与开工面 next_resolver.card_workstation_view, 可开工判据 kickoff_refusal, 章程命令 charter_render.charter_pull_command,
全量命令与时限 charter_render.runall_context(措辞按卡 harness 的单次工具时限 harness_tool_timeout), 长命令 run_long.charter_commands,
基线 post_merge_regression.audit_baseline, 位置 file_layout。工位 `/go` 提示附带的验证 / 证据行 = station_lines, 与开工稿同一组句子。
只读: 不写文件、不连门、不起进程。
"""
from __future__ import annotations

import re
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any

KICKOFF_VERB = "lybra_kickoff"
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
TEXT_KEYS = ("runall_absent", "runall_absent_timeout", "lane_paths_absent", "repo_line_multi", "repo_line_single",
             "scratch_source_declared", "scratch_source_default", "work_dirs_standard", "work_dirs_single", "host_hint_alias",
             "host_hint_undeclared", "baseline_state_recorded", "baseline_state_pending", "baseline_state_self_run_required",
             "baseline_state_unavailable", "runall_timing_sync", "runall_timing_run_long",
             "runall_timing_undeclared", "runall_timeout_derived", "writable_worktree", "writable_report")
STATION_LAYOUT = "station"
REFUSAL_KEYS = ("KICKOFF_ROLE_MISMATCH", "KICKOFF_INSTANCE_MISSING", "KICKOFF_NOT_STARTABLE", "KICKOFF_CHARTER_REFUSED",
                "KICKOFF_WORKTREE_UNRESOLVED", "KICKOFF_REPORT_UNRESOLVED", "KICKOFF_SCRATCH_IN_GOVERNANCE",
                "KICKOFF_VALIDATION_ROOT_UNRESOLVED", "KICKOFF_HARNESS_UNRESOLVED", "KICKOFF_HARNESS_MISMATCH", "KICKOFF_EXECUTOR_DIVISION")


class KickoffRefused(ValueError):
    """开工稿拒(code ∈ verbs.schema lybra_kickoff.refusals; message = 拒因原文与出口)。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _contract_roles(contract: dict[str, Any]) -> tuple[str, ...]:
    """角色集 = 声明参数 role 的值域(AIPOS-F214 件④: $enum kickoff_role 引用 enums.schema, 经 schema_loader.resolve_field_enum 唯一解析;
    不在代码里另列角色元组)。缺 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, resolve_field_enum

    param = (((contract.get("parameters") or {}).get("properties") or {}).get("role")) or {}
    roles = tuple(resolve_field_enum(param, code_repo_schema_root()) or ()) if isinstance(param, dict) else ()
    if not roles:
        raise SchemaLoadError(f"verbs.schema.json verbs.{KICKOFF_VERB}.parameters.properties.role 值域未声明($enum kickoff_role)")
    return roles


def kickoff_roles() -> tuple[str, ...]:
    """AIPOS-F214 件④: 开工稿角色值域唯一读取口(CLI `lybra kickoff --role` choices 与开工稿判角色同读; 声明 enums.schema kickoff_role)。"""
    return _contract_roles(kickoff_contract())


def kickoff_contract() -> dict[str, Any]:
    """verbs.schema lybra_kickoff 唯一读取口(layout / texts / refusals / role_labels)。缺键 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    contract = (load_schema("verbs", code_repo_schema_root()).get("verbs") or {}).get(KICKOFF_VERB)
    if not isinstance(contract, dict):
        raise SchemaLoadError(f"verbs.schema.json verbs.{KICKOFF_VERB} 未声明")
    roles = _contract_roles(contract)
    layout, texts = contract.get("layout") or {}, contract.get("texts") or {}
    refusals, labels = contract.get("refusals") or {}, contract.get("role_labels") or {}
    layouts = (*roles, STATION_LAYOUT)
    problems = [f"layout.{r}" for r in layouts if not isinstance(layout.get(r), list) or not layout[r]]
    problems += [f"texts.{k}" for k in TEXT_KEYS if not isinstance(texts.get(k), str)]
    problems += [f"texts.{k}" for r in layouts for k in (layout.get(r) or []) if k and not isinstance(texts.get(k), str)]
    problems += [f"refusals.{k}" for k in REFUSAL_KEYS if not isinstance(refusals.get(k), str)]
    problems += [f"role_labels.{r}" for r in roles if not isinstance(labels.get(r), str)]
    if problems:
        raise SchemaLoadError(f"verbs.schema.json verbs.{KICKOFF_VERB} 未声明齐: {sorted(set(problems))}")
    return contract


def harness_tool_timeout(harness: str) -> int | None:
    """AIPOS-F189 件②(gap #191): harness 单次工具调用时限(秒)= enums.schema harness.values[<harness>].tool_timeout_seconds(唯一读取口)。
    未声明 = None(开工稿不写具体秒数, 只教 run-long); harness 不在值域 / 值非正整数 = 声明错误(SchemaLoadError, fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = (load_schema("enums", code_repo_schema_root()).get("enums") or {}).get("harness")
    values = decl.get("values") if isinstance(decl, dict) else None
    if not isinstance(values, list):
        raise SchemaLoadError("enums.schema.json enums.harness.values 未声明")
    item = next((v for v in values if isinstance(v, dict) and str(v.get("value")) == harness), None)
    if item is None:
        raise SchemaLoadError(f"卡面 harness {harness!r} 不在 enums.schema harness 值域 {[v.get('value') for v in values if isinstance(v, dict)]}")
    if "tool_timeout_seconds" not in item:
        return None
    value = item["tool_timeout_seconds"]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SchemaLoadError(f"enums.schema.json harness.{harness}.tool_timeout_seconds={value!r} 须为正整数(秒)")
    return value


def runall_timing(texts: dict[str, Any], harness: str, timeout_seconds: int, runall_timeout: str) -> tuple[str, str]:
    """全量时限句(措辞读 texts.runall_timing_<态>)。返回 (态, 句子): 卡 harness 的单次工具时限放得下全量时限 = sync; 放不下 = run_long;
    未声明 = undeclared。态判据唯一在此。"""
    tool_timeout = harness_tool_timeout(harness)
    if tool_timeout is None:
        state = "undeclared"
    else:
        state = "sync" if int(timeout_seconds) <= tool_timeout else "run_long"
    return state, str(texts[f"runall_timing_{state}"]).format(harness=harness, tool_timeout=tool_timeout, runall_timeout=runall_timeout)


def read_discipline_rule(contract: dict[str, Any] | None = None) -> str:
    """AIPOS-F240 件③: 大文件读法纪律唯一渲染(声明 verbs.schema lybra_kickoff.read_discipline: text 占位 {threshold_chars})。loop 运行中
    上下文超限续接指令 / 新会话摘要同读。
    缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    decl = (contract or kickoff_contract()).get("read_discipline")
    threshold = decl.get("threshold_chars") if isinstance(decl, dict) else None
    if (not isinstance(decl, dict) or not isinstance(decl.get("text"), str) or "{threshold_chars}" not in decl["text"]
            or isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0):
        raise SchemaLoadError(f"verbs.schema.json verbs.{KICKOFF_VERB}.read_discipline 未声明齐(text 含 {{threshold_chars}}, threshold_chars 为正整数; AIPOS-F240)")
    return str(decl["text"]).format(threshold_chars=threshold)


def _refuse(contract: dict[str, Any], refusal_code: str, **values: Any) -> KickoffRefused:
    return KickoffRefused(refusal_code, str(contract["refusals"][refusal_code]).format(**values))


def scratch_dir(governance_root: Path, project: str, task_id: str, contract: dict[str, Any] | None = None) -> tuple[Path, str]:
    """这张卡的草稿目录(AIPOS-F334: 唯一推导 file_layout.work_dir)。
    返回 (目录, 来源说明)。落在治理根内 = KickoffRefused(KICKOFF_SCRATCH_IN_GOVERNANCE)——草稿永不落治理根。"""
    from tools.aipos_cli.file_layout import follows_standard, legacy_scratch_root, work_dir

    contract = contract or kickoff_contract()
    texts = contract["texts"]
    gov = Path(governance_root).expanduser().resolve()
    directory = work_dir(gov, task_id, "scratch")
    if follows_standard(gov, task_id) or legacy_scratch_root(gov)[1]:
        source = str(texts["scratch_source_declared"])
    else:
        source = f"{texts['scratch_source_default']} {tempfile.gettempdir()}"
    resolved = directory.resolve()
    if resolved == gov or gov in resolved.parents:
        raise _refuse(contract, "KICKOFF_SCRATCH_IN_GOVERNANCE", scratch_dir=directory, governance_root=gov, project=project)
    return directory, source


def card_scratch_dir(governance_root: Path, task_id: str, kind: str = "scratch") -> Path:
    """本项目这张卡的草稿目录(AIPOS-F331: 工作树日志移出 / 认领建目录 / 工位开工提示与 `lybra kickoff` 同一推导 scratch_dir);
    kind = 其他工作目录(AIPOS-F334: 日志 work_logs / 构建 build; 旧卡同一个目录)。"""
    from tools.aipos_cli.file_layout import work_dir
    from tools.aipos_cli.workspace_config import read_project_json

    gov = Path(governance_root)
    project = str(read_project_json(gov).get("project") or "").strip()
    if not project:
        raise ValueError(f"{gov}/project.json 缺 project 字段")
    scratch = scratch_dir(gov, project, task_id)[0]
    return scratch if kind == "scratch" else work_dir(gov, task_id, kind)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise ValueError(f"git {' '.join(args)} 失败: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def _repo_name(governance_root: Path, code_repo: Path) -> str | None:
    """卡仓在 project.json repos.items 中的仓名; 单仓项目(无 repos 段)= None。"""
    from tools.aipos_cli.workspace_config import project_repos

    repos = project_repos(governance_root)
    if not repos["declared"]:
        return None
    for name, path in repos["items"].items():
        if Path(path).resolve() == Path(code_repo).resolve():
            return str(name)
    return None


def _render(contract: dict[str, Any], role: str, values: dict[str, Any]) -> str:
    """按 layout 逐行渲染: 占位值 None = 该行省略(本卡不适用); 占位未知 / 值非串 = KickoffRenderError(fail-closed)。"""
    from tools.aipos_cli.next_resolver import KickoffRenderError

    lines: list[str] = []
    for key in contract["layout"][role]:
        if not key:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        template = str(contract["texts"][key])
        names = _PLACEHOLDER_RE.findall(template)
        unknown = [n for n in names if n not in values]
        if unknown:
            raise KickoffRenderError(f"verbs.schema lybra_kickoff.texts.{key} 占位 {unknown} 未知")
        if any(values[n] is None for n in names):
            continue
        bad = [n for n in names if not isinstance(values[n], str)]
        if bad:
            raise KickoffRenderError(f"lybra_kickoff.texts.{key} 占位 {bad} 值非串")
        lines.append(_PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template))
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def baseline_state(governance_root: Path, code_repo: Path, contract: dict[str, Any], base: str) -> dict[str, str]:
    """AIPOS-F188 件②: 开工稿验证节的 main 侧基线——命令(audit_baseline_command)与开工稿生成时的现状一行(三态, 唯一判定
    post_merge_regression.audit_baseline, 本函数不另写判据)。sha = 卡仓基线分支当前 HEAD(resolve_audit_sha 同一解析)。
    查询失败 = baseline_state_unavailable 措辞写明原文(不吞, 不猜成已记录)。返回 {baseline_command, baseline_sha, baseline_state, status}。"""
    from tools.aipos_cli import post_merge_regression as pmr
    from tools.schema_loader import SchemaLoadError

    from tools.aipos_cli.charter_render import CHARTER_LANG

    texts = contract["texts"]
    labels = pmr.baseline_state_labels()  # AIPOS-F212 件④: 三态标签唯一声明(措辞模板只引 {label})
    from tools.aipos_cli.next_resolver import card_base_branch
    command = pmr.audit_baseline_command(governance_root, code_repo)
    try:
        sha, _source = pmr.resolve_audit_sha(governance_root, base, code_repo)
        if base != card_base_branch():
            command = pmr.audit_baseline_command(governance_root, code_repo, sha=sha)
        result = pmr.audit_baseline(governance_root, sha, code_repo, lang=CHARTER_LANG)
    except (ValueError, OSError, SchemaLoadError) as exc:
        return {"baseline_command": command, "baseline_sha": "(不可解析)", "status": "unavailable",
                "baseline_state": str(texts["baseline_state_unavailable"]).format(
                    error=exc, base=base, label_self_run_required=labels[pmr.AUDIT_BASELINE_SELF_RUN])}
    status = str(result["status"])
    if status == pmr.AUDIT_BASELINE_RECORDED:
        line = str(texts["baseline_state_recorded"]).format(ref=result.get("ref"), failure_count=len(result.get("failures") or []), base=base,
                                                            label=labels[status])
    elif status == pmr.AUDIT_BASELINE_PENDING:
        pending = result.get("pending") or {}
        line = str(texts["baseline_state_pending"]).format(
            task_id=pending.get("task_id"), started_at=pending.get("started_at") or "(未记)", deadline=pending.get("deadline") or "(不可推算)",
            timeout_seconds=pending.get("timeout_seconds") or "(未记)", base=base, label=labels[status])
    elif status == pmr.AUDIT_BASELINE_PARTIAL:  # AIPOS-F355
        line = str(texts["baseline_state_partial"]).format(label=labels[status], covered=len(result["covered"]), missing=len(result["missing"]))
    else:
        from tools.aipos_cli.evidence_reuse import text

        next_step = text("baseline.next_no_entry" if result.get("no_entry") else "baseline.next_self_run", CHARTER_LANG)
        line = str(texts["baseline_state_self_run_required"]).format(reason="; ".join(result.get("reasons") or []), next_step=next_step,
                                                                     label=labels[pmr.AUDIT_BASELINE_SELF_RUN])
    return {"baseline_command": command, "baseline_sha": sha, "baseline_state": line, "status": status}


def _station_values(gov: Path, task_id: str, fm: dict[str, Any], *, role: str, harness: str | None, code_repo: Path | None,
                    worktree: Path | None, base: str, report_path: Path, reviewed_card: Path | None, contract: dict[str, Any],
                    lang: str | None = None) -> dict[str, Any]:
    """两种开工面(`lybra kickoff` 与工位 `/go`)共用的本卡实值: 验证命令 / 时限 / 基线命令 / 证据与日志位置 / 编号要求。
    没有卡工作树(不跑产品仓测试)的卡, 全量 / 基线 / 棘轮 / 残留进程各行为 None(省略)。"""
    from tools.aipos_cli.card_requirements import kickoff_rule
    from tools.aipos_cli.charter_render import CHARTER_LANG, runall_context
    from tools.aipos_cli.file_layout import locate, work_dir
    from tools.aipos_cli.governance_guardrails import slot_code_rule_text
    from tools.aipos_cli.run_long import charter_commands
    from tools.aipos_cli.scratch_lifecycle import content_declaration
    from tools.aipos_cli.validation_common import report_write_last_rule

    texts = contract["texts"]
    long_cmds = charter_commands(gov, task_id=task_id, cwd=str(worktree if worktree is not None else gov))
    values: dict[str, Any] = {
        "base": base, "runall_command": None, "runall_timing": None, "baseline_command": None, "baseline_state": None, "ratchet": None,
        "residual_pattern": None, "evidence_lines": None, "once_line": None, "run_long_start": long_cmds["run_long_start"], "run_long_wait": long_cmds["run_long_wait"],
        "report_write_last_rule": report_write_last_rule(report_path.name),
        "requirement_rule": kickoff_rule(gov, task_id, fm, role=role, reviewed_card=reviewed_card, lang=lang),
        "evidence_dir": str(locate(gov, "evidence", task_id)), "card_logs_dir": str(locate(gov, "logs", task_id)),
        "scratch_evidence_dir": str(work_dir(gov, task_id) / content_declaration()["evidence_dir"]),  # AIPOS-F346: 与到期草稿清理的认法同一处声明
        "report_code_rule": slot_code_rule_text(f"`{report_path.parent}/`"), "_timing_state": "absent", "_test_contract": {}, "_baseline_status": None,
    }
    if worktree is None or code_repo is None:
        return values
    runall = runall_context(gov, code_repo)
    test_contract = runall["test_contract"]
    timing_state, timing = "absent", str(texts["runall_absent_timeout"])
    if runall["runall"] and harness:
        # AIPOS-F237 件②: 全量时限 = post_merge_regression.full_run_timeout(唯一推导; loop 等交回上限 / 合并后回归同读)
        from tools.aipos_cli.post_merge_regression import full_run_timeout

        full = full_run_timeout(gov, code_repo)
        limit = (str(texts["runall_timeout_derived"]).format(seconds=full["timeout_seconds"])
                 if full["derived"] else runall["runall_timeout_seconds"])
        timing_state, timing = runall_timing(texts, harness, int(full["timeout_seconds"]), limit)
    baseline = baseline_state(gov, code_repo, contract, base)  # AIPOS-F188 件②
    evidence, instead = _evidence_values(gov, task_id, fm, role=role, code_repo=Path(code_repo), worktree=worktree, base=base,
                                         contract=test_contract, lang=CHARTER_LANG)  # 开工稿正文同章程, 只有中文
    runall_command = runall["runall_command"] if runall["runall"] else str(texts["runall_absent"])
    if instead:  # AIPOS-F355: 全量已有可引用的结果, 或本仓按业务分入口
        runall_command, timing = instead
    values.update({
        **evidence, "runall_command": runall_command, "runall_timing": timing,
        "baseline_command": baseline["baseline_command"], "baseline_state": baseline["baseline_state"], "_baseline_status": baseline["status"],
        "ratchet": test_contract.get("ratchet") or None, "residual_pattern": test_contract.get("residual_processes") or None,
        "_timing_state": timing_state, "_test_contract": test_contract,
    })
    return values


def _evidence_values(gov: Path, task_id: str, fm: dict[str, Any], *, role: str, code_repo: Path, worktree: Path, base: str,
                     contract: dict[str, Any], lang: str | None) -> tuple[dict[str, str], tuple[str, str] | None]:
    """AIPOS-F355: 开工材料里关于已有证据的几句(判断与文字唯一在 evidence_reuse): 审计 = 可引用 / 不能引用 / 缺口清单, 执行 = 跑一次就够的规矩。
    返回 (各句, 全量那一行的替换内容 | None = 照常给命令和时限): 已有可引用的结果, 或按业务分的入口。"""
    from tools.aipos_cli import evidence_reuse as er
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id
    from tools.aipos_cli.auto_check import returned_change
    from tools.aipos_cli.risk_tier import risk_tier_order
    from tools.aipos_cli.workspace_config import test_entries
    from tools.schema_loader import SchemaLoadError

    command = er.query_command(gov, task_id)
    scoped = er.scoped_entries_text(test_entries(contract), lang) if contract["scopes"] else None
    if role != "auditor":
        return {"once_line": er.text("once", lang, command=command)}, scoped
    reviewed = audit_card_reviewed_id(task_id, fm)
    try:
        view = er.card_view(gov, code_repo, contract, tip=_git(worktree, "rev-parse", "HEAD"), base=base, task_ids=[reviewed, task_id], cwd=worktree)
    except (ValueError, OSError, SchemaLoadError, subprocess.SubprocessError) as exc:  # 读不出 = 按没有证据处理并说明
        return {"evidence_lines": er.text("unreadable", lang, detail=str(exc)[:200])}, scoped
    judged = returned_change(gov, reviewed, _reviewed_frontmatter(gov, reviewed))
    lines = er.view_lines(view, lang, how=True, high=judged is None or judged[0]["tier"] == risk_tier_order()[-1], command=command)
    done = [e["evidence"]["evidence_id"] for e in view["entries"] if e["evidence"]]
    if view["entries"] and len(done) == len(view["entries"]):
        scoped = er.text("full_done", lang, evidence_ids=", ".join(done)), er.text("full_done_note", lang)
    return {"evidence_lines": "\n".join(lines)}, scoped


def _reviewed_frontmatter(gov: Path, reviewed: str) -> dict[str, Any]:
    from tools.aipos_cli.run_long import _card_frontmatter

    return _card_frontmatter(gov, reviewed)


def station_lines(governance_root: str | Path, card: dict[str, Any]) -> list[str]:
    """AIPOS-F335: 工位 `/go` 开工提示附带的本卡实值行(card = 选中的 my-tasks 卡视图; 句子与开工稿同一组 texts, 布局 layout.station)。"""
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.next_resolver import card_base_branch, card_worktree_location
    from tools.aipos_cli.task_loader import find_task_card

    gov, task_id = Path(governance_root).expanduser().resolve(), str(card["task_id"])
    fm, _body = require_frontmatter(Path(gov, str(card["card_path"])))
    role = "auditor" if is_audit_card(task_id, fm) else "executor"
    reviewed = audit_card_reviewed_id(task_id, fm) if role == "auditor" else ""
    worktree = Path(card["worktree_path"]) if card.get("worktree_required") is not False and card.get("worktree_path") else None
    contract = kickoff_contract()
    values = _station_values(gov, task_id, fm, role=role, harness=card.get("harness"), worktree=worktree,
                             base=str((card.get("delivery_subject") or {}).get("base") or card_base_branch()),
                             code_repo=card_worktree_location(gov, task_id, fm)[0] if worktree is not None else None,
                             report_path=Path(str(card["report_path"])), reviewed_card=find_task_card(gov, reviewed)[0] if reviewed else None,
                             contract=contract)
    return _render(contract, STATION_LAYOUT, values).splitlines()


def render_kickoff_brief(governance_root: str | Path, task_id: str, *, role: str | None = None, lang: str | None = None) -> dict[str, Any]:
    """一张已认领卡的子 agent 开工稿(唯一实现)。返回 {ok, task_id, role, instance, text, values}。
    AIPOS-F276 件③: lang = 用户语言(CLI 传 i18n.resolve_language 结果; 缺省 = 同一解析的无参档: LYBRA_LANG > home 配置 > locale.default),
    头行后渲染「用户语言」一行(i18n.user_language_line)。
    拒 = KickoffRefused(code, 原文); 声明 / 治理根坏 = SchemaLoadError / ValueError / OSError 上抛(fail-closed)。"""
    from tools.aipos_cli.audit_derivation import audit_card_reviewed_id, is_audit_card
    from tools.aipos_cli.charter_render import CharterRefused, charter_pull_command, instance_charter
    from tools.aipos_cli.file_layout import work_dir
    from tools.aipos_cli.claim_identity import effective_claim_identity
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.i18n import resolve_language, user_language_line
    from tools.aipos_cli.next_resolver import (
        card_base_branch, card_branch_name, card_workstation_view, kickoff_refusal, render_report_field_lines, report_refusal_clause,
    )
    from tools.aipos_cli.task_loader import find_task_card
    from tools.aipos_cli.workspace_config import read_project_json

    contract = kickoff_contract()
    texts = contract["texts"]
    gov = Path(governance_root).expanduser().resolve()
    project = str(read_project_json(gov).get("project") or "").strip()
    if not project:
        raise ValueError(f"{gov}/project.json 缺 project 字段")
    task_id = str(task_id or "").strip()
    card_path, state = find_task_card(gov, task_id)
    fm: dict[str, Any] = {}
    if card_path is not None:
        fm, _body = require_frontmatter(card_path)
        fm = {**fm, "task_id": str(fm.get("task_id") or task_id)}
    card_role = "auditor" if is_audit_card(task_id, fm) else "executor"
    labels = contract["role_labels"]
    if role and role != card_role:
        raise _refuse(contract, "KICKOFF_ROLE_MISMATCH", task_id=task_id, card_role_label=labels[card_role], role=role, card_role=card_role)
    # AIPOS-F308: 开工稿实例 = 有效认领身份单源(本轮补正 > 本轮 claim 记录 > 卡面 claimed_by / agent_instance / assigned_to)
    instance = str(effective_claim_identity(gov, task_id, fm, allow_card_fallback=True)["instance"] or "").strip() if card_path is not None else ""
    if card_path is not None and not instance:
        raise _refuse(contract, "KICKOFF_INSTANCE_MISSING", task_id=task_id)
    refusal = kickoff_refusal(gov, task_id, instance, queue_state=state, card_frontmatter=fm)
    if refusal:
        raise _refuse(contract, "KICKOFF_NOT_STARTABLE", task_id=task_id, code=refusal["code"], reason=refusal["reason"])
    # AIPOS-F256 件②: 开工稿 = 子 agent 开工稿——执行方(认领实例; 判不出 = 子 agent 类)不在该模式 accepts 内(子 agent 接非代码卡)= 拒出稿,
    # 出口原文同起草 / 认领 / 交回(唯一判定 execution_division.division_refusal)
    from tools.aipos_cli.execution_division import capability_line, division_refusal
    from tools.aipos_cli.workspace_config import EXECUTION_MODE_SUBAGENT

    division = division_refusal(gov, fm, stage="kickoff", actor=instance, fallback_class=EXECUTION_MODE_SUBAGENT)
    if division is not None:
        raise _refuse(contract, "KICKOFF_EXECUTOR_DIVISION", task_id=task_id, code=division["code"], reason=division["message"])
    view = card_workstation_view(gov, task_id, fm)
    # AIPOS-F212 件①: 验证根节 / 卡 harness 不可得 = 与 /go 同码拒(开工稿给出口, 不抛异常; /go 同判不入选)。先于章程判:
    # 验证根声明形坏时章程通用段同样读不出, 拒因以开工面为准(两面同码同原文)
    vr_refusal = view.get("validation_root_refusal") or {}
    if vr_refusal:
        raise _refuse(contract, "KICKOFF_VALIDATION_ROOT_UNRESOLVED", task_id=task_id, code=vr_refusal.get("code"), reason=vr_refusal.get("reason"))
    harness_refusal = view.get("harness_refusal") or {}
    if harness_refusal:  # 时限句按卡 harness 产出, harness 不可推导 = 拒(原文含出口), 不猜
        raise _refuse(contract, "KICKOFF_HARNESS_UNRESOLVED", task_id=task_id, code=harness_refusal.get("code"), reason=harness_refusal.get("reason"))
    mismatch = view.get("harness_mismatch") or {}
    if mismatch:  # AIPOS-F235 件③: 卡面 harness ≠ 派发顾问现登记 = 时限句 / 派发说明会错, 拒并给受限 amend 出口原文
        raise _refuse(contract, "KICKOFF_HARNESS_MISMATCH", reason=mismatch["reason"], amend_command=mismatch["amend_command"])
    try:
        charter = instance_charter(gov, role_class=card_role, instance=instance)
    except CharterRefused as exc:
        raise _refuse(contract, "KICKOFF_CHARTER_REFUSED", instance=instance, reason=str(exc)) from exc

    report_refusal = view.get("report_refusal") or {}
    if not view.get("report_path") or report_refusal:
        raise _refuse(contract, "KICKOFF_REPORT_UNRESOLVED", task_id=task_id, code=report_refusal.get("code") or "REPORT_LOCATION_UNDECLARED",
                      reason=report_refusal.get("reason") or "")
    worktree_refusal = view.get("worktree_refusal") or {}
    needs_worktree = view.get("worktree_required") is not False
    if needs_worktree and (worktree_refusal or not view.get("worktree_exists")):
        raise _refuse(contract, "KICKOFF_WORKTREE_UNRESOLVED", task_id=task_id, code=worktree_refusal.get("code") or "WORKTREE_NOT_CREATED",
                      reason=worktree_refusal.get("reason") or "")

    reviewed = audit_card_reviewed_id(task_id, fm) if card_role == "auditor" else ""
    base = (view.get("delivery_subject") or {}).get("base") or card_base_branch()
    worktree = Path(view["worktree_path"]) if needs_worktree else None
    code_repo = branch = base_sha = tip = repo_line = None
    if worktree is not None:
        from tools.aipos_cli.next_resolver import card_worktree_location

        code_repo, _tree = card_worktree_location(gov, task_id, fm)
        branch = card_branch_name(reviewed or task_id)
        try:
            tip = _git(worktree, "rev-parse", "HEAD")
            base_sha = _git(Path(code_repo), "merge-base", base, tip)
        except ValueError as exc:
            raise _refuse(contract, "KICKOFF_WORKTREE_UNRESOLVED", task_id=task_id, code="WORKTREE_GIT_UNREADABLE", reason=str(exc)) from exc
        name = _repo_name(gov, Path(code_repo))
        repo_line = (texts["repo_line_multi"].format(repo_name=name, code_repo=code_repo) if name
                     else texts["repo_line_single"].format(code_repo=code_repo))
    reviewed_card = find_task_card(gov, reviewed)[0] if reviewed else None
    lane_fm = fm
    if reviewed_card is not None and not isinstance(fm.get("lane"), dict):
        lane_fm, _rbody = require_frontmatter(reviewed_card)  # 审计卡无车道 = 被审卡车道(审计看的改动面)
    lane = lane_fm.get("lane") if isinstance(lane_fm.get("lane"), dict) else {}
    lane_paths = [str(p) for p in (lane.get("paths") or []) if str(p).strip()]

    # 会话所在机 ≠ 治理根所在机 = 章程拉取式 + remote_note(charter_render.charter_pull_command 唯一拼装)
    gate_host = socket.gethostname()
    session_host = str(charter.get("session_host") or "").strip()
    remote = bool(session_host) and session_host != gate_host
    pull = charter_pull_command(gov, instance=instance, role_class=card_role)
    if pull["host_declared"]:
        host_hint = texts["host_hint_alias"].format(alias=pull["host"])
    else:
        host_hint = texts["host_hint_undeclared"].format(hint=pull["host_hint"].lstrip("; "))

    scratch, scratch_source = scratch_dir(gov, project, task_id, contract)
    # AIPOS-F334: 本卡全部可写位置由唯一推导给出(旧卡草稿 / 日志 / 构建同一个目录)
    logs, build = work_dir(gov, task_id, "work_logs"), work_dir(gov, task_id, "build")
    work_dirs = str(texts["work_dirs_single" if logs == scratch else "work_dirs_standard"]).format(
        scratch_dir=scratch, work_logs_dir=logs, build_dir=build)
    report_path = Path(str(view["report_path"]))
    # AIPOS-F189 件②: 全量时限句按本卡 harness 的单次工具时限(审计卡 = 审计卡的 harness; 同 loop 拉起判据 card_harness)
    # AIPOS-F212 件①: harness 与验证根节一律取开工面 card_workstation_view(与工位 /go 同读, 拒因同码), 不在此重算
    harness = view.get("harness")
    validation_lines = list(view.get("validation_root_lines") or [])
    evidence_lines = _candidate_evidence_lines(gov, task_id=task_id, fm=fm, instance=instance, reviewed=reviewed,
                                               reviewed_card=reviewed_card) if card_role == "auditor" else []
    lang = lang or resolve_language()
    station = _station_values(gov, task_id, fm, role=card_role, harness=harness, code_repo=Path(code_repo) if code_repo else None,
                              worktree=worktree, base=base, report_path=report_path, reviewed_card=reviewed_card, contract=contract, lang=lang)
    writable = [str(texts["writable_report"]).format(report_dir=report_path.parent), work_dirs]
    if worktree is not None and card_role == "executor":
        writable.insert(0, str(texts["writable_worktree"]))
    timing_state, test_contract, baseline_status = station.pop("_timing_state"), station.pop("_test_contract"), station.pop("_baseline_status")
    values: dict[str, Any] = {
        **station,
        "project": project, "task_id": task_id, "title": str(fm.get("title") or task_id), "instance": instance,
        "role_label": labels[card_role], "reviewed_task_id": reviewed or None,
        "charter_command": pull["command"] if remote else pull["local_command"],
        "card_path": str(card_path), "reviewed_card_path": str(reviewed_card) if reviewed_card else None,
        "worktree_path": str(worktree) if worktree is not None else None,
        "no_worktree_reason": None if worktree is not None else str(worktree_refusal.get("reason") or ""),
        "branch": branch, "base": base, "base_sha": base_sha, "tip": tip,
        "code_repo": str(code_repo) if code_repo else None, "repo_line": repo_line,
        "lane_paths": ", ".join(f"`{p}`" for p in lane_paths) if lane_paths else str(texts["lane_paths_absent"]),
        "carried_line": view.get("carried_line"),
        "session_host": session_host if remote else None, "gate_host": gate_host, "host_hint": host_hint,
        "validation_root_lines": "\n".join(validation_lines) if validation_lines else None,
        "runtime_evidence_lines": "\n".join(evidence_lines) if evidence_lines else None,  # AIPOS-F199 件②: 验证卡审计证据步骤
        "writable": "、".join(writable),
        "scratch_dir": str(scratch), "work_dirs": work_dirs, "harness": harness,
        "report_path": str(report_path),
        "refusal_clause": report_refusal_clause(),  # AIPOS-F215 件③: 拒收条款唯一声明(与 /go 开工提示、章程同读)
        "report_field_lines": "\n".join(f"  {line}" for line in render_report_field_lines(view.get("report_required_frontmatter"))),
        # AIPOS-F276 件③: 用户语言行(声明 config.schema language.texts.user_language_line; 语言 = i18n.resolve_language 唯一解析)
        "user_language_line": user_language_line(lang),
        # AIPOS-F284: 能力例外卡 = 所需主机能力 + 「在图形会话终端内执行, 不经 ssh」一行(按用户语言; 不适用 = None 省略)
        "capability_line": capability_line(gov, fm, kind="kickoff_line", instance=instance, lang=lang)
        if card_role == "executor" else None,
    }
    text = _render(contract, card_role, values)
    return {"ok": True, "task_id": task_id, "role": card_role, "instance": instance, "text": text,
            "values": {k: v for k, v in values.items() if v is not None},
            "sources": {"charter": charter["distribution_id"], "ratchet": test_contract.get("ratchet_source"),
                        "residual_processes": test_contract.get("residual_processes_source"), "scratch": scratch_source,
                        "remote": remote, "baseline_status": baseline_status, "runall_timing": timing_state}}


def _candidate_evidence_lines(gov: Path, *, task_id: str, fm: dict[str, Any], instance: str, reviewed: str,
                              reviewed_card: Path | None) -> list[str]:
    """AIPOS-F199 件②: 审计开工稿「验证卡运行证据步骤」(被审卡交付主体为固定候选且声明 audit_runtime_evidence.required; 派审注入同一渲染
    artifact_ingest.render_candidate_evidence_steps)。不适用 = []。声明 / 候选不合 = 拒因一行(开工照常, 裁决入口同判据 fail-closed)。"""
    from tools.aipos_cli.artifact_ingest import (
        RuntimeEvidenceDeclarationError, render_candidate_evidence_steps, runtime_evidence_requirement,
    )
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.next_resolver import CandidateSubjectError, card_candidate_subject

    if not reviewed or reviewed_card is None:
        return []
    reviewed_fm, _body = require_frontmatter(reviewed_card)
    try:
        if card_candidate_subject(reviewed_fm) is None:
            return []
        requirement = runtime_evidence_requirement(fm, reviewed_fm)
        if requirement is None:
            return []
        return render_candidate_evidence_steps(gov, audit_task_id=task_id, audit_instance=instance, reviewed_task_id=reviewed,
                                               reviewed_fm=reviewed_fm, requirement=requirement)
    except (CandidateSubjectError, RuntimeEvidenceDeclarationError) as exc:
        return [f"### 验证卡运行证据步骤: 渲染不出({exc}); 由你自选等效命令在自己的验证根 run 核验"]


def run_kickoff_cli(args: Any) -> int:
    """`lybra kickoff` 薄壳: stdout 只出开工稿(或 --json); 拒因走 stderr; 退出码读 verbs.schema lybra_kickoff.exit_codes。"""
    import json
    import sys

    from tools.aipos_cli.aipos_cli import _find_repo_root_for_args
    from tools.aipos_cli.i18n import resolve_language
    from tools.aipos_cli.next_resolver import KickoffRenderError
    from tools.aipos_cli.verb_contract import declared_exit_code
    from tools.schema_loader import SchemaLoadError

    try:
        gov = Path(_find_repo_root_for_args(args))
        result = render_kickoff_brief(gov, str(args.task_id), role=getattr(args, "role", None), lang=resolve_language(args))
    except KickoffRefused as exc:
        print(f"lybra kickoff: 拒({exc.code}): {exc.message}", file=sys.stderr)
        return declared_exit_code(KICKOFF_VERB, "refused")
    except (FileNotFoundError, SchemaLoadError, KickoffRenderError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"lybra kickoff: {type(exc).__name__}: {exc}", file=sys.stderr)
        return declared_exit_code(KICKOFF_VERB, "unreadable")
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(result["text"])
    return declared_exit_code(KICKOFF_VERB, "ok")


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
