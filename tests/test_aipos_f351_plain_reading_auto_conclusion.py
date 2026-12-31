"""AIPOS-F351: 报告头意思明确就换算收下(R1), 低风险非代码卡交回合格后自动结案(R2), 红线与不自审照旧(R3)。

靶场 = AIPOS-F196/F197 同一靶场(tmp 治理根 + tmp 产品仓, 进程内门, 假 harness 替身 pi)。八次真实被退写法已去标识。
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
import test_aipos_f90_loop_one_stage as f90  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import DRIVER, EXEC, _git, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401
from test_aipos_f196_validation_to_pi import VAL, _cli, _show, _validation_card, vrig  # noqa: E402,F401
from test_aipos_f197_noncode_pi_completion import POL_DOCS, _claim, _docs_policy, _gov_card, _sha  # noqa: E402
from tools.aipos_cli import auto_conclusion, next_resolver as nr, report_reading  # noqa: E402
from tools.aipos_cli.artifact_ingest import ingest_task_artifact, validate_task_artifact  # noqa: E402
from tools.aipos_cli.loop_driver import run_loop  # noqa: E402

CARD = "PROBE-F351-G1"
BODY = "# RETURN\n\n## 一句话结论\n部署说明写好了。\n\n## 逐条结果\n- R1: 已写好并核对\n"
REQS = [{"id": "R1", "text": "写好部署说明", "source": "夹具"}]
LOW = {"authorization_zones": [], "requirements": REQS}


def _slot(gov: Path, card: str = CARD) -> Path:
    return gov / "task_cards" / card


def _claimed(gov: Path, card: str = CARD, **extra) -> Path:
    """已认领的只写治理根卡, 报告落点有一份产物。"""
    _gov_card(gov, card, **extra)
    _claim(gov, card)
    _write(_slot(gov, card) / "artifacts" / "summary.md", "# 汇总\n")
    return _slot(gov, card)


def _report(slot: Path, header: str, body: str = BODY) -> dict:
    (slot / "RETURN.md").write_text(f"---\n{header}\n---\n{body}", encoding="utf-8")
    gov = slot.parent.parent
    out = validate_task_artifact(slot.name, gov)
    _show(f"[{header!r}] {out['category']} outcome={out.get('return_outcome')} warnings={out.get('gate_warnings')} reasons={out['reasons']}")
    return out


def _read_as(out: dict) -> list[str]:
    code = report_reading.declaration()["notice_code"]
    return [w for w in out.get("gate_warnings") or [] if code in w]


# ---------------------------------------------------------------------------
# R1: 八次真实被退写法
# ---------------------------------------------------------------------------

def test_r1_real_case_1_validation_card_outcome_pass(vrig):
    gov = vrig.gov
    _validation_card(vrig)
    _claim(gov, VAL)
    values = nr.candidate_subject_values(gov, VAL, nr._read_frontmatter(nr._find_task_in_queue(gov, VAL)[0]))
    header = "\n".join([f"{k}: {values[k]}" for k in ("commit_sha", "tree_hash", "branch")] + ["outcome: pass"])
    out = _report(_slot(gov, VAL), header)
    assert out["ok"] and out["return_outcome"] == "done" and len(_read_as(out)) == 1


@pytest.mark.parametrize("header", [
    # 2: 三个产物各写 path + sha256
    "outcome: done\noutputs:\n" + "".join(f"- path: {{slot}}/artifacts/{n}\n  sha256: {{sha:{n}}}\n" for n in ("summary.md", "a.json", "b.txt")),
    # 3 / 5 / 6: outcome: completed
    "outcome: completed\noutputs:\n- path: {slot}/RETURN.md\n  sha256: placeholder_will_be_updated\n- path: {slot}/artifacts/summary.md\n"
    "  sha256: placeholder_will_be_updated",
    "outcome: completed\noutputs:\n- {slot}/artifacts/summary.md",
    "outcome: completed\ntask_id: X\nstatus: completed\noutputs:\n- {slot}/artifacts/summary.md\n- {slot}/artifacts/a.json",
    # 4: 哈希是占位
    "outcome: done\noutputs:\n- path: {slot}/RETURN.md\n  sha256: placeholder_will_be_updated\n- path: {slot}/artifacts/summary.md\n"
    "  sha256: placeholder_will_be_updated",
    # 7: 报告给自己写了哈希(不可能吻合)
    "outcome: done\noutputs:\n- path: {slot}/RETURN.md\n  sha256: " + "c" * 64 + "\n- path: {slot}/artifacts/a.json\n  sha256: {sha:a.json}",
], ids=["2-path-sha256", "3-completed-and-dicts", "5-completed", "6-completed-status", "4-placeholder-hash", "7-self-hash"])
def test_r1_real_cases_2_to_7_config_cards(vrig, header):
    slot = _claimed(vrig.gov, task_mode="config")
    _write(slot / "artifacts" / "a.json", "{}\n")
    _write(slot / "artifacts" / "b.txt", "ok\n")
    text = header.replace("{slot}", f"task_cards/{CARD}")
    for name in ("summary.md", "a.json", "b.txt"):
        text = text.replace(f"{{sha:{name}}}", _sha(slot / "artifacts" / name))
    out = _report(slot, text.rstrip("\n"))
    assert out["ok"] and out["return_outcome"] == "done", out
    listed = {f["path"]: f["sha256"] for f in out["outputs_manifest"]["files"]}
    assert listed and all(_sha(vrig.gov / p) == h for p, h in listed.items())
    assert len(_read_as(out)) == header.count("completed\n", 0, 19) + ("path:" in header)
    assert not any("sha256 与文件不符" in w for w in out["gate_warnings"])


def test_r1_real_case_8_code_card_credential_still_refused(tmp_path, monkeypatch):
    """代码卡报告落点的全量日志含五处键值式口令。"""
    gov, _repo, sha, tree, ret = f78._ingest_setup(tmp_path, monkeypatch, "lybra", "F351-LOG")
    value = "Fx" + "9q" * 9
    _write(ret, f78._fm({"commit_sha": sha, "tree_hash": tree, "branch": "card/F351-LOG", "outcome": "completed"}, "## 一句话结论\n完成。\n"))
    assert _code_ingest(gov, "F351-LOG", dry_run=True)["ok"]
    _write(ret.parent / "artifacts" / "full.log", ("ok\n" + "pass" + f"word={value}\n") * 5)
    out = _code_ingest(gov, "F351-LOG", dry_run=True)
    assert out["category"] == "INGEST_CREDENTIAL_IN_ARTIFACT" and "5 处" in out["reasons"][0] and value not in str(out)


def test_r3_governance_card_credential_refused_with_a_converted_header(vrig):
    slot = _claimed(vrig.gov)
    value = "Fx" + "9q" * 9
    _write(slot / "artifacts" / "full.log", "ok\n" + "pass" + f"word={value}\n")
    out = _report(slot, "outcome: completed")
    assert out["category"] == "INGEST_CREDENTIAL_IN_ARTIFACT" and value not in str(out)


# ---------------------------------------------------------------------------
# R1: 其他意思明确的写法 / 看不出的照旧拒
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    ("Done", "done"), ("PASS_WITH_NOTES", "done"), ("pass with notes", "done"), ("`完成`。", "done"), ("Blocked", "blocked"), ("受阻", "blocked"),
    ("failed", None), ("partial", None), ("completed, blocked on access", None), ("done?", None), (True, None), (["done"], None), ("未完成", None),
])
def test_r1_outcome_words(raw, want):
    value, declared, problem = nr.report_return_outcome({"outcome": raw})
    assert declared and (value == want and problem is None if want else problem)


def test_r1_outcome_and_status_contradiction_is_asked_back(vrig):
    slot = _claimed(vrig.gov)
    out = _report(slot, "outcome: done\nstatus: blocked")
    assert out["category"] == "INGEST_RETURN_OUTCOME_INVALID" and "status" in out["reasons"][0]
    assert _report(slot, "outcome: 差不多了")["category"] == "INGEST_RETURN_OUTCOME_INVALID"
    # 没写 outcome 但状态键明说受阻 = 受阻, 不按缺省的完成算
    out = _report(slot, "status: BLOCKED")
    assert out["ok"] and out["return_outcome"] == "blocked" and any("status" in w for w in _read_as(out))


@pytest.mark.parametrize("header,count", [
    ("outputs: task_cards/{c}/artifacts/summary.md", 0),
    ("outputs:\n- artifacts/summary.md", 1),
    ("outputs:\n- '`task_cards/{c}/artifacts/summary.md`'", 1),
    ("outputs:\n  task_cards/{c}/artifacts/summary.md: {h}", 1),
    ("outputs:\n- '{h}  task_cards/{c}/artifacts/summary.md'", 1),
    ("outputs:\n- 'task_cards/{c}/artifacts/summary.md (sha256: {h})'", 1),
    ("outputs:\n- 'artifacts/summary.md — 部署说明'", 1),
    ("outputs:\n- task_cards/{c}/artifacts/summary.md: 部署说明", 1),
    ("outputs:\n  files:\n  - path: artifacts/summary.md", 1),
    ("outputs: |\n  - artifacts/summary.md\n", 1),
])
def test_r1_outputs_other_forms(vrig, header, count):
    slot = _claimed(vrig.gov)
    path = f"task_cards/{CARD}/artifacts/summary.md"
    out = _report(slot, header.format(c=CARD, h=_sha(slot / "artifacts" / "summary.md")))
    assert out["ok"] and [f["path"] for f in out["outputs_manifest"]["files"]] == [path]
    assert len(_read_as(out)) == count


@pytest.mark.parametrize("header", ["outcome: done", "outputs: []", "outputs: '(待填写: 本卡产出文件清单)'", "outputs:\n- artifacts/"],
                         ids=["missing", "empty", "placeholder", "directory"])
def test_r1_outputs_listed_by_the_product(vrig, header):
    slot = _claimed(vrig.gov)
    _write(slot / "run_long" / "x" / "run.log", "log\n")
    _write(slot / "artifacts" / ".tmp-x", "x\n")
    out = _report(slot, header)
    paths = [f["path"].split(f"{CARD}/")[1] for f in out["outputs_manifest"]["files"]]
    assert out["ok"] and paths == (["artifacts/summary.md"] if "artifacts/" in header else ["RETURN.md", "artifacts/summary.md"])


def test_r1_wrong_hash_uses_the_product_value(vrig):
    slot = _claimed(vrig.gov)
    out = _report(slot, "outputs:\n- path: artifacts/summary.md\n  sha256: " + "d" * 64)
    assert out["ok"] and out["outputs_manifest"]["files"][0]["sha256"] == _sha(slot / "artifacts" / "summary.md")
    assert any("artifacts/summary.md" in w and "不符" in w for w in _read_as(out))


@pytest.mark.parametrize("header,code", [
    ("outputs:\n- path: docs/outside.md\n  sha256: x", "INGEST_OUTPUT_OUT_OF_BOUNDARY"),
    ("outputs:\n- path: artifacts/nope.md", "INGEST_OUTPUT_MISSING"),
    ("outputs:\n- '[x](../../../elsewhere.md)'", "INGEST_OUTPUTS_INVALID"),
    ("outputs:\n- path: ../{c}/artifacts/summary.md", "INGEST_OUTPUTS_INVALID"),
    ("outputs:\n- path: artifacts/link.md", "INGEST_OUTPUT_MISSING"),
    ("outputs:\n- docs", "INGEST_OUTPUT_MISSING"),
    ("outputs:\n- 3", "INGEST_OUTPUTS_INVALID"),
    ("outputs:\n- path: a.md\n  file: b.md", "INGEST_OUTPUTS_INVALID"),
    ("outputs:\n- count: 2", "INGEST_OUTPUTS_INVALID"),
])
def test_r3_output_checks_are_as_strict_as_before(vrig, header, code):
    gov = vrig.gov
    slot = _claimed(gov)
    _write(gov / "docs" / "outside.md", "x\n")
    (slot / "artifacts" / "link.md").symlink_to(gov / "docs" / "outside.md")
    out = _report(slot, header.replace("{c}", CARD))
    assert not out["ok"] and out["category"] == code


def test_r3_credential_in_a_listed_output_is_refused_in_every_form(vrig):
    slot = _claimed(vrig.gov)
    _write(slot / "notes" / "conf.ini", "pass" + "word=" + "Fx" + "9q" * 9 + "\n")
    for header in ("outputs:\n- path: notes/conf.ini", "outputs: notes/conf.ini", "outcome: done"):
        assert _report(slot, header)["category"] == "INGEST_CREDENTIAL_IN_ARTIFACT", header


def test_r1_skeleton_is_not_mistaken_for_a_return(vrig):
    gov = vrig.gov
    _claimed(gov)
    status = nr.return_summary_status(gov, CARD)
    assert status["exists"] and not status["submitted"] and status["summary"] is None


# ---------------------------------------------------------------------------
# R1: 提交号以卡分支实际为准
# ---------------------------------------------------------------------------

def _code_ingest(gov: Path, card: str, **kw) -> dict:
    return ingest_task_artifact(card, gov, execute=lambda *_a: {"ok": True, "exit_code": 0, "output": "recorded", "message": "ok"}, **kw)


def test_r1_commit_follows_the_card_branch_and_is_recorded_once(tmp_path, monkeypatch):
    card = "F351-TIP"
    gov, repo, first, tree, ret = f78._ingest_setup(tmp_path, monkeypatch, "lybra", card)
    _git(repo, "checkout", "-q", f"card/{card}")
    _write(repo / "tools" / "aipos_cli" / "x.py", "# second\n")
    _git(repo, "commit", "-qam", "second")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "elsewhere")
    _write(repo / "stray.txt", "x\n")
    _git(repo, "add", "stray.txt")
    _git(repo, "commit", "-qm", "stray")
    other = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    head = "## 一句话结论\n完成。\n"
    for named, where in ((first, "不在卡分支上"), (other, "不在卡分支上")):
        _write(ret, f78._fm({"commit_sha": named, "tree_hash": tree, "branch": f"card/{card}"}, head))
        before = ret.read_bytes()
        dry = _code_ingest(gov, card, dry_run=True)
        assert dry["ok"] and ret.read_bytes() == before
        assert (where in dry["gate_warnings"][0]) is (named == other) and tip in dry["gate_warnings"][0]
    done = _code_ingest(gov, card)
    assert done["ok"] and nr._read_frontmatter(ret)["commit_sha"] == tip
    events = list((gov / "5_tasks" / "records" / "events" / card).glob("gate_notice_*.md"))
    assert len(events) == 1 and other in events[0].read_text(encoding="utf-8") and tip in events[0].read_text(encoding="utf-8")
    assert not _read_as(_code_ingest(gov, card, dry_run=True)), "已改绑的报告不重复提醒"


def test_r3_empty_branch_and_unchanged_old_report_are_refused(tmp_path, monkeypatch):
    card = "F351-EMPTY"
    gov, repo, sha, tree, ret = f78._ingest_setup(tmp_path, monkeypatch, "lybra", card)
    main = _git(repo, "rev-parse", "main")
    body = "## 一句话结论\n完成。\n"
    _git(repo, "branch", "-f", f"card/{card}", "main")
    for named in (main, sha):
        _write(ret, f78._fm({"commit_sha": named, "tree_hash": tree, "branch": f"card/{card}"}, body))
        assert not _code_ingest(gov, card, dry_run=True)["ok"], "分支没有提交"
    # 上次交回绑的就是报告里这个提交, 分支后来又往前走 = 还是旧报告
    _git(repo, "branch", "-f", f"card/{card}", sha)
    _write(gov / "5_tasks" / "records" / "returns" / card / f"return_{card}_x.md", f78._fm({
        "record_type": "return_record", "return_id": f"return_{card}_x", "task_id": card, "agent_instance": EXEC,
        "returned_at": "2026-10-20T00:00:00Z", "artifact_subject": {"commit_sha": sha, "tree_hash": tree, "branch": f"card/{card}"}}))
    _git(repo, "checkout", "-q", f"card/{card}")
    _write(repo / "tools" / "aipos_cli" / "x.py", "# more\n")
    _git(repo, "commit", "-qam", "more")
    _git(repo, "checkout", "-q", "main")
    _write(ret, f78._fm({"commit_sha": sha, "tree_hash": tree, "branch": f"card/{card}"}, body))
    assert validate_task_artifact(card, gov)["category"] == "INGEST_TIP_MISMATCH"


# ---------------------------------------------------------------------------
# R2: 自动结案
# ---------------------------------------------------------------------------

def _loop(gov: Path, card: str = CARD):
    out = io.StringIO()
    res = run_loop(card, gov, actor=DRIVER, policy_id=POL_DOCS, out=out, interval=0.05, max_wait=60, max_steps=20)
    _show(out.getvalue())
    return res, out.getvalue()


def _events(gov: Path, card: str = CARD) -> list[Path]:
    return sorted((gov / "5_tasks" / "records" / "events" / card).glob("auto_conclusion_*.md"))


def test_r2_low_risk_card_closes_without_an_advisor_and_can_be_reopened(vrig, monkeypatch):
    gov = vrig.gov
    _docs_policy(gov)
    _gov_card(gov, CARD, **LOW)
    init_governance_repo(gov)
    monkeypatch.setenv("FAKE_EXEC_MODE", "docs")
    # 执行体照真实写法交回: outcome: completed + path / sha256
    monkeypatch.setenv("FAKE_DOCS_HEADER", "outcome: completed\noutputs:\n- path: {doc}\n  sha256: placeholder_will_be_updated")
    res, text = _loop(gov)
    assert res.outcome == "completed" and res.exit_code == 0, text
    assert [s.action_type for s in res.steps if s.kind == "execute"] == ["claim", "return", "conclude", "governance_commit"]
    done = gov / "5_tasks" / "queue" / "completed" / f"{CARD.lower()}.md"
    fm = nr._read_frontmatter(done)
    assert fm["conclusion_outcome"] == "pass" and "未经顾问复核" in fm["conclusion_note"]
    event = nr._read_frontmatter(_events(gov)[0])
    ret = nr._read_frontmatter(f90._records(gov, "returns", CARD)[-1])
    assert event["actor"] == DRIVER and event["executor"] == EXEC and event["results"][0].startswith("R1: ")
    assert event["reviewed_return_record_ref"] == ret["return_id"] and event["outputs_digest"] == ret["artifact_subject"]["outputs_digest"]
    assert _git(gov, "status", "--porcelain") == ""
    # 顾问可打回: 重开新一轮; 执行者不行; 重开后的卡不再自动结案
    base = ["--workspace-root", gov, "queue", "reopen", "--task-id", CARD, "--reason", "漏了一段说明"]
    rc, out, err = _cli(*base, "--actor", "advisor.other.test")
    assert rc != 0, out + err
    rc, out, err = _cli(*base, "--actor", DRIVER)
    assert rc == 0, out + err
    res, text = _loop(gov)
    assert res.outcome == "not_derivable" and "打回或重开过" in text and len(_events(gov)) == 1


def _returned(gov: Path, *, header: str = "outcome: done", body: str = BODY, **extra) -> dict:
    """走真门交回后的推导结果。"""
    slot = _claimed(gov, **LOW)
    path = nr._find_task_in_queue(gov, CARD)[0]
    text = path.read_text(encoding="utf-8")
    fields = {k: v for k, v in {**nr._read_frontmatter(path), **extra}.items() if v is not None}
    _write(path, f78._fm(fields, text.split("\n---\n", 1)[1]))
    _report(slot, header, body)
    from tools.aipos_cli.record_writer import record_dir

    fm = nr._read_frontmatter(nr._find_task_in_queue(gov, CARD)[0])
    subject = nr.return_binding_subject(gov, CARD, fm)
    _write(record_dir(gov, "returns", CARD) / f"return_{CARD}_20261231_000000_x.md", f78._fm({
        "record_type": "return_record", "return_id": f"return_{CARD}_20261231_000000_x", "task_id": CARD, "agent_instance": EXEC,
        "returned_at": "2026-12-31T00:00:00Z", "artifact_subject": subject}))
    return nr.derive_next_step(CARD, gov)


def _concludes(step: dict) -> bool:
    return "--auto" in step["command"].split() and not step["command"].startswith("#")


def test_r2_baseline_low_risk_return_derives_auto_conclusion(vrig):
    step = _returned(vrig.gov)
    assert _concludes(step) and nr._action_type_for_command(step["command"]) == "conclude"


@pytest.mark.parametrize("extra,why", [
    ({"authorization_zones": ["production"]}, "production"),
    ({"authorization_zones": ["customer_env", "credentials"]}, "customer_env"),
    ({"authorization_zones": ["external_send"]}, "external_send"),
    ({"authorization_zones": "production"}, "production"),
    ({"authorization_zones": None}, "没写 authorization_zones"),
    ({"requirements": None}, "没有编号要求"),
    ({"needs_owner": True}, "needs_owner"),
    ({"owner_verify": "required"}, "owner_verify"),
    ({"risk_level": "medium"}, "risk_level=medium"),
    ({"risk_tier": "L3_HIGH"}, "风险判定"),
    ({"task_class": "complex"}, "task_class=complex"),
    ({"requires_capabilities": ["browser"]}, "requires_capabilities"),
], ids=lambda v: "-".join(v) if isinstance(v, dict) else None)
def test_r2_marked_or_unclear_cards_wait_for_the_advisor(vrig, extra, why):
    step = _returned(vrig.gov, **extra)
    assert not _concludes(step) and step["verb"] == "lybra_mark_concluded" and step["command"].startswith("#")
    assert "没有自动结案" in step["suggested_action"] and why in step["suggested_action"], step["suggested_action"]


@pytest.mark.parametrize("header,body,why", [
    ("outcome: done", BODY.replace("- R1: 已写好并核对\n", ""), "要求 R1 没有结果"),
    ("outcome: done", BODY.replace("已写好并核对", "NOT_RUN, 环境没准备好"), "未完成字样"),
    ("outcome: done", BODY.replace("已写好并核对", "写了一半\n  其余未完成"), "未完成字样"),
    ("status: FAIL", BODY, "交回不是完成"),
    ("outcome: done", BODY + "\n## 验证\n(待填写)\n", "另有提醒"),
], ids=["unanswered", "not-run", "unfinished-next-line", "status-fail", "other-notice"])
def test_r2_incomplete_reports_wait_for_the_advisor(vrig, header, body, why):
    step = _returned(vrig.gov, header=header, body=body)
    assert not _concludes(step) and why in step["suggested_action"], step["suggested_action"]


def test_r3_write_side_checks_again_and_the_executor_cannot_conclude_its_own_work(vrig):
    gov = vrig.gov
    assert _concludes(_returned(gov))
    base = ["--workspace-root", gov, "mark-concluded", "--task-id", CARD, "--report-path", f"task_cards/{CARD}/RETURN.md", "--auto"]
    for actor in (EXEC, "advisor.other.test", "system"):
        rc, out, _err = _cli(*base, "--actor", actor)
        assert rc == 1 and "AUTO_CONCLUSION_REFUSED" in out, out
    artifact = _slot(gov) / "artifacts" / "summary.md"
    original = artifact.read_text(encoding="utf-8")
    artifact.write_text("交回后改\n", encoding="utf-8")
    assert _cli(*base, "--actor", DRIVER)[0] == 1
    artifact.write_text(original, encoding="utf-8")
    rc, out, err = _cli(*base, "--actor", DRIVER, "--dry-run")
    assert rc == 0 and not _events(gov), out + err
    path, _state = nr._find_task_in_queue(gov, CARD)
    _write(path, path.read_text(encoding="utf-8").replace("authorization_zones: []", "authorization_zones: [production]"))
    rc, out, _err = _cli(*base, "--actor", DRIVER)
    assert rc == 1 and "production" in out and not _events(gov)


def test_r2_advisor_reviewed_conclusion_cannot_be_reopened_by_the_advisor(vrig):
    from tools.aipos_cli.queue_mutation import reopen_advisor_refusal

    gov = vrig.gov
    _returned(gov, authorization_zones=["production"])
    rc, out, err = _cli("--workspace-root", gov, "mark-concluded", "--task-id", CARD, "--actor", DRIVER, "--report-path", f"task_cards/{CARD}/RETURN.md",
                        "--outcome", "pass")
    assert rc == 0, out + err
    assert reopen_advisor_refusal(gov, DRIVER, state="completed", task_id=CARD)["applies"] is False


def test_draft_keeps_an_explicit_empty_zone_list(vrig):
    from tools.aipos_cli.draft_writer import create_draft
    from test_aipos_f196_validation_to_pi import _draft_fm

    res = create_draft(vrig.gov, {"task_id": "PROBE-F351-D1", "title": "t", "project": "lybra", "context_bundle": "t", "priority": "high",
                                  "status": "pending", "created_by": DRIVER, "needs_owner": False, "artifact_policy": "formal_write",
                                  "task_mode": "docs", "output_target": "task_cards/PROBE-F351-D1/artifacts/", "authorization_zones": [],
                                  "lane": {"repo": "governance_root", "paths": ["task_cards/PROBE-F351-D1/artifacts/"]}}, "## Goal\n\nx\n", dry_run=True)
    assert res["verdict"] != "BLOCK" and _draft_fm(res)["authorization_zones"] == []


def test_declared_texts_have_both_languages_and_no_overlap():
    from tools.aipos_cli.i18n import pick

    assert "authorization_zones" in pick(auto_conclusion.text("zones_unstated"), "en")
    assert not any("\u4e00" <= c <= "\u9fff" for c in pick(report_reading.text("outcome_conflict", field="a", raw="b", key="c", other="d"), "en"))
    enum = json.loads((REPO_ROOT / "schema" / "enums.schema.json").read_text(encoding="utf-8"))["enums"]["return_outcome"]["values"]
    words = [report_reading._word(w) for v in enum for w in (v["value"], *v["aliases"])]
    assert len(words) == len(set(words)), "一个写法只能有一个意思"
