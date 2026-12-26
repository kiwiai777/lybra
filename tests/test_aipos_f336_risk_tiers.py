"""AIPOS-F336 — 审计按风险分级: 高 / 中档逐张独立审计, 低档由产品重跑卡面检查命令后直接合入, 合入后抽查 20%。

靶场 = F90 同一靶场(tmp 治理根 + tmp 产品仓 + tmp HOME, 进程内真门动词); finalize 走真实产品命令(产品仓带本地 bare 上游)。
「检查主机」= F196 的假 ssh(就地执行), 不连真实主机, 不起真实 pi。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402  — 靶场骨架唯一来源
import test_aipos_f90_loop_one_stage as f90  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import DRIVER, _fm, _git, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import POLICY, rig  # noqa: E402,F401  — pytest 夹具复用
from tools.aipos_cli import auto_check as ac  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli import risk_tier as rt  # noqa: E402
from tools.aipos_cli.loop_driver import run_loop  # noqa: E402

TASK = "PROBE-F336-1"
LOW, MID, HIGH = "L1_LOW", "L2_STANDARD", "L3_HIGH"
STATEMENT = "未经独立审计，依据为自动检查"
PAGE = "<div>\n  <h1>Meter list</h1>\n  <p>Old hint</p>\n</div>\n"
LOW_CHANGE = {"web/page.html": PAGE.replace("Old hint", "New hint"), "docs/guide.md": "# Guide\n\nNew text\n"}
PASSING = ["grep -q 'New hint' web/page.html", "test -f docs/guide.md"]


def _cli(*argv: str) -> tuple[int, str, str]:
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main([str(a) for a in argv])
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return int(rc or 0), out.getvalue(), err.getvalue()


@pytest.fixture
def loop(rig, monkeypatch, tmp_path):  # noqa: F811
    """F90 rig with the real `lybra finalize` and an app repository that has a page, a script, a test and an upstream."""
    repo = rig.code_repo
    for rel, text in {"web/page.html": PAGE, "docs/guide.md": "# Guide\n", "src/service.py": "def total(a, b):\n    return a + b\n",
                      "tests/test_service.py": "def test_total():\n    assert 1 + 1 == 2\n", "tools/aipos_cli/keep.txt": "x\n"}.items():
        _write(repo / rel, text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    bare = tmp_path / "product.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        _git(repo, "config", key, value)
    _write(rig.gov / "stage_archive" / "S1.md", "# S1\n")
    init_governance_repo(rig.gov)

    def finalize(_gov, _repo, argv):
        rc, out, err = _cli(*argv[1:])
        rig.finalize_out = out + err
        return subprocess.CompletedProcess(argv, rc, out, err)

    monkeypatch.setattr(f90, "_finalize_double", finalize)
    rig.percent = lambda value: _percent(monkeypatch, value)
    rig.percent(0)
    return rig


def _percent(monkeypatch, value: int) -> None:
    real = rt.risk_tier_declaration()
    monkeypatch.setattr(ac, "_declaration", lambda section: {**real[section], "percent": value} if section == "spot_check" else real[section])


def _card(rig, task_id: str = TASK, *, commands: list[str] | None = PASSING, host: str | None = None, **extra) -> Path:  # noqa: F811
    if commands is not None:
        extra["audit_runtime_evidence"] = {"required": True, "commands": commands, **({"host": host} if host else {})}
    return f90._card(rig.gov, task_id, "pending", output_target="web/, docs/, src/, tests/", **extra)


def _executor(rig, task_id: str, files: dict[str, str | None]) -> None:  # noqa: F811
    _repo, tree = nr.card_worktree_location(rig.gov, task_id)
    for rel, text in files.items():
        if text is None:
            _git(tree, "rm", "-q", rel)
        else:
            _write(tree / rel, text)
            _git(tree, "add", rel)
    _git(tree, "commit", "-q", "-m", f"{task_id}: work")
    _return(rig, task_id, tree)


def _return(rig, task_id: str, tree: Path) -> None:  # noqa: F811
    sha, tree_hash = _git(tree, "rev-parse", "HEAD"), _git(tree, "rev-parse", "HEAD^{tree}")
    _write(rig.gov / "task_cards" / task_id / "RETURN.md",
           _fm({"commit_sha": sha, "tree_hash": tree_hash, "branch": f"card/{task_id}", "model": f90.SELF_EXEC_MODEL},
               f"# RETURN — {task_id}\n\n## 一句话结论\n完成。\n"))


def _auditor(rig, audit_id: str, task_id: str, verdict: str, commit: str, commands: list[str]) -> None:  # noqa: F811
    _repo, tree = nr.card_worktree_location(rig.gov, audit_id)
    log = rig.gov.parent / "audit-logs" / f"{audit_id}.log"
    _write(log, "RESULT ok\n")
    runs = [{"command": c, "worktree": str(tree), "exit_code": 0, "log_path": str(log),
             "log_sha256": hashlib.sha256(log.read_bytes()).hexdigest()} for c in commands]
    _write(rig.gov / "task_cards" / audit_id / "audit_report.md",
           _fm({"task_id": audit_id, "reviewed_task_id": task_id, "verdict": verdict, "commit_sha": commit, "model": "m"},
               f"# 审计报告\n\n## 一句话结论\n结论 {verdict}。\n\n## 发现\n- web/page.html 文案写反\n\n"
               f"## 独立运行证据\n\n```json\n{json.dumps(runs)}\n```\n"))


def _run(rig, files: dict[str, str | None], *, task_id: str = TASK, verdict: str = "PASS", commands: list[str] = PASSING):  # noqa: F811
    """Drive the card with `lybra loop`; the watch double plays executor and auditor. Returns (result, text, who worked)."""
    seen: list[str] = []

    def watch(args, expect_ready):
        for audit_id in sorted((p.name for p in (rig.gov / "task_cards").iterdir()), reverse=True):
            if audit_id != task_id and f"/{audit_id}/" in " ".join(args.expect):
                break
        else:
            seen.append("executor")
            _executor(rig, task_id, files)
            return 0 if expect_ready([]) else 3
        seen.append(audit_id)
        _auditor(rig, audit_id, task_id, verdict, _git(rig.code_repo, "rev-parse", f"card/{task_id}"), commands)
        return 0 if expect_ready([]) else 3

    out = io.StringIO()
    result = run_loop(task_id, rig.gov, actor=DRIVER, policy_id=POLICY, out=out, watch=watch, interval=0.05, max_wait=5, max_steps=40)
    return result, out.getvalue(), seen


def _one(rig, kind: str, task_id: str = TASK) -> dict:  # noqa: F811
    files = f90._records(rig.gov, kind, task_id)
    assert len(files) == 1, (kind, files)
    return nr._read_frontmatter(files[0])


# ===========================================================================
# R3 / R4: 低档闭环——不经审计卡直接合入, 各处写明未经独立审计
# ===========================================================================

def test_low_risk_card_merges_on_its_checks_and_closes_without_an_audit_card(loop):
    from tools.aipos_cli.audit_log import aggregate_audit_log
    from tools.aipos_cli.deployment_authorization import commit_pass_coverage
    from tools.aipos_cli.history_search import card_entry, verdict_key

    _card(loop)
    _write(loop.gov / "card_policy.json", json.dumps({"task_id_pattern": "PROBE-[A-Z0-9]+(?:-[A-Z0-9]+)*"}))
    dependent = f90._card(loop.gov, "PROBE-F336-DEP", "pending", depends_on=[TASK], dependency_condition="audit_pass")
    result, text, seen = _run(loop, LOW_CHANGE)
    assert result.exit_code == 0 and result.outcome == "completed", text
    assert seen == ["executor"] and not nr._find_task_in_queue(loop.gov, f"{TASK}R")[0], text
    for kind in ("audit_dispatches", "audit_verdicts"):
        assert not list((loop.gov / "5_tasks/records" / kind).rglob("*.md")), kind  # 不伪造裁决
    assert STATEMENT in result.message and STATEMENT in loop.finalize_out

    check, fin = _one(loop, "auto_checks"), _one(loop, "finalizations")
    assert (check["outcome"], check["tier"], check["independent_audit"], check["basis"]) == ("merge", LOW, False, STATEMENT)
    assert [c["exit_code"] for c in check["checks"]] == [0, 0] and [c["command"] for c in check["checks"]] == PASSING
    assert all(Path(c["log"]).is_file() and c["log_sha256"] for c in check["checks"])
    assert (fin["authorization_type"], fin["authorization_ref"], fin["independent_audit"], fin["basis"]) == \
        ("auto_check", check["record_id"], False, STATEMENT)
    message = _git(loop.code_repo, "log", "-1", "--format=%B", fin["merge_commit"])
    assert check["record_id"] in message and STATEMENT in message and "PASS" not in message
    assert _git(loop.code_repo, "rev-parse", "origin/main") == _git(loop.code_repo, "rev-parse", "main") == fin["merge_commit"]
    assert "New hint" in _git(loop.code_repo, "show", "main:web/page.html")
    trees = _git(loop.code_repo, "worktree", "list")
    assert "autocheck" not in trees and not list(loop.gov.parent.rglob("*-autocheck"))  # 检查用的工作树已收掉

    # 结案后各读面: next 收尾、历史、审计日志、依赖、发布授权
    done = nr.derive_next_step(TASK, loop.gov)
    assert not done.get("command", "").startswith("lybra") and "审计 PASS" not in json.dumps(done, ensure_ascii=False), done
    card = nr._find_task_in_queue(loop.gov, TASK)[0]
    entry = card_entry(loop.gov, card, "completed")
    assert entry["audit"]["verdict"] is None and verdict_key(entry) == "auto_check"
    rows = {r["kind"]: r for r in aggregate_audit_log(loop.gov, task_id=TASK)[0]["records"]}
    assert rows["finalizations"]["verdict"] == STATEMENT and "auto_checks" in rows and "spot_checks" in rows
    from tools.aipos_cli.task_complexity import unmet_dependencies

    assert unmet_dependencies(nr._read_frontmatter(dependent), loop.gov) == []
    assert not commit_pass_coverage(loop.code_repo, loop.gov, fin["merge_commit"], schema_root=REPO_ROOT)["covered"]  # 自动检查不能授权部署 / 发布
    from tools.aipos_cli import roadmap_drift
    from tools.aipos_cli.state_recovery import build_state_recovery_preview

    row = {"task_id": TASK, "queue_state": "completed", "metadata": nr._read_frontmatter(card)}
    truth = {"records": nr._read_task_records(loop.gov, TASK), "unreadable": None}
    decl = roadmap_drift.status_declaration()
    with_audit = roadmap_drift._verify_card(loop.gov, row, truth, "auto", decl)
    assert with_audit[0] is False and STATEMENT in with_audit[1] and "audit dispatch --supplementary" in with_audit[1]
    assert roadmap_drift._verify_card(loop.gov, row, truth, "other", decl)[0] is True  # 标准本身没要求独立审计
    assert "audit" not in build_state_recovery_preview(loop.gov, task_id=TASK)["recommended_next_action"]
    status = subprocess.run(["git", "status", "--porcelain"], cwd=loop.gov, capture_output=True, text=True).stdout
    assert "auto_checks" not in status and "spot_checks" not in status, status  # 已落账


# ===========================================================================
# R1 / R2 / R5: 高、中档照旧逐张独立审计, 审计卡写明档位; 卡面标签不能把高档改低
# ===========================================================================

@pytest.mark.parametrize("files, tier, word", [
    ({"src/service.py": "def total(a, b):\n    return b + a\n"}, MID, "中档"),
    ({"src/service.py": "def total(a, b):\n    db.execute('DELETE FROM meter')\n    return a + b\n"}, HIGH, "高档"),
    ({**LOW_CHANGE, "db/migration/V2__drop.sql": "drop table meter;\n"}, HIGH, "高档"),
])
def test_standard_and_high_changes_are_audited_whatever_the_card_says(loop, files, tier, word):
    _card(loop, risk_tier=LOW, commands=["true"])
    result, text, seen = _run(loop, files, commands=["true"])
    assert result.exit_code == 0 and seen == ["executor", f"{TASK}R"], text
    assert not f90._records(loop.gov, "auto_checks", TASK) and not f90._records(loop.gov, "spot_checks", TASK)
    fin = _one(loop, "finalizations")
    assert fin["authorization_type"] == "verdict_ref" and "independent_audit" not in fin
    audit_card = nr._find_task_in_queue(loop.gov, f"{TASK}R")[0].read_text(encoding="utf-8")
    lines = [line for line in audit_card.splitlines() if "审计档位" in line]
    assert len(lines) == 1 and word in lines[0], lines


# ===========================================================================
# R4 反向: 失败 / 超时 / 没写 / 主机连不上 / 自身出错 —— 都不直接合入, 转独立审计, 循环走完
# ===========================================================================

def _no_host(rig, monkeypatch):  # noqa: F811
    return "host_unreachable"


def _host_down(rig, monkeypatch):  # noqa: F811
    _declare_host(rig, monkeypatch, script="#!/bin/sh\necho 'ssh: connect to host: No route to host' >&2\nexit 255\n")
    return "host_unreachable"


def _timeout(rig, monkeypatch):  # noqa: F811
    real = ac._declaration
    monkeypatch.setattr(ac, "_declaration", lambda s: {**real(s), "max_seconds": 1} if s == "auto_check" else real(s))
    return "check_timeout"


def _broken(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ac, "_run_checks", lambda *a, **k: (_ for _ in ()).throw(OSError("disk gone")))
    return "error"


@pytest.mark.parametrize("commands, host, arrange", [
    (["true", "exit 3"], None, lambda *_: "check_failed"),
    (["sleep 30"], None, _timeout),
    (None, None, lambda *_: "no_commands"),
    (["true"], "sim-host", _no_host),
    (["true"], "sim-host", _host_down),
    (["true"], None, _broken),
], ids=["failed", "timeout", "missing", "host-undeclared", "host-down", "internal-error"])
def test_checks_that_do_not_pass_send_the_card_to_an_independent_audit(loop, monkeypatch, commands, host, arrange):
    _card(loop, commands=commands, host=host)
    code = arrange(loop, monkeypatch)
    result, text, seen = _run(loop, LOW_CHANGE, commands=commands or [])
    check = _one(loop, "auto_checks")
    assert (check["outcome"], check["reason_code"], check["basis"]) == ("audit", code, ""), check["reason"]
    assert seen[:2] == ["executor", f"{TASK}R"], text
    assert "低档改动转独立审计" in nr._find_task_in_queue(loop.gov, f"{TASK}R")[0].read_text(encoding="utf-8")
    if not host:  # 指定主机的审计还要该主机的运行证据, 夹具到派审为止
        assert result.exit_code == 0 and _one(loop, "finalizations")["authorization_type"] == "verdict_ref", text


@pytest.mark.parametrize("where, commands", [("classify_change", ["true"]), ("full_audit_state", ["true"]), ("_derive_audit", ["false"])])
def test_a_judgement_that_breaks_falls_back_to_the_audit(loop, monkeypatch, where, commands):
    boom = (lambda *a: None) if where == "_derive_audit" else (lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(ac, where, boom)  # _derive_audit 没派出审计卡 = 下一步由推导核派审
    _card(loop, commands=commands)
    result, text, seen = _run(loop, LOW_CHANGE, commands=commands)
    assert result.exit_code == 0 and seen == ["executor", f"{TASK}R"], text


def test_a_branch_that_moves_after_the_checks_is_returned_and_checked_again(loop, monkeypatch):
    _card(loop)
    late = []

    def stop_before_merge(argv):
        if late:
            return _cli(*argv[1:])
        late.append(argv)
        _repo, tree = nr.card_worktree_location(loop.gov, TASK)
        _write(tree / "web/page.html", PAGE.replace("Old hint", "New hint, Late"))
        _git(tree, "commit", "-q", "-am", "late change")
        _return(loop, TASK, tree)
        return _cli(*argv[1:])

    monkeypatch.setattr(f90, "_finalize_double", lambda g, r, argv: subprocess.CompletedProcess(argv, *stop_before_merge(argv)))
    result, text, _seen = _run(loop, LOW_CHANGE)
    assert result.exit_code != 0 and not f90._records(loop.gov, "finalizations", TASK), text
    assert "Late" not in _git(loop.code_repo, "show", "main:web/page.html")
    step = nr.derive_next_step(TASK, loop.gov)
    assert step["verb"] == "lybra_queue_return_dry_run" and step["return_stale"], step
    result, text, seen = _run(loop, {})  # 重跑 loop = 重新交回, 在新提交上重跑检查
    assert result.exit_code == 0 and seen == [], text
    checks = [nr._read_frontmatter(p) for p in f90._records(loop.gov, "auto_checks", TASK)]
    assert len({c["commit_sha"] for c in checks}) == 2 and _one(loop, "finalizations")["authorization_ref"] == checks[-1]["record_id"]


# ===========================================================================
# R4: 检查在卡面指定的另一台主机上跑(复用验证根 + helper; 假 ssh 就地执行)
# ===========================================================================

def _declare_host(rig, monkeypatch, *, script: str | None = None) -> Path:  # noqa: F811
    import test_aipos_f196_validation_to_pi as f196

    tmp = rig.gov.parent
    log = f196._fake_bin(tmp, monkeypatch)
    base = tmp / "sim-host" / "scratch"
    base.mkdir(parents=True)
    f196.f95._land(rig.gov, f78.EXEC, "executor", tmp / "ws-exec")
    root = ["--workspace-root", str(rig.gov), "project", "validation-root"]
    for argv in (["set-host", "--host", "sim-host", "--ssh-alias", "sim-alias", "--owner-ref", "fixture"],
                 ["declare", "--host", "sim-host", "--base", str(base), "--task-id", TASK, "--instance", f78.EXEC, "--owner-ref", "fixture",
                  "--host-fingerprint", f196._fp()]):
        rc, out, err = _cli(*root, *argv, "--actor", DRIVER, "--confirm")
        assert rc == 0, out + err
    if script:
        (tmp / "fakebin" / "ssh").write_text(script, encoding="utf-8")
    return log


def test_checks_run_on_the_declared_host_against_the_returned_tree(loop, monkeypatch):
    _card(loop, commands=[*PASSING, "test ! -e .git"], host="sim-host")
    log = _declare_host(loop, monkeypatch)
    result, text, seen = _run(loop, LOW_CHANGE)
    check = _one(loop, "auto_checks")
    assert result.exit_code == 0 and seen == ["executor"], text + json.dumps(check, ensure_ascii=False)
    assert (check["outcome"], check["host"]) == ("merge", "sim-host") and [c["exit_code"] for c in check["checks"]] == [0, 0, 0]
    assert log.read_text(encoding="utf-8").count("sim-alias") >= 5


def test_a_command_that_fails_on_the_host_is_reported_with_its_own_exit_code(loop, monkeypatch):
    _card(loop, commands=["true", "exit 7"], host="sim-host")
    _declare_host(loop, monkeypatch)
    _run(loop, LOW_CHANGE)
    check = _one(loop, "auto_checks")
    assert (check["outcome"], check["reason_code"], check["checks"][-1]["exit_code"]) == ("audit", "check_failed", 7)


# ===========================================================================
# R6 / R8: 合入后抽查; 发现缺陷 = 告知 + 修复出口 + 低档恢复逐张审计, 连续无缺陷后放回
# ===========================================================================

def _lock(gov: Path) -> str:
    run = sorted((gov / "5_tasks/records/loop_runs" / TASK).glob("*.md"))[-1]
    return nr._read_frontmatter(run)["resource_lock"]["state"]


def test_selected_card_is_spot_checked_after_it_closed_and_landed(loop, monkeypatch):
    loop.percent(100)
    _card(loop, resources=["ios-simulator"])
    state = {}
    real = ac.draw_spot_check

    def draw(gov, task_id, actor):
        state["queue"] = nr._find_task_in_queue(gov, task_id)[1]
        state["released"] = _lock(gov) == "released"
        return real(gov, task_id, actor)

    def checks(*args, _real=ac._run_checks):
        state["lock"] = _lock(loop.gov)
        return _real(*args)

    monkeypatch.setattr(ac, "draw_spot_check", draw)
    monkeypatch.setattr(ac, "_run_checks", checks)
    result, text, seen = _run(loop, LOW_CHANGE)
    assert result.exit_code == 0 and seen == ["executor", f"{TASK}-S1R"], text
    assert state["queue"] == "completed" and STATEMENT in result.message
    draw_record = _one(loop, "spot_checks")
    assert draw_record["selected"] is True and draw_record["auto_check_ref"] == _one(loop, "auto_checks")["record_id"]
    assert ac.draw_value(draw_record["nonce"], TASK, draw_record["merge_commit"]) == draw_record["value"]
    assert ac.full_audit_state(loop.gov)["active"] is False
    assert text.count("ios-simulator") >= 2 and state["lock"] == "held", text  # 检查前先占用模拟器
    assert state["released"], text  # 结案后先让出, 抽查自己再排队
    # 抽查在等待之前已落账: 本卡结案记录先提交, 项目不等抽查
    steps = [s.action_type for s in result.steps]
    assert steps.index("spot_check") < steps.index("governance_commit") < [i for i, s in enumerate(result.steps) if s.card == f"{TASK}-S1R"][0], steps


def test_a_defect_found_by_the_spot_check_leads_to_a_fix_card_and_audits_every_low_card(loop):
    from tools.aipos_cli.audit_derivation import supplementary_audit_chain

    loop.percent(100)
    _card(loop)
    result, text, seen = _run(loop, LOW_CHANGE, verdict="FAIL")
    assert f"{TASK}-S1R" in seen, text
    state = ac.full_audit_state(loop.gov)
    assert state["active"] and state["task_id"] == TASK and state["need"] == 5
    chain = supplementary_audit_chain(loop.gov, TASK)
    fix = str(chain[-1].get("repair_task_id") or "")
    assert fix and nr._find_task_in_queue(loop.gov, fix)[0], chain  # 修复出口 = 承接修复卡
    told = json.dumps(nr.derive_next_step(TASK, loop.gov), ensure_ascii=False)
    assert "逐张审计" in told and fix in told, told

    # 该项目下一张低档卡: 检查命令写了也逐张审计, 记录写明原因
    second = "PROBE-F336-2"
    _card(loop, second, commands=["true"])
    result, text, seen = _run(loop, {"docs/guide.md": "# Guide\n\nsecond\n"}, task_id=second, commands=["true"])
    assert result.exit_code == 0 and seen == ["executor", f"{second}R"], text
    assert _one(loop, "auto_checks", second)["reason_code"] == "full_audit"
    assert ac.full_audit_state(loop.gov)["clean"] == 1


def _check_record(gov: Path, card: str, at: str, outcome: str, tier: str = LOW) -> None:
    name = f"auto_check_{card}_{at.translate(str.maketrans("", "", "-:Z"))}_x"
    _write(gov / "5_tasks/records/auto_checks" / card / f"{name}.md",
           _fm({"record_type": "auto_check_record", "record_id": name, "task_id": card, "recorded_at": at, "outcome": outcome, "tier": tier}))


def _verdict_record(gov: Path, card: str, at: str, verdict: str, supplementary: bool = False) -> None:
    name = f"verdict_{card}_{at.translate(str.maketrans("", "", "-:Z"))}_x"
    _write(gov / "5_tasks/records/audit_verdicts" / card / f"{name}.md",
           _fm({"record_type": "audit_verdict_record", "verdict_id": name, "task_id": card, "verdict_at": at, "verdict": verdict,
                **({"supplementary_of": card} if supplementary else {})}))


def test_full_audit_ends_after_enough_clean_cards_in_a_row_and_can_start_again(tmp_path):
    gov = tmp_path

    def audited(n: int, verdict: str = "PASS") -> None:
        _check_record(gov, f"C-{n}", f"2026-02-{n:02d}T00:00:00Z", "audit")
        _verdict_record(gov, f"C-{n}", f"2026-02-{n:02d}T01:00:00Z", verdict)

    assert ac.full_audit_state(gov)["active"] is False
    _check_record(gov, "A-1", "2026-01-01T00:00:00Z", "merge")
    _verdict_record(gov, "A-1", "2026-02-01T00:00:00Z", "FAIL", supplementary=True)
    for n in range(2, 6):
        audited(n)
    state = ac.full_audit_state(gov)
    assert (state["active"], state["clean"], state["need"]) == (True, 4, 5)
    audited(6, "FAIL")  # 又审出缺陷 = 重新计数
    assert ac.full_audit_state(gov)["clean"] == 0
    _check_record(gov, "C-7", "2026-02-07T00:00:00Z", "audit", tier=MID)  # 中档卡不计入
    _verdict_record(gov, "C-7", "2026-02-07T01:00:00Z", "PASS")
    for n in range(8, 13):
        audited(n)
    assert ac.full_audit_state(gov)["active"] is False and ac.full_audit_line(gov) == ""
    _verdict_record(gov, "A-1", "2026-03-01T00:00:00Z", "FAIL", supplementary=True)
    assert ac.full_audit_state(gov)["active"] is True


def test_draw_ratio_is_declared_unpredictable_and_recomputable(loop):
    from tools.schema_loader import load_schema

    assert load_schema("verbs")["verbs"]["lybra_risk_tier"]["spot_check"]["percent"] == 20
    values = [ac.draw_value(f"nonce-{n}", "T-1", "c" * 40) for n in range(5000)]
    share = sum(v < 20 for v in values) / len(values)
    assert 0.17 < share < 0.23 and min(values) == 0 and max(values) == 99
    # 同一张卡同一提交, 结果只由合入后才产生的随机数决定; 执行者可见的内容里没有抽签信息
    assert {ac.draw_value(f"nonce-{n}", "T-1", "c" * 40) < 20 for n in range(50)} == {True, False}
    loop.percent(100)
    _card(loop)
    shown = {}
    real = f90._finalize_double

    def before_merge(gov, repo, argv):
        shown["records"] = list((gov / "5_tasks/records/spot_checks").rglob("*.md"))
        return real(gov, repo, argv)

    f90._finalize_double = before_merge
    try:
        _run(loop, LOW_CHANGE)
    finally:
        f90._finalize_double = real
    assert shown["records"] == []
    again = ac.draw_spot_check(loop.gov, TASK, DRIVER)
    assert again["ok"] is False and len(f90._records(loop.gov, "spot_checks", TASK)) == 1  # 只抽一次, 不能重抽


def test_a_spot_check_that_cannot_be_dispatched_never_stops_the_loop(loop, monkeypatch):
    from tools.aipos_cli import board_adapter

    monkeypatch.setattr(board_adapter, "audit_dispatch_task", lambda **k: (_ for _ in ()).throw(OSError("gate gone")))
    loop.percent(100)
    _card(loop)
    result, text, seen = _run(loop, LOW_CHANGE)
    assert result.exit_code == 0 and seen == ["executor"], text
    assert "补充审计还没派出" in result.message and "audit dispatch --supplementary" in result.message


# ===========================================================================
# R5 / R7: 判档只看实际改动
# ===========================================================================

@pytest.fixture
def repo(tmp_path):
    path = f78._init_product_repo(tmp_path / "app")
    for rel, text in {"web/page.html": PAGE, "web/view.js": "function show(x) {\n  title.text = 'Old hint text';\n  return x + 1;\n}\n",
                      "web/site.css": ".a { color: red; }\n", "docs/a.md": "a\n", "src/A.java": "class A { int x = 1; }\n",
                      "tests/test_a.py": "def test_a():\n    assert f() == 1\n\n\ndef test_b():\n    assert f() == 2\n"}.items():
        _write(path / rel, text)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "base")
    return path


def _tier(repo: Path, files: dict[str, str | None], **kw) -> dict:
    base = _git(repo, "rev-parse", "HEAD")
    for rel, text in files.items():
        if text is None:
            _git(repo, "rm", "-q", rel)
        else:
            _write(repo / rel, text)
            _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", "change")
    return rt.classify_change(repo, base, _git(repo, "rev-parse", "HEAD"), **kw)


TESTS = "def test_a():\n    assert f() == 1\n\n\ndef test_b():\n    assert f() == 2\n"


@pytest.mark.parametrize("files, tier", [
    ({"docs/a.md": "b\n"}, LOW),
    ({"web/page.html": PAGE.replace("Old hint", "New hint")}, LOW),
    ({"web/site.css": ".a { color: blue; }\n"}, LOW),
    ({"tests/test_a.py": TESTS + "\n\ndef test_c():\n    assert f() == 3\n"}, LOW),
    ({"tests/test_a.py": None}, MID),                                                                   # 删测试
    ({"tests/test_a.py": TESTS.replace("def test_b", "@pytest.mark.skip\ndef test_b")}, MID),           # 跳过
    ({"tests/test_a.py": TESTS.replace("f() == 2", "True")}, MID),                                      # 弱化断言
    ({"tests/test_a.py": TESTS[:TESTS.index("def test_b")]}, MID),                                      # 删一个用例
    ({"web/view.js": "function show(x) {\n  title.text = 'Old hint text';\n  return x + 2;\n}\n"}, MID),  # 页面行为
    ({"src/A.java": "class A { int x = 2; }\n"}, MID),
    ({"docs/a.md": "b\n", "src/A.java": "class A { int x = 2; }\n"}, MID),                             # 混合 = 取高
    ({"deploy/release.sh": "echo go\n"}, HIGH),
    ({"src/Session.java": "import android.bluetooth.BluetoothGatt;\nclass Session { int wait = 3; }\n"}, HIGH),             # 和设备通信的文件
    ({"src/A.java": "class A { void f() { jdbc.update(\"DELETE FROM meter\"); } }\n"}, HIGH),
])
def test_tier_follows_the_actual_change(repo, files, tier):
    found = _tier(repo, files)
    assert found["tier"] == tier, found


def test_the_card_can_only_raise_the_tier(repo):
    doc = {"docs/a.md": "x\n"}
    assert _tier(repo, doc, declared=HIGH)["tier"] == HIGH
    assert _tier(repo, {"docs/a.md": "y\n"}, declared="nonsense")["tier"] == MID
    assert _tier(repo, {"src/A.java": "class A { int x = 5; }\n"}, declared=LOW)["tier"] == MID


def test_what_cannot_be_judged_is_audited(repo):
    head = _git(repo, "rev-parse", "HEAD")
    assert rt.classify_change(repo, "0" * 40, head)["tier"] == MID
    assert rt.classify_change(repo, head, head)["tier"] == MID  # 没有改动 = 没有可判的


def test_changes_to_lybra_itself_are_always_audited(repo):
    marker = rt.risk_tier_declaration()["change_tier"]["always_audited_repo_files"][0]
    assert _tier(repo, {"docs/a.md": "z\n"})["tier"] == LOW
    _write(repo / marker, "x\n")
    _git(repo, "add", marker)
    _git(repo, "commit", "-q", "-m", "lybra")
    found = _tier(repo, {"docs/a.md": "again\n"})
    assert found["tier"] == MID and found["reasons"][-1]["why"] == "always_audited_repo"


def test_a_project_adds_its_own_high_risk_patterns_through_the_product(loop, repo):
    argv = ["project", "set-audit-risk", "--workspace-root", str(loop.gov), "--high-path", "^docs/contract", "--high-content", "tariff",
            "--owner-ref", "fixture"]
    before = (loop.gov / "project.json").read_text(encoding="utf-8")
    rc, out, err = _cli(*argv)
    assert rc == 0 and "audit_risk" in out and (loop.gov / "project.json").read_text(encoding="utf-8") == before, out + err
    rc, out, err = _cli(*argv, "--confirm")
    assert rc == 0, out + err
    assert _tier(repo, {"docs/contract.md": "x\n"}, governance_root=loop.gov)["tier"] == HIGH
    assert _tier(repo, {"docs/a.md": "plain\n"}, governance_root=loop.gov)["tier"] == LOW
    assert _tier(repo, {"docs/a.md": "new tariff\n"}, governance_root=loop.gov)["tier"] == HIGH
    rc, out, err = _cli("project", "set-audit-risk", "--workspace-root", str(loop.gov), "--high-path", "([", "--owner-ref", "x", "--confirm")
    assert rc == 1 and "not a valid pattern" in err
    data = json.loads((loop.gov / "project.json").read_text(encoding="utf-8"))
    (loop.gov / "project.json").write_text(json.dumps({**data, "audit_risk": {"high_paths": "x"}}), encoding="utf-8")
    assert _tier(repo, {"docs/a.md": "bad declaration\n"}, governance_root=loop.gov)["tier"] == MID  # 声明坏了 = 不当低档


def test_already_dispatched_cards_keep_their_audit(loop):
    _card(loop)
    assert ac._undecided_return({"latest_return": {"return_id": "r"}}) == "r"
    for key in ("latest_audit_dispatch", "latest_verdict", "audit_round_ids"):
        assert ac._undecided_return({"latest_return": {"return_id": "r"}, key: ["x"]}) == ""


def test_texts_exist_in_both_languages():
    texts = rt.risk_tier_declaration()["texts"]
    assert set(texts["zh"]) == set(texts["en"]) and set(texts["zh"]["labels"]) == set(texts["en"]["labels"])
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in json.dumps(texts["en"], ensure_ascii=False))
