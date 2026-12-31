"""AIPOS-F329 件⑤: outcome=blocked 的旧版交回报告(摘要在 frontmatter summary、正文无「一句话结论」节)在真实 next 入口被误判 artifact_invalid。

缺陷: F327 的 blocked 回退写在推导核 `if has_return_artifact:` 分支内, 而就绪判据 _check_return_artifact 先要求摘要可取 → 旧版报告
从没走到回退(artifact ingest 过了, next 仍判 artifact_invalid)。
修法: 回退唯一落 next_resolver.return_summary_status(声明来源取不到 → outcome 显式合法 blocked + frontmatter summary 非空非占位 = 可用),
就绪判定 / 摘要提取 / session_control 就绪视图 / artifact ingest 同读一处; F327 两处重复回退删除。

夹具: 治理根 ≠ 产品仓(f323 分仓夹具: 产品仓无 project.json、具名仓 + 卡 lane.repo), 仓路径由夹具参数传入, 一切落 tmp_path;
正向走真实入口 `lybra next --json` → 推导出的 artifact ingest(dry-run, 不连门) → 门交回记录 return_outcome=blocked → `lybra next`
→ 推导出的 queue block → `lybra next`; 反向逐项守住既有拒绝(零放宽)。无 sleep / 无重试。
"""
from __future__ import annotations

import contextlib
import io
import json
import shlex
import sys
from pathlib import Path
from typing import Any, NamedTuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f78_engine_agnostic import strict_gate  # noqa: E402  — AIPOS-F333
import test_aipos_f323_separated_repo_e2e_matrix as f323  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import _fm, _write  # noqa: E402
from tools.aipos_cli import next_resolver as nr  # noqa: E402
from tools.aipos_cli.aipos_cli import main  # noqa: E402

TASK = "F329-BLK-1"
BLOCKED_SUMMARY = "BLOCK: 前置缺失, 环境不可用"
# 旧版阻塞稿: 摘要只在 frontmatter, 正文没有「一句话结论」节(也没有任何摘要来源声明里的节标记)
LEGACY_BLOCKED_BODY = f"# RETURN — {TASK}\n\n## 阻塞原因\n- 环境不可用, 未动产品仓\n\n## 补齐所需\n- 开通工作树写权限\n"


def _cli(argv: list[str]) -> tuple[int, Any]:
    """真实 CLI 入口(aipos_cli.main, 不连门; 推导出的命令去掉首词 lybra 后同样走此入口)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    text = out.getvalue()
    assert int(rc or 0) in (0, 1, 2, 4), f"rc={rc} out={text[:400]} err={err.getvalue()[:400]}"  # 4 = artifact_invalid(入口自报)
    return int(rc or 0), json.loads(text)


def _next(gov: Path) -> dict[str, Any]:
    rc, data = _cli(["next", "--task-id", TASK, "--workspace-root", str(gov), "--json"])
    assert rc == (0 if data.get("derivable") else 1), data  # 0 = 可推导, 1 = 不可推导(artifact_invalid / blocked 停)
    return data


def _ingest_dry_run(gov: Path) -> dict[str, Any]:
    rc, data = _cli(["artifact", "ingest", "--task-id", TASK, "--kind", "return", "--dry-run", "--json", "--workspace-root", str(gov)])
    assert data["exit_code"] == rc, data
    return data


class Rig(NamedTuple):
    gov: Path
    product_repo: Path
    sha: str
    tree: str


def _rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report_fm: dict[str, Any], *, body: str = LEGACY_BLOCKED_BODY) -> Rig:
    """分仓夹具: 产品仓(无 project.json)+ 治理根(project.json 声明具名仓)→ claimed 代码卡(lane.repo)→ claim 记录 → 卡分支提交 → RETURN.md。"""
    monkeypatch.delenv("LYBRA_CONNECTION_JSON", raising=False)
    monkeypatch.delenv("AIPOS_WORKSPACE_ROOT", raising=False)
    product_repo = f323._init_product_repo(tmp_path)
    gov = f323._init_gov_with_repos(tmp_path, product_repo)
    f323._make_code_card(gov, TASK, queue="claimed")
    f323._write_claim_record(gov, TASK, f323.EXEC_INSTANCE)
    sha, tree = f323._create_card_branch_with_commit(product_repo, TASK)
    meta = {"commit_sha": sha, "tree_hash": tree, "branch": f"card/{TASK}", **report_fm}
    _write(gov / "task_cards" / TASK / "RETURN.md", _fm(meta, body))
    assert not (product_repo / "project.json").exists() and (gov / "project.json").is_file()  # 治理根 ≠ 产品仓
    return Rig(gov=gov, product_repo=product_repo, sha=sha, tree=tree)


def _write_blocked_return_record(rig: Rig) -> Path:
    """门交回记录(board_adapter._mcp_return_record_plan 同形: 报告声明的 outcome 写进记录 record_field)。"""
    return_id = f"return_{TASK}_20261222_090000_{f323.EXEC_INSTANCE}"
    meta = {"record_type": "return_record", "event_type": "mcp_queue_return", "return_id": return_id, "task_id": TASK,
            "actor": f323.EXEC_INSTANCE, "canonical_agent_instance": f323.EXEC_INSTANCE, "owner_policy_ref": f323.POLICY_ID,
            "return_outcome": "blocked",
            "artifact_subject": {"commit_sha": rig.sha, "tree_hash": rig.tree, "branch": f"card/{TASK}"}}
    path = rig.gov / "5_tasks" / "records" / "returns" / TASK / f"{return_id}.md"
    _write(path, _fm(meta, f"# Return: {TASK}\n\nblocked.\n"))
    return path


def _fm_read(content: str) -> dict[str, Any]:
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    meta, _body, _warnings = parse_markdown_frontmatter(content)
    return dict(meta or {})


def _records(gov: Path, kind: str) -> list[Path]:
    base = gov / "5_tasks" / "records" / kind / TASK
    return sorted(p for p in base.iterdir() if p.is_file()) if base.is_dir() else []


# ---------------------------------------------------------------------------
# 正向: 旧版阻塞稿从真实 next 入口一路 交回 → block 转移(不派审 / 不合入 / 不结案)
# ---------------------------------------------------------------------------

class TestBlockedLegacyReportThroughRealEntry:
    def test_next_return_then_block_transfer_never_audit_merge_close(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        rig = _rig(tmp_path, monkeypatch, {"outcome": "blocked", "summary": BLOCKED_SUMMARY})
        gov = rig.gov
        init_governance_repo(gov)  # block 转移经 queue_writers 落账(治理仓 git), 远端 = 夹具本地裸仓

        d = _next(gov)
        assert d["derivable"] is True and d["verb"] == "lybra_queue_return_dry_run", d
        assert d.get("action") is None and "artifact ingest" in d["command"] and "--kind return" in d["command"]

        ingest = _ingest_dry_run(gov)
        assert ingest["ok"] is True and ingest["category"] == "DRY_RUN", ingest
        assert f'--result-summary "{BLOCKED_SUMMARY}"' in ingest["command"]  # 交回记录 result_summary = frontmatter summary

        _write_blocked_return_record(rig)
        d = _next(gov)
        assert d["derivable"] is True and d["verb"] == "lybra_queue_block" and "queue block --task-id" in d["command"], d
        assert BLOCKED_SUMMARY in d["command"]  # block 事由带阻塞摘要
        rc, blocked = _cli(shlex.split(d["command"])[1:] + ["--json"])
        assert rc == 0, blocked
        card = gov / "5_tasks" / "queue" / "blocked" / f"{TASK.lower()}.md"
        fm = nr._read_frontmatter(card)
        assert fm["status"] == "blocked" and fm["needs_owner"] is True and fm["owner_reason"] == "beyond_authority"
        assert not (gov / "5_tasks" / "queue" / "claimed" / f"{TASK.lower()}.md").exists()

        d = _next(gov)
        assert d["derivable"] is False and d["action"]["type"] == "return_blocked", d
        assert "queue reopen --task-id" in d["suggested_action"]
        for kind in ("audit_dispatches", "audit_verdicts", "finalizations", "closures"):
            assert not _records(gov, kind), f"阻塞交回不得派审 / 合入 / 结案: {kind}"
        assert len(_records(gov, "returns")) == 1

    def test_summary_decision_is_single_sourced(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """就绪判定 / 摘要提取 / artifact ingest 同读 return_summary_status; 其余入口不再各写一份回退。"""
        gov = _rig(tmp_path, monkeypatch, {"outcome": "blocked", "summary": BLOCKED_SUMMARY}).gov
        status = nr.return_summary_status(gov, TASK)
        assert status["summary"] == BLOCKED_SUMMARY and status["error"] == "" and status["submitted"] is True
        assert nr._check_return_artifact(gov, TASK) is True and nr._extract_return_summary(gov, TASK) == BLOCKED_SUMMARY
        from tools.aipos_cli.artifact_ingest import validate_task_artifact

        assert validate_task_artifact(TASK, gov)["ok"] is True
        # F327 两处重复回退已删: artifact ingest 不再自判占位(只读 return_summary_status); 推导核交回步不再自读 frontmatter summary
        ai_src = Path(nr.__file__).with_name("artifact_ingest.py").read_text(encoding="utf-8")
        assert 'summary_view = return_summary_status(workspace_root, task_id)' in ai_src and "_is_placeholder_value as _is_ph" not in ai_src
        assert "_ret_fm_summary" not in Path(nr.__file__).read_text(encoding="utf-8")


class TestBlockedReturnSummaryJudgement:
    """blocked_return_summary 判定矩阵: 只有「outcome 显式 blocked + summary 非空非占位」放行, 其余一律 None(不放宽)。"""

    @pytest.mark.parametrize("report_fm, expected", [
        ({"outcome": "blocked", "summary": BLOCKED_SUMMARY}, BLOCKED_SUMMARY),
        ({"outcome": "blocked", "summary": "  BLOCK: x  "}, "BLOCK: x"),
        ({}, None),
        (None, None),
        ({"summary": BLOCKED_SUMMARY}, None),  # outcome 缺省 = done
        ({"outcome": "done", "summary": BLOCKED_SUMMARY}, None),
        ({"outcome": "partial", "summary": BLOCKED_SUMMARY}, None),  # 非法值: 产物入口另拒(INGEST_RETURN_OUTCOME_INVALID), 这里不猜
        ({"outcome": "Blocked", "summary": BLOCKED_SUMMARY}, BLOCKED_SUMMARY),  # AIPOS-F351: 大小写不再敏感
        ({"outcome": "blocked", "summary": ""}, None),
        ({"outcome": "blocked", "summary": "   "}, None),
        ({"outcome": "blocked"}, None),
        ({"outcome": "blocked", "summary": "(待填写一句话结论)"}, None),
        ({"outcome": "blocked", "summary": "<一句话结论>"}, None),
    ])
    def test_matrix(self, report_fm: dict[str, Any] | None, expected: str | None) -> None:
        assert nr.blocked_return_summary(report_fm) == expected

    @pytest.mark.parametrize("placeholder", ["(待填写一句话结论)", "<一句话结论>", "(待填写)", "<占位>"])
    def test_frontmatter_value_containing_marker_text_is_not_a_body_summary(self, placeholder: str) -> None:
        """节标记只在正文找: frontmatter 值自身含「一句话结论」文字不算摘要节(否则占位稿会把它后面的 frontmatter 行当摘要)。"""
        content = _fm({"commit_sha": "ab" * 20, "tree_hash": "cd" * 20, "branch": f"card/{TASK}", "outcome": "blocked",
                       "summary": placeholder}, LEGACY_BLOCKED_BODY)
        assert nr.extract_return_summary_text(content) is None and nr.blocked_return_summary(_fm_read(content)) is None
        with_section = _fm({"summary": placeholder}, f"# RETURN\n\n## 一句话结论\n\n真正的一句话。\n\n## 阻塞原因\n- x\n")
        assert nr.extract_return_summary_text(with_section) == "真正的一句话"
        unterminated = f"---\nsummary: {placeholder}\n## 一句话结论\n正文\n"
        assert nr.extract_return_summary_text(unterminated) is None


# ---------------------------------------------------------------------------
# 反向: 既有拒绝逐项守住(零放宽)——同一旧版正文, 只改报告 frontmatter / 声明
# ---------------------------------------------------------------------------

def _assert_rejected(gov: Path, *, ingest_category: str, next_hint: str, summary_usable: bool = False) -> None:
    d = _next(gov)
    assert d["derivable"] is False and d["action"]["type"] == "artifact_invalid", d
    assert any(next_hint in m for m in d["missing_records"]), d["missing_records"]
    assert d["verb"] == "lybra_queue_return_dry_run" and "queue return" not in d["command"]
    ingest = _ingest_dry_run(gov)
    assert ingest["ok"] is False and ingest["category"] == ingest_category, ingest
    assert nr._check_return_artifact(gov, TASK) is summary_usable
    assert (nr.return_summary_status(gov, TASK)["summary"] is not None) is summary_usable
    assert not _records(gov, "returns")  # 没有交回记录, 自然也到不了 block 转移


@pytest.mark.parametrize("report_fm, ingest_category, next_hint", [
    pytest.param({"summary": BLOCKED_SUMMARY}, "INGEST_SUMMARY_MISSING", "摘要", id="outcome-missing-default-done"),
    pytest.param({"outcome": "done", "summary": BLOCKED_SUMMARY}, "INGEST_SUMMARY_MISSING", "摘要", id="outcome-done"),
    pytest.param({"outcome": "partial", "summary": BLOCKED_SUMMARY}, "INGEST_RETURN_OUTCOME_INVALID", "摘要", id="outcome-illegal"),
    pytest.param({"outcome": "blocked", "summary": ""}, "INGEST_SUMMARY_MISSING", "摘要", id="summary-empty"),
    pytest.param({"outcome": "blocked", "summary": "(待填写一句话结论)"}, "INGEST_SUMMARY_MISSING", "摘要", id="summary-skeleton-placeholder"),
    pytest.param({"outcome": "blocked", "summary": "<一句话结论>"}, "INGEST_SUMMARY_MISSING", "摘要", id="summary-angle-placeholder"),
    pytest.param({"outcome": "blocked"}, "INGEST_SUMMARY_MISSING", "摘要", id="summary-key-missing"),
])
def test_reverse_frontmatter_variants_keep_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     report_fm: dict[str, Any], ingest_category: str, next_hint: str) -> None:
    gov = _rig(tmp_path, monkeypatch, report_fm).gov
    strict_gate(gov)
    _assert_rejected(gov, ingest_category=ingest_category, next_hint=next_hint)


def test_reverse_required_frontmatter_missing_keeps_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """blocked + 摘要可用, 但必填三键缺 commit_sha → 仍 artifact_invalid / INGEST_FRONTMATTER_MISSING(回退只放行摘要, 不放行必填)。"""
    gov = _rig(tmp_path, monkeypatch, {"outcome": "blocked", "summary": BLOCKED_SUMMARY}).gov
    strict_gate(gov)
    path = gov / "task_cards" / TASK / "RETURN.md"
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines(keepends=True) if not ln.startswith("commit_sha:")]
    path.write_text("".join(lines), encoding="utf-8")
    assert nr.return_summary_status(gov, TASK)["summary"] == BLOCKED_SUMMARY  # 摘要本身可用
    _assert_rejected(gov, ingest_category="INGEST_FRONTMATTER_MISSING", next_hint="commit_sha", summary_usable=True)


def test_reverse_summary_source_declaration_unavailable_keeps_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """声明来源不可用(fail-closed)时 blocked 回退也不生效: 摘要 None, 事由 = 声明不可用原文(带出口), 不回落 frontmatter summary。"""
    gov = _rig(tmp_path, monkeypatch, {"outcome": "blocked", "summary": BLOCKED_SUMMARY}).gov
    strict_gate(gov)
    pj = gov / "project.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    data["return_summary_source"] = {"frontmatter_keys": "summary"}  # 须为字符串列表 → RETURN_SUMMARY_SOURCE_INVALID
    pj.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    status = nr.return_summary_status(gov, TASK)
    assert status["summary"] is None and "摘要来源声明不可用" in status["error"] and "set-return-summary" in status["error"]
    _assert_rejected(gov, ingest_category="INGEST_SUMMARY_MISSING", next_hint="摘要来源声明不可用")


def test_reverse_declared_frontmatter_key_takes_precedence_without_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """项目声明 frontmatter_keys=[summary] 后, done 交回的 frontmatter summary 照常是摘要来源(既有 F148 行为, 与 blocked 回退无关)。"""
    gov = _rig(tmp_path, monkeypatch, {"outcome": "done", "summary": BLOCKED_SUMMARY}).gov
    pj = gov / "project.json"
    data = json.loads(pj.read_text(encoding="utf-8"))
    data["return_summary_source"] = {"frontmatter_keys": ["summary"]}
    pj.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    d = _next(gov)
    assert d["derivable"] is True and d["verb"] == "lybra_queue_return_dry_run", d
    assert _ingest_dry_run(gov)["ok"] is True and nr.return_summary_status(gov, TASK)["source"]["declared"] is True
