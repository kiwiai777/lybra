"""AIPOS-F181 - board usability, part one (gap #169/#173/#174/#179/#182).

Items: (1) one skeleton + one top nav for every board page, the board root redirects to the overview, no command-line hints and no
server paths in titles / page body (only inside folded technical details); (2) cards grouped by subproject (one derivation,
machine_zone.card_stats / card_subproject): overview project -> subproject counts with the owning advisor, project page and roadmap
page filter by subproject, in flight + to do listed, closed / finished folded; (3) counts exclude frozen legacy cards (history line
instead), project.json status=test hides probe projects by default (page switch), unlinked ratio only counts cards created after the
lane's first milestone declaration; (4) inbox items in plain words, engineering lines folded under "show details", request cards keep
their item folded; (5) the upgrade badge is cached per fingerprint (hot overview without git subprocesses).

Rig = temporary HOME + temporary home root (git repo + temporary bare remote) with four projects built through product commands
(`lybra project new / set-meta / freeze-legacy / roadmap ... --confirm`): a multi-subproject project shaped like a project onboarded
from the manual-gate era (two advisors sharing repos, frozen legacy cards, cards before and after the roadmap, an authorization
request), a single-repo project, a status=test probe and a paused project. Project / instance / card names are rig values (the
product hard-codes none). The board runs in a thread of the test process (urllib test client) and is shut down afterwards. No real
credential, no real governance root, no real gate. With F181_SNAPSHOT_DIR set, every page is also written there as standalone HTML
(stylesheet inlined) for the Owner preview.
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import _write, init_governance_repo  # noqa: E402  - single source of rig helpers
from test_aipos_f171_roadmap_board_readonly import _cli, _git  # noqa: E402
from test_aipos_f180_grant_request import _ended_run, _policy  # noqa: E402

M, S, T, Q = "f181-multi", "f181-single", "f181-probe", "f181-paused"  # rig project names
ADV_A, ADV_B, ADV_S = f"advisor-a.{M}.h1", f"advisor-b.{M}.h1", f"advisor.{S}.h1"


def _show(text: str) -> None:
    print(text, flush=True)


def _iso(delta_days: float) -> str:
    from tools.aipos_cli.clock import iso_z, utc_now

    return iso_z(utc_now() + timedelta(days=delta_days))


def _card(gov: Path, project: str, state: str, task_id: str, *, created_days_ago: float, created_by: str, **extra) -> None:
    from tools.aipos_cli.record_writer import render_markdown
    from tools.aipos_cli.task_loader import queue_root_for

    meta = {"task_id": task_id, "title": f"{task_id} probe", "project": project, "status": state, "task_mode": extra.pop("task_mode", "code"),
            "created_by": created_by, "created_at": _iso(-created_days_ago), **extra}
    _write(queue_root_for(gov) / state / f"{task_id.lower()}.md", render_markdown(meta, f"# {task_id}\n"))


def _ok(rc_out) -> None:
    rc, out, err = rc_out
    assert rc == 0, out + err


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli.clock import utc_now
    from tools.aipos_cli import project_upgrade as _pu  # AIPOS-F314 返工 1: clear_badge_cache 随看板升级页删除, 夹具直接清缓存

    _pu._BADGE_CACHE.clear()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT",
                "LYBRA_WORKSPACE_ROOT", "LYBRA_DRIVER_INSTANCE", "USER"):
        monkeypatch.delenv(var, raising=False)
    hroot = home / "lybra-home"
    for name, actor in ((M, ADV_A), (S, ADV_S), (T, ADV_S), (Q, ADV_S)):
        _ok(_cli("project", "new", name, "--home-root", str(hroot), "--actor", actor))
    gm, gs, gt, gq = (hroot / n for n in (M, S, T, Q))
    repos = {}
    for name in ("web-r", "app-r"):
        repos[name] = tmp_path / "repos" / name
        repos[name].mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repos[name]), check=True)
    pj = json.loads((gm / "project.json").read_text(encoding="utf-8"))
    pj.pop("code_repo", None)
    pj["repos"] = {"default": "web-r", "items": {k: str(v) for k, v in repos.items()}}
    (gm / "project.json").write_text(json.dumps(pj, ensure_ascii=False, indent=2), encoding="utf-8")
    # manual-gate era cards (no gate records): frozen through the product command; one older unlinked card stays unfrozen
    for tid, state in (("L-1", "claimed"), ("L-2", "blocked"), ("L-3", "completed"), ("L-4", "claimed")):
        _card(gm, M, state, tid, created_days_ago=60, created_by=ADV_A)
    _card(gm, M, "completed", "O-1", created_days_ago=30, created_by=ADV_A)
    # published by an instance that drives no envelope of the project -> grouped by its lane, not as a subproject of its own
    _card(gm, M, "completed", "P-1", created_days_ago=20, created_by=f"planner.{M}.h1", lane={"repo": "app-r"})
    init_governance_repo(hroot)
    _ok(_cli("project", "freeze-legacy", "--workspace-root", str(gm), "--task-ids", "L-1", "L-2", "L-3", "L-4",
             "--reason", "manual-gate era backlog (rig)", "--actor", ADV_A, "--confirm"))
    for argv in (("add-milestone", "--id", "MA", "--lane", "web-r", "--title", "web ready", "--status", "active", "--target-date",
                  (utc_now() - timedelta(days=2)).date().isoformat()),
                 ("add-criterion", "--milestone", "MA", "--id", "CA1", "--statement", "web tests green", "--verify", "auto"),
                 ("add-milestone", "--id", "MB", "--lane", "app-r", "--title", "app ready", "--status", "active"),
                 ("add-criterion", "--milestone", "MB", "--id", "CB1", "--statement", "app tests green", "--verify", "auto"),
                 ("add-milestone", "--id", "MD", "--lane", "web-r", "--title", "skeleton", "--status", "done"),
                 ("add-criterion", "--milestone", "MD", "--id", "CD1", "--statement", "skeleton runs", "--verify", "auto")):
        _ok(_cli("roadmap", argv[0], "--workspace-root", str(gm), *argv[1:], "--confirm", "--actor", ADV_A))
    web, app = {"repo": "web-r", "paths": ["src/"], "roles": ["executor"]}, {"repo": "app-r", "paths": ["src/"], "roles": ["executor"]}
    _card(gm, M, "claimed", "A-1", created_days_ago=0, created_by=ADV_A, lane=web, milestone="MA", criteria=["CA1"])
    _card(gm, M, "pending", "A-2", created_days_ago=0, created_by=ADV_A, lane=web)
    _card(gm, M, "completed", "A-3", created_days_ago=0, created_by=ADV_A, lane=web, milestone="MD", criteria=["CD1"])
    _card(gm, M, "claimed", "B-1", created_days_ago=0, created_by=ADV_B, lane=app, milestone="MB", criteria=["CB1"])
    _card(gm, M, "blocked", "B-2", created_days_ago=0, created_by=ADV_B, lane=app, milestone="MB", criteria=["CB1"])
    _card(gm, M, "completed", "B-3", created_days_ago=0, created_by=ADV_B, lane=app)
    _card(gm, M, "completed", "B-1R", created_days_ago=0, created_by="gate_derivation", task_mode="audit", reviewed_task_id="B-1")
    # authorization request: G-1 is a docs card, ADV_B only has a code envelope -> loop stopped no_envelope (F180 request card)
    _card(gm, M, "claimed", "G-1", created_days_ago=0, created_by=ADV_B, task_mode="docs", lane=app)
    now = utc_now()
    _policy(gm, "pol_f181_b_code_1", who=ADV_B, max_tasks=20, task_mode="code", active_from=now - timedelta(days=1),
            expires_at=now + timedelta(days=6))
    _policy(gm, "pol_f181_a_code_1", who=ADV_A, max_tasks=20, task_mode="code", active_from=now - timedelta(days=1),
            expires_at=now + timedelta(days=6))
    _policy(gs, "pol_f181_s_code_1", who=ADV_S, max_tasks=20, task_mode="code", active_from=now - timedelta(days=1),
            expires_at=now + timedelta(days=6))
    _ended_run(gm, "G-1", ADV_B, reason="no_envelope", message="no envelope covers this card")
    for tid, state in (("S-1", "claimed"), ("S-2", "pending"), ("S-3", "completed")):
        _card(gs, S, state, tid, created_days_ago=1, created_by=ADV_S)
    _card(gt, T, "blocked", "T-1", created_days_ago=1, created_by=ADV_S, needs_owner=True, block_reason="probe needs the Owner")
    _card(gq, Q, "blocked", "Q-1", created_days_ago=1, created_by=ADV_S, needs_owner=True, block_reason="paused needs the Owner")
    _git(hroot, "add", "-A")
    _git(hroot, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "fixture: cards")
    _ok(_cli("project", "set-meta", T, "--status", "test", "--home-root", str(hroot), "--confirm", "--actor", ADV_S))
    _ok(_cli("project", "set-meta", Q, "--status", "paused", "--home-root", str(hroot), "--confirm", "--actor", ADV_S))
    return {"home": hroot, "gm": gm, "gs": gs, "gt": gt, "gq": gq, "tmp": tmp_path}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


# ===========================================================================
# item 1: one skeleton / nav everywhere, root redirect, no server paths in the page body
# ===========================================================================


# ===========================================================================
# item 2 / 3: subproject grouping + counts (frozen legacy cards only as history) + test projects hidden
# ===========================================================================


def test_item3_unlinked_window_starts_per_lane(rig):
    """Lane start = earliest add-milestone pointer of that lane's milestones; other lanes = the project's first one."""
    from tools.aipos_cli.decision_log_pointers import pointer_index
    from tools.aipos_cli.roadmap import load_roadmap, milestone_declared_at, roadmap_texts
    from tools.aipos_cli.roadmap_drift import _roadmap_start

    gov = rig["gm"]
    roadmap = load_roadmap(gov)
    entries = pointer_index(gov)["entries"]
    declared = milestone_declared_at(roadmap, entries)
    _show(f"[item3 milestone declared at (from decision_log pointers)] {declared}")
    assert set(declared["milestones"]) == {"MA", "MB", "MD"} and declared["first_pointer"]
    head = roadmap_texts()["decision_summary"].partition("{detail}")[0]
    synthetic = [{"records": [roadmap["rel"]], "decided_at": _iso(-10), "summary": head.format(subcommand="add-milestone", target="MA")},
                 {"records": [roadmap["rel"]], "decided_at": _iso(-2), "summary": head.format(subcommand="add-milestone", target="MB")},
                 {"records": [roadmap["rel"]], "decided_at": _iso(-1), "summary": head.format(subcommand="add-milestone", target="MD")}]
    started = _roadmap_start(gov, roadmap, synthetic)

    def card(repo: str, days: float) -> dict:
        return {"metadata": {"task_id": "X", "lane": {"repo": repo}, "created_at": _iso(-days)}}

    verdicts = {"web-r 5d ago (MA declared 10d ago)": started(card("web-r", 5)),
                "app-r 5d ago (MB declared 2d ago)": started(card("app-r", 5)),
                "app-r 1d ago": started(card("app-r", 1)), "web-r 11d ago": started(card("web-r", 11))}
    _show(f"[item3 per-lane window] {verdicts}")
    assert list(verdicts.values()) == [True, False, True, False]
    assert _roadmap_start(gov, roadmap, [])(card("web-r", 400)) is True  # no pointer at all = behaviour unchanged


def test_item3_status_test_declared_and_inbox_cli_hides(rig):
    from tools.aipos_cli.workspace_config import project_status, project_status_visibility

    assert project_status(rig["gt"]) == "test" and project_status(rig["gq"]) == "paused"
    assert project_status_visibility() == {"inbox_hidden": ("paused", "test"), "board_hidden": ("test",)}
    rc, out, _err = _cli("owner", "inbox", "--home-root", str(rig["home"]))
    line = next(ln for ln in out.splitlines() if "缺省不列" in ln)
    _show(f"[item3 CLI owner inbox hidden line raw] {line}")
    assert f"(已暂停 / 测试项目缺省不列: {T}, {Q}; 加 --include-paused 查看)" == line.strip() or \
        f"(已暂停 / 测试项目缺省不列: {Q}, {T}; 加 --include-paused 查看)" == line.strip()
    assert "T-1" not in out and "Q-1" not in out
    rc, out, _err = _cli("owner", "inbox", "--home-root", str(rig["home"]), "--include-paused")
    assert "T-1" in out and "Q-1" in out


# ===========================================================================
# item 4 / item 5 / declarations - AIPOS-F314(Phase 5-3): the board (web/) is removed; the eight page / nav / badge-cache /
# i18n declaration cases went with it. Kept above: the `rig` fixture (F246 / F247 reuse it) and the two data-layer cases
# (unlinked-card window per lane; project status=test visibility as declared for the inbox CLI and `lybra overview`).
# ===========================================================================
