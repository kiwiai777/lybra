"""AIPOS-F333: 项目只因项目自己的问题停下(拒收码归类 / 审计判定只看项目 / 等效命令 / 环境自动重试 / 红线反向)。

靶场全部复用既有夹具(gov_root != product_repo, 临时 HOME, 进程内门; 不碰真门 / 真治理根 / 真 pi)。真实案例已脱敏:
A = 候选验证卡裁决 FAIL 但报告写明候选无缺陷(manifest 哈希 / 空目录 / 日志等材料不齐); B = 卡面命令少两个环境变量、目标主机暂时连不上;
C = 配置卡交付小程序、交回报告缺机械报告头。
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
import test_aipos_f90_loop_one_stage as f90  # noqa: E402
import test_aipos_f162_runtime_evidence_supplementary_audit as f162  # noqa: E402
import test_aipos_f218_candidate_rework_recovery as f218  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import AUDITOR, _fm, _git, _write, strict_gate  # noqa: E402
from test_aipos_f90_loop_one_stage import AUDIT, TASK, rig  # noqa: E402,F401
from test_aipos_f196_validation_to_pi import vrig as vrig196  # noqa: E402,F401
from test_aipos_f218_candidate_rework_recovery import VAL, vrig  # noqa: E402,F401
from tools.aipos_cli import gate_policy as gp  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.artifact_ingest import validate_task_artifact  # noqa: E402
from tools.aipos_cli.board_adapter import runtime_evidence_check  # noqa: E402

CLI = REPO_ROOT / "tools" / "aipos_cli"


def _records(gov: Path, card: str) -> list[dict]:
    return [fm for _path, fm in nr._regular_verdicts(gov, card)]


# ===========================================================================
# 验收③: 每个拒收码恰好一类; 新增不归类 = 红
# ===========================================================================

_CODE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
_PREFIXED = re.compile(r"^(?:AIPOS-[\w-]+: )?([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+):")
# 同形而不是交回 / 裁决入门的拒收码
_NOT_REFUSALS = {
    "PASS_WITH_NOTES": "裁决值", "DRY_RUN": "状态词", "O_NOFOLLOW": "系统常量", "NOT_RUN": "验证状态词", "NEEDS_OWNER": "裁决值",
    "SRC_OK": "验证根核对结果", "EVIDENCE_OK": "证据清单结果",
    "RUNTIME_EVIDENCE_COMMAND_NOT_EXECUTABLE": "起草 / 派审前的可执行核查", "RUNTIME_EVIDENCE_COMMAND_PRIVILEGED": "同上",
    "TARGET_BINDING_INVALID": "bind-target 命令", "TARGET_BINDING_REFUSED": "bind-target 命令",
}
# 入门链上的函数(门侧从两个预演入口按本文件调用关系取可达集, 新增自检函数自动纳入)
_GATE_ENTRIES = ("_build_return_preview", "_build_audit_verdict_preview")


def _functions(source: str) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)}


def _reachable(functions: dict[str, ast.FunctionDef], entries: tuple[str, ...]) -> set[str]:
    todo, seen = list(entries), set()
    while todo:
        name = todo.pop()
        if name in seen or name not in functions:
            continue
        seen.add(name)
        todo += [n.id for n in ast.walk(functions[name]) if isinstance(n, ast.Name)]
    return seen


def _codes_in(node: ast.AST, *, bare: bool) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(node):
        text = n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None
        if text is None:
            continue
        hit = _PREFIXED.match(text)
        if hit:
            out.add(hit.group(1))
        elif bare and _CODE.match(text):
            out.add(text)
    return out


def _refusal_codes(board_source: str | None = None, ingest_source: str | None = None) -> set[str]:
    codes: set[str] = set()
    ingest = _functions(ingest_source or (CLI / "artifact_ingest.py").read_text(encoding="utf-8"))
    for name, node in ingest.items():
        if "bind_target" not in name:
            codes |= _codes_in(node, bare=True)
    board = _functions(board_source or (CLI / "board_adapter.py").read_text(encoding="utf-8"))
    for name in _reachable(board, _GATE_ENTRIES):
        codes |= _codes_in(board[name], bare=False)
    for module, names in {"validation_common.py": ("check_required_field", "check_file_ref_exists", "check_placeholder_in_text",
                                                   "check_evidence_refs_non_empty", "report_placeholder_refusal"),
                          "execution_division.py": None}.items():
        for name, node in _functions((CLI / module).read_text(encoding="utf-8")).items():
            if names is None or name in names:
                codes |= _codes_in(node, bare=True)
    for module, error in (("next_resolver.py", "GovernanceOutputsError"), ("next_resolver.py", "CandidateSubjectError"),
                          ("workspace_config.py", "CardRepoUnresolved")):
        for n in ast.walk(ast.parse((CLI / module).read_text(encoding="utf-8"))):
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == error and n.args and isinstance(n.args[0], ast.Constant):
                codes.add(str(n.args[0].value))
    return {c for c in codes if c not in _NOT_REFUSALS}


def test_every_refusal_code_has_exactly_one_class():
    declared = gp.refusal_classes()  # 一码两类 = 读取口即报错
    missing = sorted(_refusal_codes() - set(declared))
    assert not missing, f"未归类的拒收码(加进 transitions.schema artifact_ingest.refusal_classes 的恰好一类): {missing}"
    print("各类数量:", {name: sum(1 for c in declared.values() if c == name) for name in ("redline", "auto_fix", "notice", "cannot_continue")})
    for entry in gp.refusal_declaration()["classes"].values():
        assert all(entry[k].get(lang, "").strip() for k in ("label", "meaning") for lang in ("zh", "en"))


def test_new_unclassified_code_is_caught_in_both_entries():
    board = (CLI / "board_adapter.py").read_text(encoding="utf-8")
    anchor = "def _check_has_tests(\n"
    grown = board.replace(anchor, 'def _new_check() -> list[str]:\n    return [f"BRAND_NEW_GATE_CODE: x"]\n\n\n' + anchor, 1).replace(
        "    self_check_reasons = _check_return_self_checks(\n", "    self_check_reasons = _new_check()\n    self_check_reasons = _check_return_self_checks(\n", 1)
    assert "BRAND_NEW_GATE_CODE" in _refusal_codes(board_source=grown) - set(gp.refusal_classes())
    ingest = (CLI / "artifact_ingest.py").read_text(encoding="utf-8") + '\ndef _extra():\n    return "INGEST_BRAND_NEW"\n'
    assert "INGEST_BRAND_NEW" in _refusal_codes(ingest_source=ingest) - set(gp.refusal_classes())


def test_code_in_two_classes_is_refused(monkeypatch):
    from tools.schema_loader import SchemaLoadError

    decl = json.loads(json.dumps(nr._artifact_ingest_declaration()))
    decl["refusal_classes"]["classes"]["notice"]["codes"].append("INDEPENDENCE_FAILED")
    monkeypatch.setattr(nr, "_artifact_ingest_declaration", lambda: decl)
    with pytest.raises(SchemaLoadError, match="INDEPENDENCE_FAILED"):
        gp.refusal_classes()
    with pytest.raises(SchemaLoadError):
        gp.refusal_declaration()


def test_unclassified_and_uncoded_reasons_stay_blocking(tmp_path):
    reasons = ["NO_TESTS: 缺测试", "BRAND_NEW_CODE: x", "Session record does not exist", "INDEPENDENCE_FAILED: 自审", "INGEST_FRONTMATTER_MISSING: x"]
    assert gp.split_gate_reasons(tmp_path, reasons) == (reasons[1:], reasons[:1])
    (tmp_path / "project.json").write_text('{"gate_profile": {"mode": "bogus"}}', encoding="utf-8")
    assert gp.split_gate_reasons(tmp_path, reasons) == (reasons, []), "档位读不出 = 照旧全拦"


def test_same_session_fix_covers_what_executor_and_auditor_must_complete():
    """「说清缺什么, 由产品发起同会话补齐」: 归 executor 的入口码都在续接声明里(报告头类走 header_fix, 缺文件 = loop 等待)。"""
    from tools.aipos_cli.loop_driver import artifact_fix_declaration, load_loop_contract

    contract = load_loop_contract()
    groups = gp.refusal_declaration()["classes"]["cannot_continue"]["codes"]
    header = {"INGEST_FRONTMATTER_UNREADABLE", "INGEST_RETURN_UNREADABLE", "INGEST_TIP_MISMATCH", "INGEST_CANDIDATE_MISMATCH",
              "INGEST_DEPLOY_STATUS_INVALID", "INGEST_OUTPUTS_CHANGED"}
    entry = {c for c in groups["executor"] if c.startswith("INGEST_")} - header
    assert entry <= set(artifact_fix_declaration(contract)["categories"]), entry


# ===========================================================================
# 案例 A: 候选无缺陷、只有材料问题的 FAIL → PASS_WITH_NOTES 并继续到结案
# ===========================================================================

def _val_report(rig, audit_id: str, verdict: str, extra: dict) -> None:
    report = rig.gov / "task_cards" / audit_id / "audit_report.md"
    _write(report, _fm({"task_id": audit_id, "reviewed_task_id": VAL, "verdict": verdict, "commit_sha": rig.candidate,
                        "model": f90.SELF_AUDIT_MODEL, **extra},
                       f"# 审计报告 {audit_id}\n\n## 一句话结论\n候选逐字节一致、无缺陷; 保全 manifest 缺哈希, 一个目录为空\n\n## 证据\n- 夹具\n"))
    f90._pi_session(rig.home, rig.home / "workstations" / "probe-auditor", report, f90.RUNTIME_AUDIT_MODEL, name=f"sess-{audit_id}.jsonl")


def _val_loop(rig, verdict: str, extra: dict):
    def watch(args, expect_ready, deploy_guard=None):
        if f"task_cards/{VAL}R/" in " ".join(args.expect):
            _val_report(rig, f"{VAL}R", verdict, extra)
        else:
            f218._return(rig, "PASS — 声明命令全部通过")
        return 0 if expect_ready([]) else 3

    return f218._loop(rig, watch)


@pytest.mark.parametrize("extra", [{"fail_basis": "material"}, {"fail_scope": "deliverable", "fail_basis": ["material", "format"]}],
                         ids=["basis-only", "with-scope"])
def test_case_a_material_only_fail_becomes_pass_with_notes_and_completes(vrig, extra):  # noqa: F811
    res, text = _val_loop(vrig, "FAIL", extra)
    assert res.exit_code == 0 and res.outcome == "completed", text
    record = _records(vrig.gov, VAL)[0]
    assert (record["verdict"], record["auditor_verdict"]) == ("PASS_WITH_NOTES", "FAIL")
    assert any("PASS_WITH_NOTES" in w for w in record["gate_warnings"])
    snapshot = nr.verdict_report(vrig.gov, record)
    assert snapshot["meta"]["verdict"] == "FAIL", "审计报告快照不改"
    from tools.aipos_cli.audit_log import aggregate_audit_log

    log = aggregate_audit_log(vrig.gov, task_id=VAL, with_warnings=True)
    assert log and log[0]["has_warnings"], "提醒可由 lybra audit-log 查到"


@pytest.mark.parametrize("basis", ["regression", "false_claim", "redline", "real_damage", "acceptance_unmet", "evidence_unusable", "made_up"])
def test_project_basis_keeps_fail_even_with_deliverable_scope(vrig, basis):  # noqa: F811
    """核心回归 / 造假且不成立 / 红线 / 产物本身是证据而失去用途 = 仍 FAIL; 与材料问题并列或未声明的值也不放。"""
    res, _text = _val_loop(vrig, "FAIL", {"fail_scope": "deliverable", "fail_basis": ["material", basis]})
    record = _records(vrig.gov, VAL)[0]
    assert record["verdict"] == "FAIL" and "auditor_verdict" not in record and res.outcome != "completed"


def test_deliverable_scope_alone_is_not_converted(vrig):  # noqa: F811
    """真实反例(脱敏): 旧口径 fail_scope=deliverable 里混有「核心验收没做、结论被证伪」——没写依据就不改判, 走同候选补正, 并提醒。"""
    res, _text = _val_loop(vrig, "FAIL", {"fail_scope": "deliverable"})
    record = _records(vrig.gov, VAL)[0]
    assert record["verdict"] == "FAIL" and any("fail_basis" in w for w in record["gate_warnings"])
    assert res.outcome != "completed"


def test_strict_project_keeps_auditor_fail(vrig):  # noqa: F811
    strict_gate(vrig.gov)
    _val_loop(vrig, "FAIL", {"fail_scope": "deliverable", "fail_basis": "material"})
    assert _records(vrig.gov, VAL)[0]["verdict"] == "FAIL"


def test_effective_verdict_rules(tmp_path):
    def got(verdict, fm):
        return gp.effective_audit_verdict(tmp_path, verdict, fm)["verdict"]

    assert got("FAIL", {}) == got("FAIL", {"fail_scope": "deliverable"}) == "FAIL", "没说依据 = 不替审计改判"
    assert got("BLOCK", {"fail_basis": "card_command"}) == got("FAIL", {"fail_basis": "process, format"}) == "PASS_WITH_NOTES"
    assert got("FAIL", {"fail_basis": "environment"}) == got("BLOCK", {"fail_basis": ["environment", "material"]}) == "BLOCK"
    assert got("PASS", {"fail_basis": "material"}) == "PASS"


# ===========================================================================
# 案例 B1: 卡面命令写错(少两个环境变量)而意图明确 = 等效命令核验, 不停线
# ===========================================================================

DECLARED = "python3 -m pytest -q tests"
REAL = "SOURCE_CANDIDATE=abc SOURCE_TREE='d e f' python3 -m pytest -q tests"


def _evidence_loop(rig, evidence_of, *, verdict: str = "PASS_WITH_NOTES", declared: object = None):
    f90._card(rig.gov, TASK, "pending", audit_runtime_evidence=declared or {"required": True, "commands": [DECLARED]})
    init_governance_repo(rig.gov)
    checks: dict[str, list] = {}
    script = {AUDIT: [lambda r: f162._report(r, AUDIT, verdict, evidence=evidence_of(r))]}
    res, text = f162._loop(rig, TASK, f162._watch(rig, script, [], checks))
    return res, text, checks[AUDIT][0]


@pytest.mark.parametrize("extra,ran,say", [
    ({}, REAL, "只差环境变量"),
    ({"equivalent_to": DECLARED, "equivalent_reason": "本机无该入口, 用 python3.12 跑同一套"}, "python3.12 -m pytest -q tests/", "等效命令"),
    ({"equivalent_to": 1, "equivalent_reason": "同上"}, "python3.12 -m pytest -q tests/", "等效命令"),
], ids=["env-only", "declared-equivalent", "by-index"])
def test_case_b_wrong_card_command_verified_by_equivalent_completes(rig, extra, ran, say):  # noqa: F811
    res, text, check = _evidence_loop(rig, lambda r: [{**f162._entry(r, AUDIT, ran), **extra}])
    assert check["ok"], check
    assert any(say in w for w in check["gate_warnings"]), check
    assert res.outcome == "completed", text
    assert any(say in w for w in _records(rig.gov, TASK)[0]["gate_warnings"])


def test_case_b_fixed_candidate_card_with_missing_env_vars(vrig196):  # noqa: F811
    """案例 B 原场景: 固定候选验证卡的命令模板少两个环境变量, 审计在自己的验证根 run 里补上后重跑 = 已核验; 用执行体的 run 仍不算。"""
    import test_aipos_f199_validation_audit_run_evidence as f199

    gov = vrig196.gov
    candidate, tree = f199._setup_cards(vrig196)
    runs = {}
    for card, who in ((f199.VALR, AUDITOR), (f199.VAL, f78.EXEC)):
        decl = f199._declare(gov, vrig196.base, card, who)
        f199._run_start(gov, decl, candidate)
        entries = f199._exec_commands(f199._prepare_run(gov, decl), candidate, tree)
        runs[card] = [{**e, "command": f"SOURCE_CANDIDATE={candidate} SOURCE_TREE={tree} {e['command']}"} for e in entries]
    assert f199._check(gov, f199.VALR, f199.VAL, candidate, runs[f199.VALR]) is None
    refused = f199._check(gov, f199.VALR, f199.VAL, candidate, runs[f199.VAL])
    assert refused and refused["category"] == "RUNTIME_EVIDENCE_MISSING"
    strict_gate(gov)
    assert f199._check(gov, f199.VALR, f199.VAL, candidate, runs[f199.VALR])["category"] == "RUNTIME_EVIDENCE_MISSING"


def test_case_b_wrong_declaration_does_not_stop_the_line(rig):  # noqa: F811
    """声明本身写坏(commands 不是列表): 审计自选等效命令独立核验即可入门; 没有任何独立记录仍不放行。"""
    bad = {"required": True, "commands": "python3 -m pytest"}
    res, text, check = _evidence_loop(rig, lambda r: [f162._entry(r, AUDIT, DECLARED)], declared=bad)
    assert check["ok"] and res.outcome == "completed", (check, text)
    report = f162._report(rig, AUDIT, "PASS", evidence=[])
    audit_fm = nr._read_frontmatter(nr._find_task_in_queue(rig.gov, AUDIT)[0])
    got = runtime_evidence_check(rig.gov, AUDIT, audit_fm, report_path=report, report_fm=nr._read_frontmatter(report))
    assert got and got["category"] == "RUNTIME_EVIDENCE_MISSING"


@pytest.mark.parametrize("entry", [
    {"extra": {}, "ran": "python3 -m pytest -q other"},
    {"extra": {"equivalent_to": DECLARED}, "ran": "python3 -m pytest -q other"},
    {"extra": {"equivalent_to": DECLARED, "equivalent_reason": "执行体跑过"}, "ran": DECLARED, "exec_tree": True},
], ids=["other-command", "no-reason", "executor-worktree"])
def test_equivalent_command_does_not_relax_independence(rig, entry):  # noqa: F811
    def evidence(r):
        wt = str(nr.card_worktree_location(r.gov, TASK)[1]) if entry.get("exec_tree") else None
        return [{**f162._entry(r, AUDIT, entry["ran"], worktree=wt), **entry["extra"]}]

    _res, _text, check = _evidence_loop(rig, evidence)
    assert not check["ok"] and check["category"] == "RUNTIME_EVIDENCE_MISSING", check


# ===========================================================================
# 案例 B2: 环境暂时不可用的 BLOCK → 产品自动重派, 不计连败, 用尽才交顾问
# ===========================================================================

def _env_watch(rig, verdicts: dict[str, tuple[str, dict]], seen: list[str]):
    def watch(args, expect_ready, deploy_guard=None):
        patterns = " ".join(args.expect)
        audit_id = next((a for a in sorted(verdicts, key=len, reverse=True) if f"task_cards/{a}/" in patterns), None)
        if audit_id is None:
            seen.append("executor")
            f90._executor_work(rig)
        else:
            verdict, extra = verdicts[audit_id]
            seen.append(f"{audit_id}:{verdict}")
            tip = _git(rig.code_repo, "rev-parse", f"card/{TASK}")
            report = rig.gov / "task_cards" / audit_id / "audit_report.md"
            _write(report, _fm({"task_id": audit_id, "reviewed_task_id": TASK, "verdict": verdict, "commit_sha": tip,
                                "model": f90.SELF_AUDIT_MODEL, **extra}, "# 审计报告\n\n## 一句话结论\nssh 目标主机连接超时\n"))
            f90._pi_session(rig.home, rig.home / "workstations" / "probe-auditor", report, f90.RUNTIME_AUDIT_MODEL, name=f"s-{audit_id}.jsonl")
        return 0 if expect_ready([]) else 3

    return watch


ENV = ("BLOCK", {"fail_basis": "environment"})


@pytest.fixture
def waits(monkeypatch):
    """等待替身: 记下 loop 要等的秒数, 并把时钟拨到重试点之后(不真等)。"""
    from datetime import timedelta

    from tools.aipos_cli import loop_driver

    real_now, state, seen = nr.utc_now, {"skew": 0.0}, []
    monkeypatch.setattr(nr, "utc_now", lambda: real_now() + timedelta(seconds=state["skew"]))

    def wait(_gov, _recorder, seconds):
        seen.append(seconds)
        state["skew"] += max(0.0, seconds) + 2
        return False

    monkeypatch.setattr(loop_driver, "_backoff_wait", wait)
    return seen


def test_case_b_environment_block_is_retried_by_the_product_until_pass(rig, waits):  # noqa: F811
    f90._card(rig.gov, TASK, "pending")
    init_governance_repo(rig.gov)
    seen: list[str] = []
    res, text = f162._loop(rig, TASK, _env_watch(rig, {AUDIT: ENV, f"{TASK}R2": ENV, f"{TASK}R3": ("PASS", {})}, seen))
    assert res.outcome == "completed", text
    assert seen == ["executor", f"{AUDIT}:BLOCK", f"{TASK}R2:BLOCK", f"{TASK}R3:PASS"]
    assert len(waits) == 2 and 200 < waits[0] <= 300, waits
    assert "自动重试第 1/3 次" in text and "自动重试第 2/3 次" in text and "只影响本卡" in text


def test_environment_retry_exhausted_goes_to_advisor_not_owner(rig, waits):  # noqa: F811
    f90._card(rig.gov, TASK, "pending")
    init_governance_repo(rig.gov)
    seen: list[str] = []
    rounds = {a: ENV for a in (AUDIT, f"{TASK}R2", f"{TASK}R3", f"{TASK}R4")}
    res, text = f162._loop(rig, TASK, _env_watch(rig, rounds, seen))
    assert len(seen) == 5 and 1 <= len(waits) <= 3, (waits, seen)  # 首轮 + 3 次自动重试, 之后不再派
    assert res.reason == "audit_blocked", (res.reason, text)
    state = nr.audit_block_state(rig.gov, TASK)
    assert state["environment_retry"] is None and state["consecutive"] == 1 and not state["repeated"]


def test_other_block_and_strict_keep_the_original_path(rig, waits):  # noqa: F811
    strict_gate(rig.gov)
    f90._card(rig.gov, TASK, "pending")
    init_governance_repo(rig.gov)
    res, _text = f162._loop(rig, TASK, _env_watch(rig, {AUDIT: ENV}, []))
    assert res.reason == "audit_blocked" and waits == []


# ===========================================================================
# 案例 C 与入口逐项检查: 提醒不停, 其后的红线照样核
# ===========================================================================

def _config_card(gov: Path, task_id: str) -> Path:
    f78._card(gov, task_id, "claimed", task_mode="config",
              extra={"harness": "pi", "audit": "none", "output_target": f"task_cards/{task_id}/artifacts/", "claimed_by": "exec.lybra.test",
                     "lane": {"repo": "governance_root", "paths": [f"task_cards/{task_id}/artifacts/"], "roles": ["executor"]}})
    f78._claim_record(gov, task_id, f78.EXEC)
    return gov / "task_cards" / task_id


def _config_return(slot: Path, outputs: list[str], body: str = "## 一句话结论\n已生效\n") -> None:
    _write(slot / "RETURN.md", _fm({"outputs": outputs}, body))


def test_case_c_program_and_missing_summary_are_notices(tmp_path, monkeypatch):
    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra")
    slot = _config_card(gov, "F333-CFG")
    _write(slot / "artifacts" / "tool.py", "".join(f"x{i} = {i}\n" for i in range(1200)))
    _config_return(slot, ["task_cards/F333-CFG/artifacts/tool.py"], "配置已生效, 入口可访问。\n")
    got = validate_task_artifact("F333-CFG", gov)
    assert got["ok"], got
    said = "\n".join(got["gate_warnings"])
    assert all(c in said for c in ("INGEST_PROGRAM_IN_NON_CODE_CARD", "INGEST_CODE_FILE_IN_SLOT", "INGEST_SUMMARY_MISSING")), said
    assert nr.return_summary_status(gov, "F333-CFG")["summary"] == "配置已生效, 入口可访问。"
    strict_gate(gov)
    assert not validate_task_artifact("F333-CFG", gov)["ok"]


def test_program_that_would_block_landing_is_sent_back_in_session(tmp_path, monkeypatch):
    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra")
    slot = _config_card(gov, "F333-CFG")
    _write(gov / "docs" / "tool.py", "".join(f"x{i} = {i}\n" for i in range(1200)))
    _config_return(slot, ["docs/tool.py"])
    got = validate_task_artifact("F333-CFG", gov)
    assert not got["ok"] and got["category"] in ("INGEST_PROGRAM_OUTSIDE_SLOT", "INGEST_OUTPUT_OUT_OF_BOUNDARY"), got


def test_case_c_missing_header_is_filled_by_the_product(tmp_path, monkeypatch):
    gov, _repo, sha, tree, ret = f78._ingest_setup(tmp_path, monkeypatch, "comet", "F333-HEAD")
    _write(ret, "# RETURN\n\n## 一句话结论\n完成。\n")
    got = validate_task_artifact("F333-HEAD", gov)
    assert got["ok"], got
    other = _git(_repo, "rev-parse", "main")
    _write(ret, _fm({"commit_sha": other, "tree_hash": tree, "branch": "card/F333-HEAD"}, "## 一句话结论\n完成。\n"))
    assert sha != other
    assert validate_task_artifact("F333-HEAD", gov)["frontmatter"]["commit_sha"] == sha, "AIPOS-F351: 交回以卡分支实际为准"
    strict_gate(gov)
    wrong = validate_task_artifact("F333-HEAD", gov)
    assert not wrong["ok"] and wrong["category"] == "INGEST_TIP_MISMATCH", "严格档不自动改"


@pytest.mark.parametrize("lead", ["", "## 验证\n(待填写)\n"], ids=["no-summary", "with-placeholder"])
def test_redline_credential_after_notices_is_still_blocked(tmp_path, monkeypatch, lead):
    """F325 的整体放行会跳过后续检查: 摘要缺 / 占位只是提醒, 其后的凭据照样拦。"""
    gov, _repo, sha, tree, ret = f78._ingest_setup(tmp_path, monkeypatch, "lybra", "F333-CRED")
    _write(ret, _fm({"commit_sha": sha, "tree_hash": tree, "branch": "card/F333-CRED"},
                    f"登录测试通过。\n{lead}\n- password: Zx9!kQ27vLp3#wR8\n- api_key = sk-proj-{'a1B2c3D4' * 6}\n"))
    got = validate_task_artifact("F333-CRED", gov)
    assert not got["ok"] and got["category"] == "INGEST_CREDENTIAL_IN_ARTIFACT", got


def test_redline_output_outside_governance_root_is_blocked(tmp_path, monkeypatch):
    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra")
    slot = _config_card(gov, "F333-OUT")
    _write(tmp_path / "other-project" / "note.md", "x\n")
    _config_return(slot, [str(tmp_path / "other-project" / "note.md")])
    got = validate_task_artifact("F333-OUT", gov)
    assert not got["ok"] and got["category"] == "INGEST_OUTPUT_OUT_OF_BOUNDARY", got


# ===========================================================================
# 门侧: 自检提醒不停线; 跨项目 / 自审 / 合并冲突仍拦
# ===========================================================================

def test_gate_self_checks_become_notices_and_card_completes(rig):  # noqa: F811
    """基座落后但无冲突: 旧规则打回让执行体合一次基线, 现在一次走完(合入时产品自己合), 提醒随交回记录。"""
    f90._card(rig.gov, TASK, "pending")
    init_governance_repo(rig.gov)

    def work(r):
        f90._executor_work(r)
        _write(r.code_repo / "unrelated.txt", "main 前进\n")
        _git(r.code_repo, "add", "unrelated.txt")
        _git(r.code_repo, "commit", "-q", "-m", "main moves on")

    def watch(args, expect_ready, deploy_guard=None):
        f90._auditor_work(rig) if f"/{AUDIT}/" in " ".join(args.expect) else work(rig)
        return 0 if expect_ready([]) else 3

    res, text = f162._loop(rig, TASK, watch)
    assert res.outcome == "completed", text
    record = nr._read_frontmatter(f90._records(rig.gov, "returns", TASK)[0])
    assert any(w.startswith("BRANCH_WRONG_BASE") for w in record["gate_warnings"]), record


def test_wrong_base_with_real_conflict_is_solved_by_executor_before_audit(rig):  # noqa: F811
    from tools.aipos_cli.board_adapter import _check_branch_compliance

    f90._card(rig.gov, TASK, "claimed")
    _git(rig.code_repo, "checkout", "-q", "-b", f"card/{TASK}")
    for branch, text in ((f"card/{TASK}", "a\n"), ("main", "b\n")):
        _git(rig.code_repo, "checkout", "-q", branch)
        _write(rig.code_repo / "same.txt", text)
        _git(rig.code_repo, "add", "same.txt")
        _git(rig.code_repo, "commit", "-q", "-m", text.strip())
    fm = {**nr._read_frontmatter(nr._find_task_in_queue(rig.gov, TASK)[0]), "task_id": TASK}
    reasons = _check_branch_compliance(task_id=TASK, task_metadata=fm, repo_root=rig.gov)
    assert len(reasons) == 1 and reasons[0].startswith("MERGE_CONFLICT: "), reasons
    assert gp.split_gate_reasons(rig.gov, reasons) == (reasons, [])


def test_redline_cross_project_change_is_blocked(tmp_path):
    from tools.aipos_cli.board_adapter import _foreign_project_files

    for name in ("own", "other"):
        (tmp_path / name / "5_tasks" / "queue" / "pending").mkdir(parents=True)
    files = ["own/task_cards/a.md", "other/task_cards/b.md", "shared/readme.md"]
    foreign = _foreign_project_files(tmp_path / "own", tmp_path, files)
    assert foreign == ["other/task_cards/b.md"]
    reason = "CROSS_PROJECT_CHANGE: 改动落在其他项目的治理根内: x"
    assert gp.split_gate_reasons(tmp_path / "own", [reason, "CHANGES_OUT_OF_SCOPE: y"]) == ([reason], ["CHANGES_OUT_OF_SCOPE: y"])


def test_redline_executor_cannot_audit_own_work_in_lean(rig):  # noqa: F811
    """审计实例 = 执行实例: 宽松档照样拦(裁决写入口核独立性), 零裁决记录。"""
    assert gp.gate_is_lean(rig.gov)
    f90._card(rig.gov, TASK, "pending", audit_by=f78.EXEC)
    init_governance_repo(rig.gov)
    res, text = f162._loop(rig, TASK, _env_watch(rig, {AUDIT: ("PASS", {})}, []), max_wait=1)
    assert res.outcome != "completed" and not f90._records(rig.gov, "audit_verdicts", TASK), text
    assert "INDEPENDENCE_FAILED" in text or "独立" in text or "自审" in text, text


# ===========================================================================
# 三处口径同一渲染; 缺省与 strict
# ===========================================================================

def test_judgment_rule_is_one_rendering_in_charter_card_and_gate(rig):  # noqa: F811
    from tools.aipos_cli import charter_render as cr
    from tools.aipos_cli.audit_derivation import build_derived_audit_task

    rule = gp.audit_basis_rule()
    master = (REPO_ROOT / "agents" / "roles" / "auditor" / "AGENTS.md").read_text(encoding="utf-8")
    charter = cr.render_charter(master, cr.charter_render_context(rig.gov, identity={
        "instance": AUDITOR, "project": "lybra", "role": "auditor", "harness_root": str(rig.gov)}))
    # AIPOS-F335: 判定口径全文只在审计卡说一次, 章程只写原则, 两处不冲突
    assert "判定口径以审计卡为准" in charter and rule not in charter and "FAIL 或 BLOCK" not in charter
    for value in gp._basis_values():
        assert value in rule and value in rule.by_lang["en"]
    f90._card(rig.gov, TASK, "claimed")
    fm = {**nr._read_frontmatter(nr._find_task_in_queue(rig.gov, TASK)[0]), "task_id": TASK}
    card = build_derived_audit_task(source_task_id=TASK, source_metadata=fm, source_path="x.md", return_record_ref="r",
                                    artifact_refs=[], repo_root=rig.gov)
    assert rule in card["body"]


def test_defaults_lean_for_every_project_strict_is_opt_in(tmp_path):
    from tools.aipos_cli.workspace_config import project_auto_bind_report_headers, project_gate_profile

    (tmp_path / "project.json").write_text('{"project": "acme"}', encoding="utf-8")
    assert project_gate_profile(tmp_path)["mode"] == "lean" and project_auto_bind_report_headers(tmp_path) is True
    strict_gate(tmp_path)
    assert project_gate_profile(tmp_path)["mode"] == "strict" and project_auto_bind_report_headers(tmp_path) is False


# ===========================================================================
# 验收④: 棘轮基线不按行号比对
# ===========================================================================

def test_ratchet_baselines_carry_no_line_numbers():
    offenders = []
    for path in sorted((REPO_ROOT / "tests").glob("*_baseline.jsonl")):
        for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            entry = json.loads(raw) if raw.strip() else {}
            if {"line", "lineno", "line_no", "row", "col", "offset"} & set(entry):
                offenders.append(f"{path.name}:{n}")
    assert not offenders, f"基线带行号 = 上方插一行即红: {offenders}"


@pytest.mark.parametrize("module,scan", [
    ("test_aipos_f132_role_prefix_ratchet", "scan_text"), ("test_aipos_f133_queue_glob_ratchet", "scan_source"),
    ("test_aipos_f209_closure_single_source", "scan_source"), ("test_aipos_f210_delivery_subject_single_source", "scan_source"),
])
def test_ratchet_ignores_line_shift_but_catches_new_hits(module, scan):
    """拿基线登记的真实文件: 上方插 40 行 → 命中逐条相同; 同一处再多一份 → 命中变多(仍抓得到)。f322 的同款见其 test_line_offset_alone_is_not_red。"""
    import importlib

    mod = importlib.import_module(module)
    rel = next(e["file"] for raw in mod.BASELINE_PATH.read_text(encoding="utf-8").splitlines()
               if (e := json.loads(raw))["file"].startswith("tools/") and e["file"].endswith(".py"))
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    hits = getattr(mod, scan)(rel, text)
    assert hits and getattr(mod, scan)(rel, "\n" * 40 + text) == hits
    assert len(getattr(mod, scan)(rel, text + "\n\n" + text.replace("from __future__ import annotations", ""))) > len(hits)
