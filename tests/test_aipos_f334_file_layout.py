"""AIPOS-F334 — 统一文件目录标准: 一份声明(config.schema governance_structure.file_layout)、一个推导入口(tools/aipos_cli/file_layout.py)。

靶场全在临时目录(F90 loop 靶场 + 临时主目录), 不碰真实治理根 / 真实工位 / 真实主目录。
  ① 守卫: tools / agents 里没有第二处拼写这些目录名
  ② 新建 / lybra 形 / chris 形三种项目跑完整闭环(认领 → 交回 → 审计 → 裁决 → 结案), 产物全在标准位置
  ③ 采用之前的卡照原位置走完闭环并可查
  ④ 升级: 预演零写入并列差异, 确认只写采用时刻, 重跑无事可做
  ⑤ Linux / macOS 主目录同一规则; 验证运行位置归一
  ⑥ 放错位置: 报告归位、其余提醒、从不阻塞; 顾问临时目录由产品分配; 清理按标准工作根认卡
"""
from __future__ import annotations

import ast
import io
import json
import re
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f90_loop_one_stage as f90  # noqa: E402  — loop 靶场唯一来源
from test_aipos_f187_kickoff_worktree_cleanup import _cli, _show, _update_project  # noqa: E402
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402
from test_aipos_f78_engine_agnostic import DRIVER, _fm, _git, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import AUDIT, POLICY, TASK, rig  # noqa: E402,F401
from tools.aipos_cli import file_layout as fl  # noqa: E402
from tools.aipos_cli import scratch_lifecycle as sl  # noqa: E402
from tools.aipos_cli import validation_root_helper as helper  # noqa: E402

CARD_DIRS = {"artifacts", "logs", "rounds"}
WORK_DIRS = {"scratch", "logs", "build"}
CHRIS_PATHS = {"return_root": "5_tasks/records/returns", "verdict_root": "5_tasks/records/audit_verdicts",
               "task_cards_root": "5_tasks/records/returns"}


def _iso(delta: timedelta = timedelta()) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# ① 守卫: 只有一处拼写
# ---------------------------------------------------------------------------

#: 目录名出现在路径里的写法; 单独的名字只查不会有别的意思的那几个
_SPELLED = re.compile(r"(?<![\w.-])(artifacts|run_long|run_evidence|rounds|task_cards|lybra-work)/|^(task_cards|lybra-work)$"
                      r"|governance/(research|handoff|deliverables|decision_log)\b(?!\.md)|records/returns/")
_JOINED = re.compile(r"/ ?f?[\"'](artifacts|run_long|run_evidence|rounds|task_cards|lybra-work|deliverables)\b")
#: 不是在拼路径: 收账清单 details 的键名(与 CLI 输出同读)、说明文字里的动词列表
_NOT_PATHS = {("governance_commit.py", "task_cards"), ("aipos_cli.py", "task_cards")}


def _spellings(source: str, name: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    prose = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    found = [(n.lineno, n.value) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in prose
             and _SPELLED.search(n.value) and "AIPOS-" not in n.value and (name, n.value) not in _NOT_PATHS]
    found += [(i, line) for i, line in enumerate(source.splitlines(), 1) if _JOINED.search(line)]
    return found


def test_only_one_place_spells_the_directories():
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "tools", "agents"], cwd=REPO_ROOT, capture_output=True, text=True,
                           check=True).stdout.split()
    code = [f for f in files if f.endswith(".py") and "/tests/" not in f and not Path(f).name.startswith("test_")]
    assert "tools/aipos_cli/file_layout.py" in code
    bad = {f: got for f in code if (got := _spellings((REPO_ROOT / f).read_text(encoding="utf-8"), Path(f).name))}
    assert not bad, f"目录名只在 config.schema file_layout 写一次, 用 file_layout 取: {bad}"
    templates = [f for f in files if f.startswith("agents/") and f.endswith(".md")]
    names = re.compile(r"(?<![\w.-])(artifacts|run_long|run_evidence|task_cards|lybra-work)/")
    told = {f: hits for f in templates if (hits := names.findall((REPO_ROOT / f).read_text(encoding="utf-8")))}
    assert templates and not told, f"章程 / 技能给占位或 `lybra project where`, 不写目录名: {told}"


def test_guard_catches_a_second_spelling():
    assert _spellings('p = f"{root}/artifacts/x.png"\n', "x.py") and _spellings('p = root / "run_long"\n', "x.py")
    assert _spellings('p = gov / "governance/research"\n', "x.py") and not _spellings('"""在 artifacts/ 下"""\np = fl.locate(g, "evidence", t)\n', "x.py")


def test_schema_spells_each_directory_once():
    """其他 schema 段不再各写一份目录模板(说明文字之外)。"""
    names = re.compile(r"(?<![\w.-])(artifacts|run_long|run_evidence|rounds)/")
    hits = []

    def walk(node, where):
        if isinstance(node, dict):
            for key, value in node.items():
                if key not in ("description", "reason", "steps") and not key.endswith("_description"):
                    walk(value, f"{where}.{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{where}[{i}]")
        elif isinstance(node, str) and names.search(node):
            hits.append((where, node[:90]))

    for path in sorted((REPO_ROOT / "schema").glob("*.schema.json")):
        walk(json.loads(path.read_text(encoding="utf-8")), path.name.split(".")[0])
    assert not hits, hits


# ---------------------------------------------------------------------------
# ② / ③ 完整闭环
# ---------------------------------------------------------------------------

def _enrolled(rig) -> None:
    """执行者(本机子 agent)与审计者(本机 pi 工位)已接入: 开工稿才取得到章程。"""
    from test_aipos_f187_kickoff_worktree_cleanup import _land_subagent, _land_ws, _workstation
    from test_aipos_f78_engine_agnostic import AUDITOR, EXEC

    _land_subagent(rig.gov, EXEC, project="lybra", harness="claude-code", host=socket.gethostname())
    _land_ws(rig.gov, AUDITOR, "auditor", _workstation(rig.home, rig.gov, "probe-auditor", "auditor", AUDITOR))


def _agent_follows_kickoff(rig, seen: dict, *, report_at: dict | None = None, extra=None):
    """执行体 / 审计体照开工稿给的位置放文件(不自己拼路径); report_at 覆盖报告位置(写错地方的用例)。"""
    gov = rig.gov

    def place(task_id: str) -> dict:
        rc, out, err = _cli("kickoff", "--task-id", task_id, "--workspace-root", str(gov), "--json")
        assert rc == 0, err
        values = json.loads(out)["values"]
        seen[task_id], seen[f"brief:{task_id}"] = values, json.loads(out)["text"]
        for key, name in (("evidence_dir", "shot.txt"), ("card_logs_dir", "verify.log"), ("scratch_dir", "note.md")):
            _write(Path(values[key]) / name, f"{task_id} {key}\n")
        # AIPOS-F335: 日志 / 构建目录与草稿目录同在开工稿一句里(work_dirs), 标准布局才给
        for key, name in (("work_logs", "run.log"), ("build", "app.bin")):
            where = fl.work_dir(gov, task_id, key)
            assert str(where) in json.loads(out)["text"]
            _write(where / name, f"{task_id} {key}\n")
        for path in (values["scratch_dir"], values["evidence_dir"]):
            assert path in json.loads(out)["text"]
        return values

    def watch(args, expect_ready):
        audit = any(AUDIT in str(p) for p in args.expect)
        task_id = AUDIT if audit else TASK
        place(task_id)
        default = fl.locate(gov, "report", task_id) / ("audit_report.md" if audit else "RETURN.md")
        target = (report_at or {}).get(task_id) or default
        written = (f90._auditor_work if audit else f90._executor_work)(rig) or gov / "task_cards" / TASK / "RETURN.md"  # f90 写到 task_cards
        body = written.read_text(encoding="utf-8")
        if written != target:
            written.unlink()
            if not any(written.parent.iterdir()):
                written.parent.rmdir()
        _write(target, body + (extra(task_id) if extra else ""))
        return 0 if expect_ready([]) else 3

    return watch


def _adopted(gov: Path, shape: str) -> None:
    """三种项目形态各自走到「已采用」: 新建 = 建项目写入; 既有 = 升级那一步。"""
    if shape == "new":
        _update_project(gov, registered_at="2026-01-01T00:00:00Z", file_layout={"adopted_at": "2026-01-01T00:00:00Z"})
        return
    _update_project(gov, registered_at="2026-01-01T00:00:00Z",
                    paths={**(CHRIS_PATHS if shape == "chris" else {"return_root": "task_cards"}), "scratch_root": str(gov.parent / "old-scratch")})
    assert fl.layout_upgrade_step(gov, dry_run=False)["written"]


def _run(rig, watch) -> str:
    from tools.aipos_cli.loop_driver import run_loop

    _enrolled(rig)
    init_governance_repo(rig.gov)
    out = io.StringIO()
    res = run_loop(TASK, rig.gov, actor=DRIVER, policy_id=POLICY, out=out, watch=watch, interval=0.05, max_wait=5, max_steps=30)
    assert res.exit_code == 0 and res.outcome == "completed", out.getvalue()
    return out.getvalue()


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("shape", ["new", "lybra", "chris"])
def test_full_cycle_puts_everything_in_the_standard_place(rig, shape):
    gov, home = rig.gov, rig.home
    _adopted(gov, shape)
    f90._card(gov, TASK, "pending", created_at=_iso(timedelta(seconds=5)))
    seen: dict = {}
    _run(rig, _agent_follows_kickoff(rig, seen))
    cards = gov / "task_cards"
    for task_id in (TASK, AUDIT):
        assert {p.name for p in (cards / task_id).iterdir() if p.is_dir()} <= CARD_DIRS
        assert Path(seen[task_id]["evidence_dir"]) == cards / task_id / "artifacts"
        work = home / "lybra-work" / "lybra" / task_id
        assert {p.name for p in work.iterdir() if p.is_dir()} == WORK_DIRS and (work / helper.SCRATCH_MARKER).is_file()
        assert (work / "build" / "app.bin").is_file() and (work / "logs" / "run.log").is_file() and (work / "scratch" / "note.md").is_file()
    assert (cards / TASK / "RETURN.md").is_file() and (cards / AUDIT / "audit_report.md").is_file()
    _show(f"[② {shape}] 卡文件 {_tree(cards)}")
    # 每个文件都认得出是哪张卡的、在标准位置
    for path in [p for root in (cards, home / "lybra-work") for p in root.rglob("*") if p.is_file() and not p.name.startswith(".")]:
        got = fl.classify(gov, path)
        assert got and got["standard"] and got["task_id"] in (TASK, AUDIT), (path, got)
    # 旧位置没有新东西(chris 形的 5_tasks/records 只剩门记录)
    assert not (gov.parent / "old-scratch").exists() and not (gov / "5_tasks/records/audit_verdicts" / AUDIT).exists()
    for path in (gov / "5_tasks" / "records" / "returns").rglob("*.md"):
        assert "record_type:" in path.read_text(encoding="utf-8"), path


def test_old_card_finishes_where_it_started_and_stays_searchable(rig):
    gov = rig.gov
    _update_project(gov, registered_at="2026-01-01T00:00:00Z", paths={**CHRIS_PATHS, "scratch_root": str(gov.parent / "old-scratch")})
    f90._card(gov, TASK, "pending", created_at="2026-02-01T00:00:00Z")
    before = {k: str(fl.locate(gov, k, TASK)) for k in ("report", "evidence", "logs", "scratch", "build")}
    assert fl.layout_upgrade_step(gov, dry_run=False)["written"]
    assert {k: str(fl.locate(gov, k, TASK)) for k in before} == before and before["logs"].endswith(f"returns/{TASK}/run_long")
    seen: dict = {}
    _run(rig, _agent_follows_kickoff(rig, seen))
    returns = gov / "5_tasks" / "records" / "returns" / TASK
    assert (returns / "RETURN.md").is_file() and (returns / "artifacts" / "shot.txt").is_file() and not (gov / "task_cards" / TASK).exists()
    assert (gov.parent / "old-scratch" / TASK.lower() / "note.md").is_file()
    rc, out, err = _cli("history", "search", TASK, "--home-root", str(gov.parent), "--json")
    assert rc == 0 and TASK in out, (out, err)
    rc, out, _err = _cli("project", "where", "--workspace-root", str(gov), "--task-id", TASK)
    _show(f"[③ 旧卡 where]\n{out}")
    assert rc == 0 and str(returns) in out and "采用标准之前" in out


# ---------------------------------------------------------------------------
# ⑥ 放错位置不阻塞
# ---------------------------------------------------------------------------

def test_report_written_in_the_old_place_is_moved_and_the_card_goes_on(rig):
    gov = rig.gov
    _adopted(gov, "chris")
    f90._card(gov, TASK, "pending", created_at=_iso(timedelta(seconds=5)))
    old = gov / "5_tasks" / "records" / "returns" / TASK
    _write(old / "artifacts" / "late.txt", "x\n")
    wrong = {TASK: old / "RETURN.md", AUDIT: gov / "5_tasks" / "records" / "audit_verdicts" / AUDIT / "audit_report.md"}
    seen: dict = {}
    _run(rig, _agent_follows_kickoff(rig, seen, report_at=wrong))
    assert (gov / "task_cards" / TASK / "RETURN.md").is_file() and not wrong[TASK].exists()
    assert (gov / "task_cards" / AUDIT / "RETURN.md").is_file() and not wrong[AUDIT].exists()
    noted = [p.read_text(encoding="utf-8") for p in (gov / "5_tasks" / "records" / "events").rglob("*.md")]
    told = [ln for body in noted for ln in body.splitlines() if fl.MISPLACED_CODE in ln]
    _show("[⑥ 归位]\n" + "\n".join(told))
    assert any(str(wrong[TASK]) in ln for ln in told) and any(str(wrong[AUDIT]) in ln for ln in told), noted


def test_restore_keeps_what_the_report_cites_and_only_mentions_loose_files(rig):
    gov = rig.gov
    _adopted(gov, "chris")
    f90._card(gov, TASK, "claimed", created_at=_iso(timedelta(seconds=5)))
    old, new = gov / "5_tasks" / "records" / "returns" / TASK, gov / "task_cards" / TASK
    _write(old / "RETURN.md", _fm({"branch": f"card/{TASK}"}, f"# R\n\n## 一句话结论\n见 5_tasks/records/returns/{TASK}/artifacts/a.txt\n"))
    _write(old / "artifacts" / "a.txt", "a\n")
    assert fl.misplaced_report(gov, TASK, "return_root") == old / "RETURN.md"
    lines = fl.restore_report(gov, TASK)
    assert len(lines) == 1 and (new / "RETURN.md").is_file() and (old / "artifacts" / "a.txt").is_file()  # 报告写着原路径 = 证据原地留
    assert fl.restore_report(gov, TASK) == []  # 已归位 = 不再动
    _write(new / "evidence" / "b.txt", "b\n")
    notice = fl.loose_notice(gov, TASK)
    assert len(notice) == 1 and "evidence" in notice[0] and (new / "evidence" / "b.txt").is_file()


def test_report_already_in_place_wins_over_an_old_copy(rig):
    gov = rig.gov
    _adopted(gov, "chris")
    f90._card(gov, TASK, "claimed", created_at=_iso(timedelta(seconds=5)))
    body = _fm({"branch": f"card/{TASK}"}, "# R\n\n## 一句话结论\n完成。\n")
    for directory in (gov / "5_tasks" / "records" / "returns" / TASK, gov / "task_cards" / TASK):
        _write(directory / "RETURN.md", body)
    assert fl.restore_report(gov, TASK) == [] and (gov / "5_tasks" / "records" / "returns" / TASK / "RETURN.md").is_file()


def test_gate_records_next_to_old_reports_are_never_taken_for_reports(rig):
    gov = rig.gov
    _adopted(gov, "chris")
    f90._card(gov, TASK, "claimed", created_at=_iso(timedelta(seconds=5)))
    record = gov / "5_tasks" / "records" / "returns" / TASK / f"return_{TASK}_1.md"
    _write(record, _fm({"record_type": "return_record", "task_id": TASK}, "# record\n"))
    assert fl.misplaced_report(gov, TASK, "return_root") is None and fl.restore_report(gov, TASK) == []
    assert fl.classify(gov, record) is None or fl.classify(gov, record)["kind"] != "report"


def test_leaving_the_card_boundary_is_still_refused(rig):
    from tools.aipos_cli.write_boundary import check_access

    gov = rig.gov
    _adopted(gov, "new")
    f90._card(gov, TASK, "claimed", created_at=_iso())
    check = lambda path: check_access(gov, role="executor", path=path, level="mutate", task_id=TASK)  # noqa: E731
    allowed = check(gov / "task_cards" / TASK / "logs" / "a.log")
    other = check(gov / "task_cards" / "OTHER-1" / "a.log")
    queue = check(gov / "5_tasks" / "queue" / "pending" / "x.md")
    assert allowed["allowed"] and not other["allowed"] and not queue["allowed"]


# ---------------------------------------------------------------------------
# ④ 升级
# ---------------------------------------------------------------------------

def _snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


def test_upgrade_previews_differences_then_records_only_the_switch(rig):
    gov = rig.gov
    _update_project(gov, registered_at="2026-01-01T00:00:00Z", paths={**CHRIS_PATHS, "scratch_root": str(gov.parent / "old-scratch")},
                    validation_roots={"declarations": []})
    f90._card(gov, TASK, "claimed", created_at="2026-02-01T00:00:00Z")
    for name in ("run_long", "artifacts", "my-stuff"):
        _write(gov / "5_tasks" / "records" / "returns" / TASK / name / "f.txt", "x\n")
    _write(gov / ".gitignore", "task_cards/\n")
    init_governance_repo(gov)
    before = _snapshot(gov)
    preview = fl.layout_upgrade_step(gov)
    text = "\n".join(preview["details"])
    _show(f"[④ 预演]\n{text}")
    assert _snapshot(gov) == before and not preview["written"] and preview["adopted"] is None
    for needle in ("5_tasks/records/returns", "5_tasks/records/audit_verdicts", "old-scratch", "3 种 → 标准 3 种", "在途 1 张卡", ".gitignore:1:task_cards/"):
        assert needle in text, needle
    assert fl.layout_upgrade_step(gov, dry_run=False)["written"]
    after = _snapshot(gov)
    assert {k for k in after if after[k] != before.get(k)} == {"project.json"} and set(before) == set(after)
    again = fl.layout_upgrade_step(gov, dry_run=False)
    assert again["adopted"] and not again["written"] and not again["details"]
    rc, out, _err = _cli("project", "set-paths", "--workspace-root", str(gov), "--key", "return_root", "--value", "elsewhere")
    assert rc == 0 and "只影响采用之前的旧卡" in out


def test_upgrade_plan_lists_the_layout_step(rig):
    from tools.aipos_cli.project_upgrade import plan_upgrade

    _update_project(rig.gov, registered_at="2026-01-01T00:00:00Z")
    steps = {s["name"]: s for s in plan_upgrade(rig.gov, project="lybra", charter_mode="recorded", with_guidance=False)["steps"]}
    assert steps["file_layout"]["state"] == "pending" and steps["file_layout"]["changes"]
    _adopted(rig.gov, "lybra")
    steps = {s["name"]: s for s in plan_upgrade(rig.gov, project="lybra", charter_mode="recorded", with_guidance=False)["steps"]}
    assert steps["file_layout"]["state"] == "current" and not steps["file_layout"]["changes"]


def test_new_project_uses_the_standard_from_the_start(tmp_path):
    from tools.aipos_cli.workspace_config import scaffold_project

    gov = scaffold_project(tmp_path / "home-root", "fresh-demo")
    data = json.loads((gov / "project.json").read_text(encoding="utf-8"))
    assert data["file_layout"] == {"adopted_at": data["registered_at"]} and "paths" not in data
    assert fl.locate(gov, "evidence", "FD-1") == gov / "task_cards" / "FD-1" / "artifacts"
    assert fl.locate(gov, "scratch", "FD-1") == Path.home().resolve() / "lybra-work" / "fresh-demo" / "FD-1" / "scratch"


def test_broken_switch_time_is_refused_not_guessed(rig):
    from tools.aipos_cli.workspace_config import project_paths

    _update_project(rig.gov, file_layout={"adopted_at": "someday"})
    with pytest.raises(ValueError, match="adopted_at"):
        project_paths(rig.gov)


def test_card_without_a_date_is_judged_by_where_its_files_are(rig):
    gov = rig.gov
    _update_project(gov, registered_at="2026-01-01T00:00:00Z", paths=CHRIS_PATHS)
    fl.layout_upgrade_step(gov, dry_run=False)
    assert fl.follows_standard(gov, "GONE-1")
    (gov / "5_tasks" / "records" / "returns" / "GONE-2").mkdir(parents=True)
    assert not fl.follows_standard(gov, "GONE-2")


# ---------------------------------------------------------------------------
# ⑤ 两种系统同一规则
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("given, expected", [
    ("/Users/someone", "/Users/someone/lybra-work/lybra"), ("/Users/someone/old/base", "/Users/someone/lybra-work/lybra"),
    ("/home/someone/x", "/home/someone/lybra-work/lybra"), ("/opt/base", None), ("/Users", None), ("/Users/a/../b", None), ("relative/x", None)])
def test_linux_and_macos_homes_follow_one_rule(rig, given, expected):
    assert fl.host_work_root(rig.gov, given) == expected
    if expected:
        assert fl.is_work_root(rig.gov, expected) and not fl.is_work_root(rig.gov, given)


def _declare(gov: Path, **kw) -> dict:
    from tools.aipos_cli import validation_root as vr

    return vr.apply_validation_root_change(gov, "declare", dry_run=True, actor="advisor.x", task_id=TASK, instance=f90.EXEC, owner_ref="o", **kw)


def test_verification_runs_go_to_the_standard_work_root(rig, monkeypatch):
    from tools.aipos_cli import validation_root as vr

    gov = rig.gov
    monkeypatch.setattr(vr, "instance_role_class", lambda *_a, **_k: "executor")
    _update_project(gov, registered_at="2026-01-01T00:00:00Z", paths=CHRIS_PATHS)
    f90._card(gov, TASK, "claimed", claimed_by=f90.EXEC, created_at="2026-02-01T00:00:00Z")
    fl.layout_upgrade_step(gov, dry_run=False)
    old = _declare(gov, host="the-mac", base="/Users/someone/old")
    assert old["entry"]["base"] == "/Users/someone/old"  # 旧卡: 给什么用什么
    f90._card(gov, TASK, "claimed", claimed_by=f90.EXEC, created_at=_iso(timedelta(seconds=5)))
    fl._DATED.clear()
    new = _declare(gov, host="the-mac", base="/Users/someone/old")
    assert new["entry"]["base"] == "/Users/someone/lybra-work/lybra" and any("/Users/someone/old" in n for n in new["notes"])
    assert not any("/lybra-work/" in n for n in _declare(gov, host="the-mac", base="/Users/someone/lybra-work/lybra")["notes"])
    kept = _declare(gov, host="the-mac", base="/Volumes/data/base")
    assert kept["entry"]["base"] == "/Volumes/data/base" and any("/Volumes/data/base" in n for n in kept["notes"])
    with pytest.raises(vr.ValidationRootError, match="--base"):
        _declare(gov, host="the-mac")


# ---------------------------------------------------------------------------
# ⑥ 顾问临时目录与清理
# ---------------------------------------------------------------------------

def test_advisor_directory_is_assigned_created_and_registered(rig):
    gov = rig.gov
    args = ("project", "scratch", "register", "--workspace-root", str(gov), "--purpose", "核对数据", "--expires-at", "2099-01-01")
    _update_project(gov, registered_at="2026-01-01T00:00:00Z")
    rc, _out, err = _cli(*args)
    assert rc != 0 and "lybra project upgrade" in err  # 还没采用 = 没有标准工作根可分配
    _adopted(gov, "new")
    init_governance_repo(gov)
    root = Path.home().resolve() / "lybra-work" / "lybra" / "advisor"
    rc, out, err = _cli(*args)
    assert rc == 0 and str(root) in out and not root.exists(), err  # 预演不建
    for _ in range(2):
        rc, _out, err = _cli(*args, "--confirm", "--actor", DRIVER)
        assert rc == 0, err
    made = sorted(root.iterdir())
    assert [p.name[-2:] for p in made] == ["-1", "-2"]
    rows = {r["path"]: r for r in sl.assess(gov)["items"]}
    assert {rows[str(p)]["reasons"][0][1] for p in made} == {"registered_until"}


def test_cleanup_knows_cards_by_the_standard_work_root(rig):
    gov = rig.gov
    _adopted(gov, "new")
    f90._card(gov, TASK, "completed", created_at="2026-02-01T00:00:00Z", completed_at="2026-02-02T00:00:00Z")
    f90._card(gov, "PROBE-F90-9", "claimed", created_at="2026-02-01T00:00:00Z")
    for task_id in (TASK, "PROBE-F90-9"):
        got = sl.ensure_card_draft_dir(gov, task_id, role="exec.x")
        assert got["error"] is None and got["marker"], got
        for name in ("CACHEDIR.TAG", "v/cache/nodeids"):  # AIPOS-F340: 只有可再生的缓存才判可清
            _write(Path(got["path"]) / ".pytest_cache" / name, "x\n")
    root = fl.work_root("lybra")
    (root / TASK.lower()).mkdir()  # 大小写不对 = 不认
    init_governance_repo(gov)
    rows = {r["rel"]: r for r in sl.assess(gov)["items"]}
    assert rows[TASK]["verdict"] == "clearable" and rows["PROBE-F90-9"]["verdict"] == "keep" and rows[TASK.lower()]["verdict"] == "pending"
    cleaned = sl.auto_clean(gov, TASK, trigger="close", actor=DRIVER)
    draft = Path(sl.ensure_card_draft_dir(gov, TASK, role="exec.x")["path"])
    assert cleaned["error"] is None and not (draft / ".pytest_cache").exists() and draft.is_dir()  # AIPOS-F340: 自动只回收缓存, 目录留给人
    assert (Path(got["path"]) / ".pytest_cache/v/cache/nodeids").is_file() and (root / TASK.lower()).exists()


# ---------------------------------------------------------------------------
# 查位置 / 认位置
# ---------------------------------------------------------------------------

def test_every_kind_has_a_place_and_the_place_is_recognised(rig):
    gov = rig.gov
    _adopted(gov, "new")
    f90._card(gov, TASK, "claimed", created_at=_iso())
    same_place = {"run_evidence": "evidence", "runs": "runs"}
    for kind in fl.declaration()["kinds"]:
        base = fl.locate(gov, kind, TASK)
        path = base / ("run-1/x" if kind == "runs" else "RETURN.md" if kind == "report" else "x")
        got = fl.classify(gov, path)
        assert got and got["standard"] and got["kind"] == same_place.get(kind, kind), (kind, path, got)
    with pytest.raises(ValueError, match="--task-id"):
        fl.locate(gov, "report")
    labels = [fl.text(f"kinds.{k}") for k in fl.declaration()["kinds"]]
    assert len(labels) == len(fl.declaration()["kinds"]) and all(labels)


def test_old_places_are_recognised_with_their_standard_target(rig):
    gov = rig.gov
    _update_project(gov, registered_at="2026-01-01T00:00:00Z", paths={**CHRIS_PATHS, "scratch_root": str(gov.parent / "old-scratch")})
    f90._card(gov, TASK, "claimed", created_at="2026-02-01T00:00:00Z")
    home = gov / "task_cards" / TASK
    for path, kind, expected in [
            (f"5_tasks/records/returns/{TASK}/RETURN.md", "report", home / "RETURN.md"),
            (f"5_tasks/records/returns/{TASK}/run_long/all/output.log", "logs", home / "logs/all/output.log"),
            (f"5_tasks/records/returns/{TASK}/screens/a.png", "evidence", home / "artifacts/screens/a.png"),
            (gov.parent / "old-scratch" / TASK.lower() / "n.md", "scratch", fl.work_root("lybra") / TASK / "scratch/n.md")]:
        got = fl.classify(gov, path)
        assert (got["kind"], got["task_id"], got["standard"], got["expected"]) == (kind, TASK, False, expected), (path, got)
    for path in ("5_tasks/queue/pending/x.md", "governance/STATUS.md", "/etc/hosts", str(gov.parent / "old-scratch" / "someone" / "x")):
        assert fl.classify(gov, path) is None, path


def test_where_command_and_documents(rig):
    gov = rig.gov
    _adopted(gov, "new")
    root = ("--workspace-root", str(gov))
    rc, out, err = _cli("project", "where", *root)
    assert rc == 0 and str(gov / "governance" / "research") in out and str(gov / "governance" / "handoff") in out, err
    rc, out, _err = _cli("project", "where", *root, "--path", str(gov / "governance" / "research" / "x.md"))
    assert rc == 0 and "在标准位置" in out
    rc, _out, err = _cli("project", "where", *root, "--kind", "nonsense")
    assert rc == 1 and "nonsense" in err
    rc, out, err = _cli("governance", "add", "doc", "--governance-root", str(gov), "--kind", "research", "--name", "market")
    assert rc == 0 and (gov / "governance" / "research" / "market.md").is_file(), err


def test_charter_names_real_places(rig):
    from tools.aipos_cli.file_layout import layout_values

    gov = rig.gov
    old = layout_values(gov)
    assert old["card_logs_dir"].endswith("/run_long")
    _adopted(gov, "new")
    new = layout_values(gov)
    assert new["card_logs_dir"] == str(gov / "task_cards" / "<卡ID>" / "logs") and new["work_root"].endswith("/lybra-work/lybra")
    assert not any("{" in v for v in new.values()) and new["research_dir"] == "governance/research"


def test_layout_texts_are_complete_in_both_languages():
    texts = fl.declaration()["texts"]
    flat = {lang: {f"kinds.{k}" if g == "kinds" else g for g, v in block.items() for k in (v if g == "kinds" else [g])} for lang, block in texts.items()}
    assert flat["zh"] == flat["en"]
    assert not re.search(r"[\u4e00-\u9fff]", json.dumps(texts["en"], ensure_ascii=False))
    assert _git(REPO_ROOT, "rev-parse", "HEAD")
