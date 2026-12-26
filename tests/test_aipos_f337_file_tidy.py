"""AIPOS-F337 — 存量文件整理 `lybra project tidy list|move|clean|undo`。

靶场全部在 tmp_path: 自建治理仓(带裸仓远端)+ 自建草稿根; lybra 与 chris 两种项目形态各走一遍; 时间只用过去的真实日期。
① 完整一轮: 预演零写入 → 归位(内容一致、历史可追、同一提交)→ 旧路径查得到新位置(where / 历史查询 / 产品读报告)→ 不再列出 → 整批退回复原。
② 中断续做: 移到一半被打断, 再确认一次做完剩下的并补上落账; 移完没落账的也补得上。
③ 反向: 正式记录、被引用、在途卡文件与引用、归属不明、有改动、未提交、未推送、目标同名(预演前 / 预演后)、会丢历史、内容变化、摘要不符, 均不误动。
④ 清理: 只删可清的; 点名须 Owner 依据; 交付物与授权点名也删不掉; 工作目录判定与临时目录清理一致。⑤ 子项目筛选。⑥ 声明与护栏。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from test_aipos_f187_kickoff_worktree_cleanup import _cli, _show, _write  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import _git  # noqa: E402
from tools.aipos_cli import file_tidy as ft  # noqa: E402
from tools.aipos_cli import moved_files as mf  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402

ADV_A, ADV_B = "advisor-lantu.demo.host-a", "advisor-lixiang.demo.host-a"
SHAPES = {
    "lybra": {"return_root": "task_cards", "task_cards_root": "task_cards"},
    "chris": {"return_root": "5_tasks/records/returns", "verdict_root": "5_tasks/records/audit_verdicts", "task_cards_root": "5_tasks/records/returns"},
}
HANDOFF = "governance/lantu/2026-03-01-worker-handoff.md"
RESEARCH = "governance/platform-assessment-20260302.md"
NEW_HANDOFF = "governance/handoff/lantu/2026-03-01-worker-handoff.md"
NEW_RESEARCH = "governance/research/platform-assessment-20260302.md"


class Site:
    def __init__(self, tmp: Path, shape: str = "lybra") -> None:
        self.tmp, self.gov, self.drafts = tmp, tmp / "gov", tmp / "drafts"
        self.drafts.mkdir()
        self.put("project.json", json.dumps({"project": "demo", "paths": {**SHAPES[shape], "scratch_root": str(self.drafts)}}))
        self.put(".gitignore", "/task_cards/\n/5_tasks/task_cards/\n*.log\n")
        self.put("AGENTS.md", "# 契约\n")
        self.card("LANTU-1", "completed")
        self.card("HBLX-1", "completed", owner=ADV_B)
        self.card("LANTU-9", "claimed")
        self.put(HANDOFF, "---\nstatus: done\n---\n# 交接\n")
        self.put(RESEARCH, "# 没有 frontmatter 的旧研究\n")
        self.put("governance/roadmap.md", "---\nstatus: live\n---\n# 常用文档\n")

    def put(self, rel: str, body: str = "x\n") -> Path:
        _write(self.gov / rel, body)
        return self.gov / rel

    def card(self, task_id: str, state: str, owner: str = ADV_A, body: str = "") -> None:
        meta = {"task_id": task_id, "status": state, "task_mode": "code", "created_by": owner, "created_at": "2026-01-02T00:00:00Z",
                **({"completed_at": "2026-02-01T00:00:00Z"} if state == "completed" else {})}
        lines = "\n".join(f"{k}: {json.dumps(v)}" for k, v in meta.items())
        self.put(f"5_tasks/queue/{state}/{task_id.lower()}.md", f"---\n{lines}\n---\n\n# {task_id}\n{body}\n")

    def start(self) -> "Site":
        init_governance_repo(self.gov)
        return self

    def commit(self, *, push: bool = True) -> None:
        _git(self.gov, "add", "-A")
        _git(self.gov, "commit", "-q", "-m", "more")
        if push:
            _git(self.gov, "push", "-q")

    def run(self, *argv: str, rc: int | None = 0) -> str:
        code, out, err = _cli("project", "tidy", *argv, "--workspace-root", str(self.gov))
        assert rc is None or code == rc, f"{argv}: rc={code}\n{out}\n{err}"
        return out + err

    def list(self, *argv: str) -> dict[str, dict]:
        return {i["path"]: i for i in json.loads(self.run("list", "--json", *argv))["items"]}

    def digest(self, *argv: str) -> str:
        return json.loads(self.run(*argv, "--json"))["digest"]

    def do(self, *argv: str, rc: int | None = 0) -> str:
        return self.run(*argv, "--confirm", self.digest(*argv), "--actor", "advisor.x", rc=rc)

    def files(self) -> dict[str, str]:
        """业务文件(不含产品新写的记录与 .git)的内容摘要。"""
        return {rel: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(self.gov.rglob("*"))
                if p.is_file() and not (rel := p.relative_to(self.gov).as_posix()).startswith((".git/", "5_tasks/records/file_tidies/",
                                                                                               "5_tasks/records/scratch_cleanups/"))}


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        _git(tmp_path, "config", "--global", key, value)
    return Site(tmp_path)


def _runs(site: Site) -> list[str]:
    return sorted(p.stem for p in (site.gov / "5_tasks/records/file_tidies").rglob("*.md") if not p.stem.endswith("_result"))


# ---------------------------------------------------------------------------
# ① 完整一轮
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("shape", ["lybra", "chris"])
def test_full_round_moves_resolves_and_undoes(tmp_path, monkeypatch, shape):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    for key, value in (("user.name", "t"), ("user.email", "t@t")):
        _git(tmp_path, "config", "--global", key, value)
    site = Site(tmp_path, shape)
    if shape == "chris":  # 杂散卡目录: 不是声明的卡根, 归到标准卡目录
        site.put("5_tasks/task_cards/HBLX-1/RETURN.md", "# 旧交回\n")
    site.start()
    before, head = site.files(), _git(site.gov, "rev-parse", "HEAD")
    index = (site.gov / ".git/index").stat().st_mtime_ns

    items = site.list()
    assert {p for p, i in items.items() if i["category"] == "move"} == {HANDOFF, RESEARCH}
    assert items[HANDOFF]["target"] == NEW_HANDOFF and items[RESEARCH]["target"] == NEW_RESEARCH
    assert items["governance/roadmap.md"]["category"] == "keep" and items["5_tasks/queue"]["category"] == "keep"
    if shape == "chris":
        stray = items["5_tasks/task_cards/HBLX-1"]
        assert (stray["category"], stray["target"]) == ("ask", "task_cards/HBLX-1") and "move" in stray["can"], stray
    text = site.run("list")
    preview = site.run("move")
    assert "归位: 2 项" in text and NEW_HANDOFF in preview and "--confirm ft1." in preview
    assert site.files() == before and _git(site.gov, "rev-parse", "HEAD") == head and (site.gov / ".git/index").stat().st_mtime_ns == index
    _show(f"[① {shape}] 预演零写入\n{text}\n{preview}")

    done = site.do("move")
    assert "已归位 2 项" in done and "project tidy undo --workspace-root" in done
    after = site.files()
    assert after[NEW_HANDOFF] == before[HANDOFF] and after[NEW_RESEARCH] == before[RESEARCH] and HANDOFF not in after and RESEARCH not in after
    assert _git(site.gov, "status", "--porcelain") == ""
    assert _git(site.gov, "rev-parse", "HEAD") == _git(site.gov, "rev-parse", "origin/main")
    history = _git(site.gov, "log", "--follow", "--format=%s", "--", NEW_RESEARCH).splitlines()
    assert history[-1] == "fixture baseline" and len(history) == 2, history
    assert all(p not in site.list() for p in (HANDOFF, RESEARCH))  # 已归位的不再列出
    assert "没有可直接归位" in site.run("move")

    rc, out, _err = _cli("project", "where", "--path", HANDOFF, "--workspace-root", str(site.gov))
    assert rc == 0 and str(site.gov / NEW_HANDOFF) in out
    assert mf.resolve(site.gov, str(site.gov / RESEARCH)) == site.gov / NEW_RESEARCH
    assert mf.resolve(site.gov, "governance/roadmap.md") == site.gov / "governance/roadmap.md"
    _show(f"[① {shape}] {done}\n{out}")

    run = _runs(site)[0]
    undone = site.do("undo", "--run", run)
    assert "已退回 2 项" in undone and site.files() == before and _git(site.gov, "status", "--porcelain") == ""
    assert {p for p, i in site.list().items() if i["category"] == "move"} == {HANDOFF, RESEARCH}
    assert mf.current_path(site.gov, HANDOFF) is None
    assert "没有可退回" in site.run("undo", "--run", run)


def test_named_card_directory_move_keeps_reports_readable(site):
    """被引用的杂散卡目录: 默认不动, 点名归位后, 按旧路径写的裁决引用仍读得到报告, 目录里的文件也对得上; 引用检索认旧名。"""
    from tools.aipos_cli.next_resolver import verdict_report
    from tools.aipos_cli.state_recovery import _path_status

    old = "5_tasks/task_cards/HBLX-1"
    site.put(f"{old}/RETURN.md", "---\ntask_id: HBLX-1\n---\n正文\n")
    site.put("governance/decision_log/2026-02/2026-02-02-a.md", f"---\nstatus: decided\n---\n见 {old}/RETURN.md\n")
    site.start()
    item = site.list()[old]
    assert item["category"] == "ask" and "referenced" in item["reason_codes"] and item["cited_by"]
    site.do("move", "--path", old)
    assert (site.gov / "task_cards/HBLX-1/RETURN.md").is_file() and not (site.gov / old).exists()
    report = verdict_report(site.gov, {"report_source_ref": f"{old}/RETURN.md"})
    assert report["path"] == site.gov / "task_cards/HBLX-1/RETURN.md" and report["body"].strip() == "正文"
    assert _path_status(site.gov, f"{old}/RETURN.md")["status"] == "ok"
    rows = [{**ft._row("task_cards/HBLX-1", "misplaced"), "kind": "report"}]
    ft._find_citations(site.gov, rows, ft._Git(site.gov), time.monotonic() + 60)
    assert rows[0]["citations"] == ["governance/decision_log/2026-02/2026-02-02-a.md"]


def test_works_the_same_after_adopting_the_standard(site):
    """采用标准后(旧卡在旧位置)归位、清理工作根、退回照常。"""
    from tools.aipos_cli import file_layout as fl

    stray = "5_tasks/task_cards/HBLX-1"
    site.put(f"{stray}/RETURN.md")
    work = fl.work_root("demo") / "LANTU-1"
    _cache(work / "scratch")
    site.start()
    assert "还没采用" in site.run("list") and fl.layout_upgrade_step(site.gov, dry_run=False)["written"]
    site.commit()
    items = site.list()
    assert "还没采用" not in site.run("list") and items[str(work)]["category"] == "clean" and "stray_card" in items[stray]["reason_codes"]
    site.do("move")
    site.do("move", "--path", stray)
    site.do("clean")
    assert not work.exists() and (site.gov / "task_cards/HBLX-1/RETURN.md").is_file()
    for run in reversed(_runs(site)):
        site.do("undo", "--run", run)
    assert (site.gov / HANDOFF).is_file() and (site.gov / stray / "RETURN.md").is_file()


def test_history_search_finds_the_new_place(tmp_path, monkeypatch):
    from test_aipos_f247_history_search import C, rig as _rig

    rig = _rig.__wrapped__(tmp_path, monkeypatch) if hasattr(_rig, "__wrapped__") else pytest.skip("fixture shape")
    gov = rig["gc"]
    old = "governance/2026-03-01-unbinding-handoff.md"
    _write(gov / old, "---\nstatus: done\n---\nx\n")
    _git(gov, "add", "-A")
    _git(gov, "commit", "-q", "-m", "x")
    _git(gov, "push", "-q")
    digest = json.loads(_cli("project", "tidy", "move", "--path", old, "--json", "--workspace-root", str(gov))[1])["digest"]
    rc, out, err = _cli("project", "tidy", "move", "--path", old, "--workspace-root", str(gov), "--confirm", digest)
    assert rc == 0, out + err
    rc, out, err = _cli("history", "search", "unbinding-handoff", "--home-root", str(rig["home"]))
    assert rc == 0 and f"({C}): {old} → governance/handoff/2026-03-01-unbinding-handoff.md" in out, out + err


# ---------------------------------------------------------------------------
# ② 中断续做
# ---------------------------------------------------------------------------

def test_interrupted_move_is_picked_up(site, monkeypatch):
    site.start()
    before = site.files()
    real, calls = ft._move_one, []

    def stop_after_one(gov, item):
        if calls:
            raise KeyboardInterrupt
        calls.append(item["path"])
        return real(gov, item)

    monkeypatch.setattr(ft, "_move_one", stop_after_one)
    with pytest.raises(KeyboardInterrupt):
        site.do("move")
    monkeypatch.setattr(ft, "_move_one", real)
    moved = calls[0]
    assert not (site.gov / moved).exists() and mf.resolve(site.gov, moved).is_file()  # 断了也查得到
    preview = site.run("move")
    assert "上次归位有" in preview and "将归位 1 项" in preview
    out = site.do("move")
    assert "已归位 1 项" in out and _git(site.gov, "status", "--porcelain") == ""
    after = site.files()
    assert sorted(after.values()) == sorted(before.values()) and {NEW_HANDOFF, NEW_RESEARCH} <= set(after)


def test_crash_between_link_and_unlink_and_before_the_record(site, monkeypatch):
    """两种断点: 新旧两个名字都在(同一个文件)= 接着做完; 已经移动但结果没记上 = 按盘上认定, 并补落账。"""
    site.start()
    target = site.gov / NEW_HANDOFF
    target.parent.mkdir(parents=True)
    os.link(site.gov / HANDOFF, target)
    assert site.list()[HANDOFF]["category"] == "move"
    real = ft._MoveRecord.add
    monkeypatch.setattr(ft._MoveRecord, "add", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        site.do("move", "--path", HANDOFF)
    monkeypatch.setattr(ft._MoveRecord, "add", real)
    assert not (site.gov / HANDOFF).exists() and mf.resolve(site.gov, HANDOFF) == target
    site.do("move")
    assert _git(site.gov, "status", "--porcelain") == "" and target.is_file()
    assert site.do("undo", "--run", _runs(site)[0]).count("已移动") == 1 and (site.gov / HANDOFF).is_file()


# ---------------------------------------------------------------------------
# ③ 反向
# ---------------------------------------------------------------------------

def _reverse(site: Site) -> dict[str, tuple[str, str, bool]]:
    """{路径: (类别, 理由码, 点名能不能归位)}。"""
    dated = "---\nstatus: x\n---\nx\n"
    site.put("governance/2026-03-03-cited-handoff.md", dated)
    site.put("governance/roadmap.md", "---\nstatus: live\n---\n[交接](2026-03-03-cited-handoff.md)\n")
    site.put("governance/2026-03-04-open-handoff.md", dated)
    site.card("LANTU-8", "pending", body="先读 governance/2026-03-04-open-handoff.md")
    site.put("governance/2026-03-05-lantu-9-handoff.md", dated)
    site.put("governance/2026-03-06-taken-handoff.md", dated)
    site.put("governance/handoff/2026-03-06-taken-handoff.md", "---\nstatus: x\n---\n别的内容\n")
    site.put("governance/2026-03-07-mystery.md", dated)
    site.put("governance/2026-03-08-customer-handoff.md", dated)
    site.put("governance/authorizations/2026-03-08-a.yml")
    site.put("governance/2026-03-09-build-progress.md", dated)
    site.put("governance/2026-03-10-research-handoff.md", dated)
    site.put("governance/lantu/2026-03-11-lantu-1-readback.json", "{}")
    site.put("deliverables/current/manual.md")
    site.put("governance/deliverables/LANTU-1/v1/manual.md")
    site.put("odd-directory/a.txt")
    site.put("governance/enrollment_log.md", "---\nstatus: live\n---\n")
    site.put("5_tasks/drafts/lantu-1.md", dated)
    site.put("5_tasks/drafts/lantu-1-input.json", "{}")
    site.put("5_tasks/drafts/unrelated.json", "{}")
    site.put("5_tasks/task_cards/NOBODY-7/RETURN.md")
    site.put("5_tasks/task_cards/LANTU-1/RETURN.md")
    site.put("task_cards/LANTU-1/RETURN.md")
    site.put("governance/2026-03-12-dirty-handoff.md", dated)
    site.put("governance/2026-03-15-linking-handoff.md", dated + "[路线](roadmap.md) [外部](https://example.com/a)\n")
    return {
        "governance/2026-03-03-cited-handoff.md": ("ask", "referenced", True),
        "governance/2026-03-04-open-handoff.md": ("keep", "cited_in_flight", False),
        "governance/2026-03-05-lantu-9-handoff.md": ("keep", "in_flight", False),
        "governance/2026-03-06-taken-handoff.md": ("ask", "target_exists", False),
        "governance/2026-03-07-mystery.md": ("ask", "dated_unknown", False),
        "governance/2026-03-08-customer-handoff.md": ("ask", "restricted", False),
        "governance/authorizations": ("ask", "restricted", False),
        "governance/2026-03-09-build-progress.md": ("ask", "stage_note", True),
        "governance/2026-03-10-research-handoff.md": ("ask", "several_kinds", False),
        "governance/lantu/2026-03-11-lantu-1-readback.json": ("ask", "card_material", False),
        "deliverables/current": ("ask", "deliverable", False),
        "governance/deliverables/LANTU-1": ("keep", "standard_place", False),
        "odd-directory": ("ask", "root_other", False),
        "5_tasks/drafts/unrelated.json": ("ask", "draft_other", False),
        "5_tasks/task_cards/NOBODY-7": ("ask", "card_unknown", False),
        "5_tasks/task_cards/LANTU-1": ("ask", "target_exists", False),
        "governance/2026-03-12-dirty-handoff.md": ("ask", "uncommitted", False),
        "governance/2026-03-13-new-handoff.md": ("ask", "untracked", True),
        "governance/2026-03-14-local-handoff.md": ("ask", "unpushed", True),
        "governance/2026-03-15-linking-handoff.md": ("ask", "relative_links", True),
        "5_tasks/records": ("keep", "task_area", False),
        "governance/enrollment_log.md": ("keep", "product_file", False),
        "project.json": ("keep", "product_file", False),
        "AGENTS.md": ("keep", "product_file", False),
    }


def test_reverse_cases_are_never_in_the_default_batch(site):
    want = _reverse(site)
    site.put("5_tasks/records/returns/LANTU-1/2026-03-01-handoff.md")
    site.start()
    site.put("governance/2026-03-12-dirty-handoff.md", "---\nstatus: x\n---\n改过\n")
    site.put("governance/2026-03-14-local-handoff.md", "---\nstatus: x\n---\nx\n")
    _git(site.gov, "add", "governance/2026-03-14-local-handoff.md")
    _git(site.gov, "commit", "-q", "-m", "local only")
    site.put("governance/2026-03-13-new-handoff.md", "---\nstatus: x\n---\nx\n")
    items = site.list()
    got = {p: (items[p]["category"], code in items[p]["reason_codes"], "move" in items[p]["can"]) for p, (_c, code, _m) in want.items()}
    assert got == {p: (c, True, m) for p, (c, _code, m) in want.items()}
    assert all(i["reason"] for i in items.values())
    companions = next(i for i in json.loads(site.run("list", "--json"))["items"] if i["members"])
    assert companions["members"] == ["lantu-1-input.json"] and not any("lantu-1-input" in p for p in items)
    assert not any("records/" in p for p in items)  # 正式记录不逐个列
    batch = {i["path"] for i in json.loads(site.run("move", "--json"))["items"]}
    assert batch == {HANDOFF, RESEARCH}
    for path, (_category, _code, movable) in want.items():
        if not movable and path not in ("5_tasks/records", "governance/enrollment_log.md", "project.json", "AGENTS.md", "governance/deliverables/LANTU-1"):
            assert "不能动" in site.run("move", "--path", path, rc=1), path
    before = site.files()
    out = site.run("move", "--path", "governance/2026-03-*", "--json")  # 通配: 能动的列入, 不能动的不拦整批
    assert {i["path"] for i in json.loads(out)["items"]} == {p for p, (_c, _k, m) in want.items() if m}
    assert "清单里没有" in site.run("move", "--path", "5_tasks/records/returns/LANTU-1", rc=1)
    assert "清单里没有" in site.run("clean", "--path", "5_tasks/queue/completed/lantu-1.md", "--owner-ref", "o", rc=1)
    assert site.files() == before
    _show("[③] " + site.run("list", "--full"))


def test_changes_after_the_preview_are_skipped(site):
    site.put("governance/2026-03-03-late-handoff.md", "---\nstatus: x\n---\nx\n")
    site.start()
    digest = site.digest("move")
    site.put(NEW_HANDOFF, "别人刚放的\n")
    site.put(RESEARCH, "改过的内容\n")
    site.card("LANTU-7", "claimed", body="读 2026-03-03-late-handoff.md")
    before = site.files()
    out = site.run("move", "--confirm", digest)
    assert "已归位 0 项; 3 项没有动" in out and site.files() == before, out
    assert "已有同名文件" in out and "有没提交的改动" in out and "没结束的卡" in out
    assert "对不上" in site.run("move", "--confirm", digest[:-6] + "AAAAAA", rc=1)
    assert "对不上" in site.run("move", "--path", HANDOFF, "--confirm", digest, rc=1)


def test_target_taken_at_the_last_moment_is_not_overwritten(site, monkeypatch):
    site.start()
    real = ft._move_one

    def race(gov, item):
        site.put(item["target"], "抢先一步\n")
        return real(gov, item)

    monkeypatch.setattr(ft, "_move_one", race)
    before = site.files()
    out = site.do("move", "--path", HANDOFF)
    after = site.files()
    assert "已归位 0 项" in out and after[HANDOFF] == before[HANDOFF] and (site.gov / NEW_HANDOFF).read_text(encoding="utf-8") == "抢先一步\n"
    assert mf.current_path(site.gov, HANDOFF) is None


def test_symlinked_standard_directory_is_not_followed_out(site):
    outside = site.tmp / "outside"
    outside.mkdir()
    (site.gov / "governance").mkdir(exist_ok=True)
    (site.gov / "governance/handoff").symlink_to(outside)
    site.start()
    assert site.list()[HANDOFF]["category"] == "ask" and site.list()[RESEARCH]["category"] == "move"
    assert "符号链接" in site.run("move", "--path", HANDOFF, rc=1) and ft._move_one(site.gov, {"path": HANDOFF, "target": NEW_HANDOFF})["result"] == "skipped"
    assert list(outside.iterdir()) == [] and (site.gov / HANDOFF).is_file()


def test_named_kind_uses_the_standard_place_and_refuses_losing_history(site):
    site.put("governance/lantu/2026-03-11-lantu-1-readback.json", "{}")
    site.put("governance/lantu/2026-03-12-script.py", "print()\n")
    site.start()
    path = "governance/lantu/2026-03-11-lantu-1-readback.json"
    assert "不再进历史" in site.run("move", "--path", path, "--to", "evidence", "--task-id", "LANTU-1", rc=1)
    assert "代码文件" in site.run("move", "--path", "governance/lantu/2026-03-12-script.py", "--to", "research", rc=1)
    assert "不能用" in site.run("move", "--path", path, "--to", "scratch", rc=1) and "--path" in site.run("move", "--to", "research", rc=1)
    site.do("move", "--path", path, "--to", "deliverable", "--task-id", "LANTU-1")
    assert (site.gov / "governance/deliverables/LANTU-1/2026-03-11-lantu-1-readback.json").is_file()


def test_undo_skips_what_changed_or_is_occupied(site):
    site.start()
    site.do("move")
    site.put(NEW_HANDOFF, "归位后又写了\n")
    site.put(RESEARCH, "旧位置又有了新文件\n")
    before = site.files()
    out = site.run("undo", "--run", _runs(site)[0])
    assert "没有可退回" in out and "内容与记录的不一致" in out and "已有同名文件" in out and site.files() == before
    assert "没有归位记录" in site.run("undo", "--run", "nope", rc=1)


# ---------------------------------------------------------------------------
# ④ 清理
# ---------------------------------------------------------------------------

def _cache(root: Path) -> None:
    """整个都是可再生缓存的目录(AIPOS-F340: 只有这样的才判整个可清)。"""
    for name in ("CACHEDIR.TAG", "v/cache/nodeids"):
        _write(root / ".pytest_cache" / name, "x")


def test_clean_takes_only_what_is_safe(site):
    site.put("governance/authorizations/a.yml")
    site.put("deliverables/current/a.md")
    site.put("governance/2026-03-07-mystery.md", "---\nstatus: x\n---\nx\n")
    for name in ("lantu-1", "lantu-9", "somebody"):
        _cache(site.drafts / name)
    site.start()
    cache = site.put(".pytest_cache/v/x")
    fresh = site.put("serve.log")
    for p in (cache, cache.parent, cache.parent.parent):
        os.utime(p, (1_770_000_000, 1_770_000_000))
    items = site.list()
    work = {Path(p).name: i["category"] for p, i in items.items() if i["area"] == "work"}
    assert work == {"lantu-1": "clean", "lantu-9": "keep", "somebody": "ask"}
    assert work == {r["rel"]: {"clearable": "clean", "keep": "keep"}.get(r["verdict"], "ask") for r in sl.assess(site.gov)["items"]}
    assert items[".pytest_cache"]["category"] == "clean" and (items["serve.log"]["category"], items["serve.log"]["reason_codes"][0]) == ("keep", "recent")
    before = site.files()
    preview = site.run("clean")
    assert site.files() == before and (site.drafts / "lantu-1").exists()
    out = site.do("clean")
    assert "已清理 2 项" in out and not (site.gov / ".pytest_cache").exists() and not (site.drafts / "lantu-1").exists()
    assert fresh.exists() and (site.drafts / "lantu-9").exists() and (site.drafts / "somebody").exists()
    assert (site.gov / RESEARCH).exists() and _git(site.gov, "status", "--porcelain") == ""
    for path in ("governance/authorizations", "deliverables/current"):
        assert "不建议删" in site.run("clean", "--path", path, "--owner-ref", "Owner 口头", rc=1)
    mystery = "governance/2026-03-07-mystery.md"
    assert "Owner 依据" in site.run("clean", "--path", mystery, rc=1)
    site.do("clean", "--path", mystery, "--owner-ref", "Owner 03-20 同意")
    assert not (site.gov / mystery).exists() and _git(site.gov, "status", "--porcelain") == "" and _git(site.gov, "show", f"HEAD~1:{mystery}")
    _show(f"[④]\n{preview}\n{out}")


def test_directory_with_a_cited_file_is_clearable_except_that_file(site):
    """目录里只有个别文件被引用: 与 scratch 清单同判可清, 清理时那个文件原地留下; 只剩被引用的文件才保持原样。"""
    cited, rest = ".pytest_cache/CACHEDIR.TAG", ".pytest_cache/v/cache/nodeids"
    _cache(site.drafts / "lantu-1")
    _write(site.drafts / "lantu-1r" / cited, "x")
    site.put("governance/roadmap.md", f"---\nstatus: live\n---\n见 {site.drafts}/lantu-1/{cited} 与 {site.drafts}/lantu-1r/{cited}\n")
    site.start()
    work = {Path(p).name: i for p, i in site.list().items() if i["area"] == "work"}
    judged = {r["rel"]: r for r in sl.assess(site.gov)["items"]}
    assert (work["lantu-1"]["category"], judged["lantu-1"]["verdict"]) == ("clean", "clearable")
    assert (work["lantu-1r"]["category"], judged["lantu-1r"]["verdict"]) == ("keep", "keep") and "1 个" in work["lantu-1r"]["reason"]
    site.do("clean")
    assert (site.drafts / "lantu-1" / cited).is_file() and not (site.drafts / "lantu-1" / rest).exists() and (site.drafts / "lantu-1r" / cited).is_file()


def test_time_limit_leaves_items_undecided_not_clearable(site, monkeypatch):
    _write(site.drafts / "lantu-1" / "out.txt", "x")
    site.start()
    monkeypatch.setattr(sl, "assess", lambda *_a, **_k: {"items": [], "problems": ["到时限仍没查完"]})
    rc, out, _err = _cli("project", "tidy", "list", "--json", "--workspace-root", str(site.gov))
    view = json.loads(out)
    row = next(i for i in view["items"] if i["area"] == "work")
    assert rc == 4 and not view["complete"] and row["category"] == "ask" and row["can"] == []


# ---------------------------------------------------------------------------
# ⑤ 子项目 / ⑥ 声明与护栏
# ---------------------------------------------------------------------------

def test_subproject_filter(site):
    site.put("governance/2026-03-20-lixiang-handoff.md", "---\nstatus: x\n---\nx\n")
    site.start()
    assert HANDOFF in site.list("--subproject", "lantu") and "governance/2026-03-20-lixiang-handoff.md" not in site.list("--subproject", "lantu")
    assert set(site.list("--subproject", ADV_B)) == {"governance/2026-03-20-lixiang-handoff.md"}
    view = json.loads(site.run("list", "--json", "--subproject", "lixiang"))
    assert view["unattributed"] >= 1
    assert "lantu, lixiang" in site.run("list", "--subproject", "nobody", rc=1)
    assert {i["path"] for i in json.loads(site.run("move", "--subproject", "lixiang", "--json"))["items"]} == {"governance/2026-03-20-lixiang-handoff.md"}


def test_every_reason_has_both_languages():
    texts = sl._verb_declaration(ft.VERB)["texts"]
    for lang in ("zh", "en"):
        assert set(texts[lang]["reasons"]) == set(texts[lang]["groups"]) == set(ft._CODES)
    source = (REPO_ROOT / "tools/aipos_cli/file_tidy.py").read_text(encoding="utf-8")
    assert not [c for c in ft._CODES if source.count(f'"{c}"') < 2 and f"{c}" not in ("card_dirs",)]


def test_guard_accepts_moved_old_documents_but_not_new_ones(site):
    """没有 frontmatter 的旧文档: 同一次提交里原样移来可以; 新写的、移动时改过的仍拒。"""
    from tools.aipos_cli import governance_guardrails as gg

    site.start()
    body = (site.gov / RESEARCH).read_bytes()
    (site.gov / RESEARCH).unlink()
    site.put(NEW_RESEARCH, "").write_bytes(body)
    decls = gg.load_guardrail_declarations()

    def problems(entries):
        return [v["check"] for v in gg.check_entries(site.gov, entries, decls, current_branch="main").violations]

    moved = [("D", RESEARCH), ("A", NEW_RESEARCH)]
    assert problems(moved) == [] and problems(moved[1:]) == [gg.CHECK_B2]
    site.put(NEW_RESEARCH, "# 改了一点\n")
    assert problems(moved) == [gg.CHECK_B2]
