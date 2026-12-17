"""AIPOS-F247 — history & audit: `lybra history search` + the board page (same search, same index, same expanded content).

Rig = temporary HOME (the index lives under it, never in a governance root) + temporary home root with two projects built through
product commands (`lybra project new`, `lybra project freeze-legacy`): a customer-shaped project with two enrolled advisors, closed
cards carrying gate-shaped return / verdict / closure records, report files and an audit card, one frozen manual-era card; and a
second project. Project / instance / card names are rig values (the product hard-codes none). The board runs in a thread of the test
process and is shut down afterwards. No real credential, no real governance root, no real gate.

AIPOS-F314 (Phase 5-3): the board under web/ has been removed entirely, so the history page cases (page = same search result, expanded
content over the page, project page links, page budget / declarations, credential masking on the page) were removed with it. Kept: the
`lybra history search` CLI cases and the index cases (racy window, incremental rebuild and freshness, truth record keeps only the
card's own truth); the credential-masking case is driven by the rig (CLI output / search / index) instead of the page (返工 1 件③①-1).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import _write, init_governance_repo  # noqa: E402  - single source of rig helpers
from test_aipos_f171_roadmap_board_readonly import _cli  # noqa: E402
from test_aipos_f246_board_home import _enroll  # noqa: E402  — 信封登记构件(AIPOS-F314: 页面文本守卫 visible_text / forbidden_hits 已随看板删除)

C, O = "f247-cust", "f247-other"  # rig project names
ADV_X, ADV_Y, ADV_O = f"advisor-x.{C}.h1", f"advisor-y.{C}.h1", f"advisor.{O}.h1"
DAY = 86400


def _show(text: str) -> None:
    print(text, flush=True)


def _ok(rc_out) -> None:
    rc, out, err = rc_out
    assert rc == 0, out + err


def _age(path: Path, days: float) -> None:
    moment = time.time() - days * DAY
    os.utime(path, (moment, moment))


def _card(gov: Path, project: str, state: str, task_id: str, *, title: str, created_by: str, body: str = "", **extra) -> Path:
    from tools.aipos_cli.record_writer import render_markdown
    from tools.aipos_cli.task_loader import queue_root_for

    meta = {"task_id": task_id, "title": title, "project": project, "status": state, "task_mode": extra.pop("task_mode", "code"),
            "created_by": created_by, "created_at": "2026-10-01T00:00:00Z", **extra}
    path = queue_root_for(gov) / state / f"{task_id.lower()}.md"
    _write(path, render_markdown(meta, f"# {task_id}\n\n{body}\n"))
    return path


def _record(gov: Path, kind: str, task_id: str, name: str, meta: dict, body: str = "") -> Path:
    from tools.aipos_cli.record_writer import record_dir, render_markdown

    path = record_dir(gov, kind, task_id) / name
    _write(path, render_markdown(meta, body or f"# {name}\n"))
    return path


def _closed(gov: Path, project: str, task_id: str, *, title: str, owner: str, goal: str, summary: str, audit: str,
            verdicts: tuple[str, ...] = ("PASS",), days: float = 1.0, evidence: str | None = "python3 verify.py --offline",
            rework: list | None = None) -> None:
    """One closed business card the way the gate leaves it: card in completed/, return record + RETURN.md, verdict records (+ audit
    report with the runtime evidence section), closure record aged `days` (the closing time = its mtime, board_home.closed_at)."""
    from tools.aipos_cli.next_resolver import default_return_file, verdict_artifact_dir

    extra = {"rework_rounds": rework} if rework else {}
    _card(gov, project, "completed", task_id, title=title, created_by=owner, body=f"一句话:{goal}", **extra)
    ret = default_return_file(gov, task_id)
    _write(ret, f"---\ncommit_sha: abc\n---\n# {task_id} RETURN\n\n## 一句话结论\n\n{summary}\n第二行接着说完。\n\n## 证据\n\n- ok\n")
    _record(gov, "returns", task_id, f"return_{task_id}_20261020_000000_exec.md",
            {"record_type": "return_record", "task_id": task_id, "returned_at": "2026-10-20T00:00:00Z",
             "completion_report_ref": ret.relative_to(gov).as_posix()})
    for n, verdict in enumerate(verdicts, 1):
        report = verdict_artifact_dir(gov, f"{task_id}R{n if n > 1 else ''}") / "RETURN.md"
        section = (f"## 独立运行证据\n\n```json\n" + json.dumps([{"command": evidence, "exit_code": 0, "worktree": "/w"}]) + "\n```\n"
                   if evidence else "## 独立运行证据\n\n真机录屏 + 日志核对\n")
        _write(report, f"# audit\n\n## 审计结论\n\n裁决: {verdict} — {audit} 第 {n} 轮\n\n{section}")
        _record(gov, "audit_verdicts", task_id, f"verdict_{task_id}_2026102{n}_000000_audit.md",
                {"record_type": "audit_verdict_record", "verdict": verdict, "verdict_id": f"verdict_{task_id}_{n}",
                 "reviewed_task_id": task_id, "verdict_at": f"2026-10-2{n}T00:00:00Z", "findings_summary_present": False,
                 "report_source_ref": report.relative_to(gov).as_posix(), "evidence_refs": [report.relative_to(gov).as_posix()]})
    closure = _record(gov, "closures", task_id, f"close_{task_id}_20261025_000000_exec.md", {"record_type": "closure", "task_id": task_id})
    _age(closure, days)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli import project_upgrade as _pu  # AIPOS-F314 返工 1: clear_badge_cache 随看板升级页删除, 夹具直接清缓存

    _pu._BADGE_CACHE.clear()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT",
                "LYBRA_WORKSPACE_ROOT", "LYBRA_DRIVER_INSTANCE", "USER"):
        monkeypatch.delenv(var, raising=False)
    hroot = home / "lybra-home"
    for name, actor in ((C, ADV_X), (O, ADV_O)):
        _ok(_cli("project", "new", name, "--home-root", str(hroot), "--actor", actor))
    gc, go = hroot / C, hroot / O
    _enroll(gc, [ADV_X, ADV_Y], owner=True)
    _enroll(go, [ADV_O], owner=False)
    _closed(gc, C, "X-10", title="X-10 Android 维修直连打通解绑再绑定控锁", owner=ADV_X, goal="修正绑定握手, 解绑后能再绑定",
            summary="解绑再绑定离线跑通, 两边基线 0 失败", audit="七条验收独立核验通过", days=2)
    _closed(gc, C, "X-11", title="X-11 Signed package build", owner=ADV_X, goal="正式签名包构建核验",
            summary="签名包构建成功, 证书一致", audit="独立重跑构建通过", verdicts=("FAIL", "PASS"), days=40,
            rework=[{"round": 1, "focus_items": ["证据不全: 缺签名证书指纹"], "created_at": "2026-10-21T00:00:00Z"}])
    _closed(gc, C, "Y-20", title="Y-20 Web 登录凭据轮换", owner=ADV_Y, goal="凭据按名引用, 轮换后看板可登录",
            summary="凭据轮换完成", audit="轮换核验通过", days=3, evidence=None)
    _card(gc, C, "completed", "X-10R", title="Audit X-10", created_by="gate_derivation", task_mode="audit", reviewed_task_id="X-10")
    _card(gc, C, "claimed", "L-1", title="L-1 人工期解绑方案调研", created_by=ADV_X, body="一句话:人工期调研解绑流程")
    _card(gc, C, "claimed", "X-12", title="X-12 still in flight 解绑", created_by=ADV_X)
    _closed(go, O, "O-1", title="O-1 Other project 签名 note", owner=ADV_O, goal="other goal", summary="other done", audit="ok", days=5,
            evidence="mysql --password=" + "Zq7" + "Kw9mPlq4 -u root")  # a credential-shaped value (built here, not a secret)
    init_governance_repo(hroot)
    _ok(_cli("project", "freeze-legacy", "--workspace-root", str(gc), "--task-ids", "L-1", "--reason", "manual-gate era (rig)",
             "--actor", ADV_X, "--confirm"))
    return {"home": hroot, "gc": gc, "go": go, "tmp": tmp_path, "user_home": home}


def _search_json(rig, *argv: str) -> tuple[int, dict]:
    rc, out, err = _cli("history", "search", *argv, "--home-root", str(rig["home"]), "--json")
    assert rc in (0, 1), out + err
    return rc, json.loads(out)


# ===========================================================================
# item 1: CLI search (AND, Chinese substring, filters, audit cards folded in, legacy)
# ===========================================================================

def test_item1_cli_keywords_and_filters(rig):
    rc, res = _search_json(rig, "解绑", "再绑定")
    _show(f"[item1 CLI 解绑 再绑定] rc={rc} ids={[r['task_id'] for r in res['results']]} total={res['total']}")
    assert rc == 0 and [r["task_id"] for r in res["results"]] == ["X-10"]  # AND: L-1 / X-12 carry 解绑 only; X-12 is in flight
    hit = res["results"][0]
    assert hit["project"] == C and hit["owner"] == ADV_X and hit["verdict_key"] == "pass" and hit["audit"]["rounds"] == 1
    assert hit["done"] == "解绑再绑定离线跑通, 两边基线 0 失败 第二行接着说完"  # folded one-sentence summary (paragraph mode)
    assert hit["verification"]["entries"] == [{"command": "python3 verify.py --offline", "exit_code": 0}]
    assert "七条验收独立核验通过" in hit["audit"]["summary"] and hit["audit"]["rejected"] is False
    rc, res = _search_json(rig, "SIGNED")  # case-insensitive
    assert [r["task_id"] for r in res["results"]] == ["X-11"]
    assert res["results"][0]["audit"]["rejected"] is True and res["results"][0]["audit"]["reject_reason"] == "证据不全: 缺签名证书指纹"
    assert res["results"][0]["audit"]["rounds"] == 2 and res["results"][0]["verdict_key"] == "pass"
    rc, res = _search_json(rig, "签名")
    assert sorted(r["task_id"] for r in res["results"]) == ["O-1", "X-11"]
    rc, res = _search_json(rig, "签名", "--project", O)
    assert [r["task_id"] for r in res["results"]] == ["O-1"]
    rc, res = _search_json(rig, "--advisor", ADV_Y)
    assert [r["task_id"] for r in res["results"]] == ["Y-20"]
    rc, res = _search_json(rig, "--rejected-once")
    assert [r["task_id"] for r in res["results"]] == ["X-11"]
    rc, res = _search_json(rig, "--since", "30d")
    assert "X-11" not in [r["task_id"] for r in res["results"]] and "X-10" in [r["task_id"] for r in res["results"]]
    rc, res = _search_json(rig, "解绑", "--legacy", "only")
    assert [r["task_id"] for r in res["results"]] == ["L-1"] and res["results"][0]["legacy"] is True
    assert res["results"][0]["verdict_key"] == "legacy"
    rc, res = _search_json(rig, "解绑", "--legacy", "exclude")
    assert [r["task_id"] for r in res["results"]] == ["X-10"]
    rc, res = _search_json(rig)
    ids = [r["task_id"] for r in res["results"]]
    _show(f"[item1 no keywords, newest first] {ids}")
    assert "X-10R" not in ids and "X-12" not in ids  # audit card folded into the reviewed card; in-flight card is not history
    assert ids == ["X-10", "Y-20", "O-1", "X-11", "L-1"]  # closing time (closure record) newest first; no closing date (manual era) last
    rc, out, err = _cli("history", "search", "没有这个词", "--home-root", str(rig["home"]))
    _show(f"[item1 no result raw] rc={rc}\n{out}")
    assert rc == 1 and "换个说法" in out
    rc, out, err = _cli("history", "search", "x", "--since", "yesterday", "--home-root", str(rig["home"]))
    assert rc == 2 and "--since" in err
    rc, out, err = _cli("history", "search", "x", "--project", "nope", "--home-root", str(rig["home"]))
    assert rc == 2 and C in err
    rc, out, err = _cli("history", "search", "解绑", "再绑定", "--home-root", str(rig["home"]))
    _show(f"[item1 CLI text raw]\n{out}")
    assert rc == 0 and "X-10" in out and "做了什么: 解绑再绑定离线跑通" in out and "审计: 审计通过, 共 1 轮" in out


def test_credential_values_masked_in_history(rig):
    """Report text shown by the history CLI passes the ingest credential judgement (artifact_ingest.credential_redact = credential_hits'
    matcher): the value is masked, and the index only holds the masked text (searching the value finds nothing).
    AIPOS-F314 返工 1(件③①-1): 原用例驱动方为看板 board 夹具(页面断言随 web/ 删除), 现以 rig 夹具驱动, 保留 CLI / 数据层三条打码断言。"""
    value = "Zq7" + "Kw9mPlq4"
    rc, res = _search_json(rig, "--project", O)
    cmd = res["results"][0]["verification"]["entries"][0]["command"]
    _show(f"[credential mask] {cmd}")
    assert value not in cmd and "[已打码]" in cmd and "--password=" in cmd
    rc, res = _search_json(rig, value)
    assert rc == 1 and res["total"] == 0
    from tools.aipos_cli.history_search import index_path

    assert value not in index_path(O, rig["go"]).read_text(encoding="utf-8")


# ===========================================================================
# item 4: the index (disposable, outside the governance root, incremental by truth identity) + freshness
# ===========================================================================

def test_item4_racy_window_not_kept(rig):
    """Production racy window (2 s, AIPOS-F245 judgement): truth written a moment ago is used for this search but not kept in the
    index (the next search derives those cards again) — a same-tick rewrite can never be served stale."""
    from tools.aipos_cli.history_search import search

    first = search(rig["home"], ["签名"])
    second = search(rig["home"], ["签名"])
    one, two = ({i["project"]: i for i in r["index"]} for r in (first, second))
    _show(f"[item4 racy window: fixture just written] first={one[C]} second={two[C]}")
    assert [r["task_id"] for r in first["results"]] == [r["task_id"] for r in second["results"]] == ["O-1", "X-11"]
    assert two[C]["rebuilt"] == two[C]["cards"] and two[C]["reused"] == 0


def test_item4_index_rebuild_incremental_and_fresh(rig, monkeypatch):
    from tools.aipos_cli import frontmatter
    from tools.aipos_cli.history_search import index_dir, search

    monkeypatch.setattr(frontmatter, "_FILE_CACHE_RACY_WINDOW_NS", 0)  # the fixture files were written a moment ago (see above)
    first = search(rig["home"], ["签名"])
    idx = {i["project"]: i for i in first["index"]}
    _show(f"[item4 cold] {idx}")
    assert idx[C]["rebuilt"] == idx[C]["cards"] and idx[C]["reused"] == 0 and idx[C]["rebuilt_reason"] == "absent"
    for i in idx.values():
        path = Path(i["path"])
        assert path.is_file() and path.parent == index_dir() and rig["home"] not in path.parents  # never in a governance root
        assert str(rig["user_home"]) in str(path)
    warm = search(rig["home"], ["签名"])
    widx = {i["project"]: i for i in warm["index"]}
    _show(f"[item4 warm] {widx} took_ms={warm['took_ms']}")
    assert widx[C]["rebuilt"] == 0 and widx[C]["reused"] == widx[C]["cards"] and warm["took_ms"] < 1000
    # a new closed card in the truth: the very next search sees it, only that card is derived
    _closed(rig["gc"], C, "X-30", title="X-30 签名 newly closed", owner=ADV_X, goal="g", summary="新结案的签名卡", audit="ok", days=0.5)
    fresh = search(rig["home"], ["签名"])
    fidx = {i["project"]: i for i in fresh["index"]}
    _show(f"[item4 after new closed card] ids={[r['task_id'] for r in fresh['results']]} index={fidx[C]}")
    assert "X-30" in [r["task_id"] for r in fresh["results"]] and fidx[C]["rebuilt"] == 1
    # a new verdict record for an indexed card: only that card is derived again
    from tools.aipos_cli.record_writer import record_dir

    _record(rig["gc"], "audit_verdicts", "X-10", "verdict_X-10_20261029_000000_audit.md",
            {"record_type": "audit_verdict_record", "verdict": "PASS_WITH_NOTES", "verdict_id": "verdict_X-10_9",
             "verdict_at": "2026-10-29T00:00:00Z"})
    assert record_dir(rig["gc"], "audit_verdicts", "X-10").is_dir()
    again = search(rig["home"], ["解绑", "再绑定"])
    aidx = {i["project"]: i for i in again["index"]}
    assert aidx[C]["rebuilt"] == 1 and again["results"][0]["audit"]["rounds"] == 2 and again["results"][0]["verdict_key"] == "pass_with_notes"
    # delete the index: the next search rebuilds it
    for i in again["index"]:
        Path(i["path"]).unlink()
    rebuilt = search(rig["home"], ["签名"])
    ridx = {i["project"]: i for i in rebuilt["index"]}
    _show(f"[item4 after delete] {ridx[C]}")
    assert ridx[C]["rebuilt"] == ridx[C]["cards"] and [r["task_id"] for r in rebuilt["results"]] == [r["task_id"] for r in fresh["results"]]
    # a corrupt index is just rebuilt (it is a derived cache), the reason is reported
    Path(ridx[C]["path"]).write_text("{not json", encoding="utf-8")
    from tools.aipos_cli import history_search

    history_search._LOADED.clear()
    broken = search(rig["home"], ["签名"])
    bidx = {i["project"]: i for i in broken["index"]}
    assert bidx[C]["rebuilt"] == bidx[C]["cards"] and str(bidx[C]["rebuilt_reason"]).startswith("JSONDecodeError")
    # a card moved out of the closed directory (reopened) disappears from history
    from tools.aipos_cli.task_loader import queue_root_for

    src = queue_root_for(rig["gc"]) / "completed" / "x-30.md"
    src.rename(queue_root_for(rig["gc"]) / "claimed" / "x-30.md")
    gone = search(rig["home"], ["签名"])
    assert "X-30" not in [r["task_id"] for r in gone["results"]]


def test_item4_truth_record_keeps_only_the_cards_own_truth(rig):
    """The per-card fingerprint (task_loader.truth_record, the F245 recorder) keeps governance-root truth only: not other cards'
    queue files, not queue directory listings, not project.json (project settings are the index header)."""
    from tools.aipos_cli.history_search import _keep_truth, card_entry
    from tools.aipos_cli.task_loader import find_task_card, queue_root_for, task_card_lookup_scope, truth_record
    from tools.aipos_cli.workspace_config import project_json_path

    gc = rig["gc"]
    path, state = find_task_card(gc, "X-10")
    with task_card_lookup_scope(gc):
        entry, truth = truth_record(lambda: card_entry(gc, path, state), keep=_keep_truth(gc, queue_root_for(gc), path, project_json_path(gc)))
    paths = [p for p, _m, _i in truth["stats"]]
    _show(f"[item4 truth of X-10] refused={truth['refused']} paths={paths}")
    assert truth["refused"] is None and str(path) in paths
    assert not any(p.startswith(str(queue_root_for(gc))) and p != str(path) for p in paths)
    assert str(project_json_path(gc)) not in paths and all(p.startswith(str(gc)) for p in paths)
    assert any("/returns/X-10" in p for p in paths) and any("/audit_verdicts/X-10" in p for p in paths)


# ===========================================================================
# items 2 / 3 / 4 (move) board history page = CLI result, expanded content over the page, project page links,
# page budget / declarations, credential masking on the page — AIPOS-F314: the board under web/ has been removed entirely, so
# these page-level cases were removed with it (the CLI search and the index are still covered above).
# ===========================================================================
