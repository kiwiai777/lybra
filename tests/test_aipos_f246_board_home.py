"""AIPOS-F246 — board home (one sheet per advisor) / project brief / advisor headline / stall judgment / nav / envelope display.

Rig = temporary HOME + temporary home root (git repo + temporary bare remote) with two projects built through product commands
(`lybra project new`): a customer-shaped project with two enrolled advisors (one with cards, a roadmap and deliverables, one with no
card at all, like a chief advisor) and a single-advisor project whose cards are grouped by lane. Advisors are enrolled the way the
gate lands them (enrollment_log land events + a governance-root connection file with fixture token values that are not secrets).
Project / instance / card names are rig values (the product hard-codes none). The board runs in a thread of the test process and is
shut down afterwards. No real credential, no real governance root, no real gate.

AIPOS-F314 (Phase 5-3): the board under web/ has been removed entirely, so the page-level cases (home cards per advisor and the forbidden-word
guard, the needs-you top three, project brief sections, nav / engineering page, home hot-and-fresh truth cache, declaration i18n) were removed
with it. Kept: the CLI/data-layer cases for the advisor headline command, stall judgment, and the envelope superseded-by-newer-authorization
record (same readers `lybra overview` uses), plus the rig that F249 imports.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import _write, init_governance_repo  # noqa: E402  - single source of rig helpers
from test_aipos_f171_roadmap_board_readonly import _cli, _git  # noqa: E402
from test_aipos_f180_grant_request import _policy  # noqa: E402

C, S = "f246-cust", "f246-solo"  # rig project names
ADV_X, ADV_Y, ADV_S = f"advisor-x.{C}.h1", f"advisor.{C}.h1", f"advisor.{S}.h1"
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def _show(text: str) -> None:
    print(text, flush=True)


def _iso(delta_days: float) -> str:
    from tools.aipos_cli.clock import iso_z, utc_now

    return iso_z(utc_now() + timedelta(days=delta_days))


def _ok(rc_out) -> None:
    rc, out, err = rc_out
    assert rc == 0, out + err


def _card(gov: Path, project: str, state: str, task_id: str, *, title: str, created_by: str, **extra) -> Path:
    from tools.aipos_cli.record_writer import render_markdown
    from tools.aipos_cli.task_loader import queue_root_for

    meta = {"task_id": task_id, "title": title, "project": project, "status": state, "task_mode": extra.pop("task_mode", "code"),
            "created_by": created_by, "created_at": _iso(-1), **extra}
    path = queue_root_for(gov) / state / f"{task_id.lower()}.md"
    _write(path, render_markdown(meta, f"# {task_id}\n"))
    return path


def _age(path: Path, days: float) -> None:
    moment = time.time() - days * 86400
    os.utime(path, (moment, moment))


def _record(gov: Path, kind: str, task_id: str, name: str, *, days: float) -> Path:
    from tools.aipos_cli.record_writer import record_dir

    path = record_dir(gov, kind, task_id) / name
    _write(path, "---\nrecord_type: fixture\n---\n")
    _age(path, days)
    return path


def _enroll(gov: Path, advisors: list[str], *, owner: bool) -> None:
    from tools.aipos_cli.enroll_client import write_role_file
    from tools.aipos_cli.enrollment import _append_enrollment_trail

    tokens = [{"role": "advisor", "role_class": "advisor", "agent_instance": a, "token": f"fixture-f246-{i}-not-a-secret",
               "token_ref": f"fixture-{i}", "scopes": []} for i, a in enumerate(advisors)]
    if owner:
        tokens.append({"role": "owner", "token": "fixture-f246-owner-not-a-secret", "token_ref": "fixture-owner", "scopes": ["owner_confirm"]})
    _write(gov / ".lybra" / "connection.json", json.dumps({"config_version": 1, "governance_root": str(gov),
                                                           "mcp": {"rpc_url": "http://127.0.0.1:1/mcp"}, "tokens": tokens}, indent=2))
    for inst in advisors:
        write_role_file(gov / ".lybra", "advisor", inst, None, slot_by_instance=True)
        _append_enrollment_trail(gov, action="land", code_id=f"enroll_f246_{inst}", role="advisor", instance=inst, by="(agent-enroll)",
                                 reason=f"host={socket.gethostname()} workstation={gov} files=['connection.json', 'role']")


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
    for name, actor in ((C, ADV_X), (S, ADV_S)):
        _ok(_cli("project", "new", name, "--home-root", str(hroot), "--actor", actor))
    gc, gs = hroot / C, hroot / S
    repo = tmp_path / "repos" / "app-r"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    pj = json.loads((gc / "project.json").read_text(encoding="utf-8"))
    pj.pop("code_repo", None)
    pj["repos"] = {"default": "app-r", "items": {"app-r": str(repo)}}
    (gc / "project.json").write_text(json.dumps(pj, ensure_ascii=False, indent=2), encoding="utf-8")
    _enroll(gc, [ADV_X, ADV_Y], owner=True)
    _enroll(gs, [ADV_S], owner=False)
    now = utc_now()
    for gov, who in ((gc, ADV_X), (gc, ADV_Y), (gs, ADV_S)):
        _policy(gov, f"pol_f246_{who.split('.')[0].replace('-', '_')}_{gov.name.replace('-', '_')}", who=who, max_tasks=20, task_mode="code",
                active_from=now - timedelta(days=1), expires_at=now + timedelta(days=6))
    init_governance_repo(hroot)
    for argv in (("add-milestone", "--id", "MX", "--lane", "app-r",
                  "--title", "Android entry wired", "--status", "active", "--target-date", (now - timedelta(days=2)).date().isoformat()),
                 ("add-criterion", "--milestone", "MX", "--id", "CX1", "--statement", "entry screen shows", "--verify", "auto"),
                 ("add-criterion", "--milestone", "MX", "--id", "CX2", "--statement", "upgrade result shows", "--verify", "auto")):
        _ok(_cli("roadmap", argv[0], "--workspace-root", str(gc), *argv[1:], "--confirm", "--actor", ADV_X))
    cards = {
        "fresh": _card(gc, C, "claimed", "X-1", title="X-1 Wire the maintenance page by lock state", created_by=ADV_X,
                       milestone="MX", criteria=["CX1"]),
        "stale": _card(gc, C, "claimed", "X-2", title="X-2: Two phones HTTPS login check", created_by=ADV_X),
        "older": _card(gc, C, "claimed", "X-3", title="X-3 Old validation superseded later", created_by=ADV_X),
        "todo": _card(gc, C, "pending", "X-4", title="X-4 Weekly candidate check", created_by=ADV_X),
        "done": _card(gc, C, "completed", "X-5", title="X-5 Signed package built", created_by=ADV_X,
                      artifacts=[{"criterion": "CX2", "path_glob": "shot.png", "kind": "screenshot"}], milestone="MX", criteria=["CX2"]),
        "solo": _card(gs, S, "claimed", "S-1", title="S-1 Solo lane card", created_by=f"planner.{S}.h1"),
    }
    _age(cards["stale"], 5)
    _record(gc, "claims", "X-2", "claim_X-2_old.md", days=5)
    _age(cards["older"], 9)
    _record(gc, "claims", "X-3", "claim_X-3_old.md", days=9)
    _record(gc, "closures", "X-5", "close_X-5_now.md", days=0.5)
    from tools.aipos_cli.roadmap import card_artifact_dir

    _write(card_artifact_dir(gc, "X-5") / "shot.png", "")
    (card_artifact_dir(gc, "X-5") / "shot.png").write_bytes(PNG)
    _git(hroot, "add", "-A")
    _git(hroot, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "fixture: cards")
    _git(hroot, "push", "-q", "origin", "main")
    return {"home": hroot, "gc": gc, "gs": gs, "tmp": tmp_path, "cards": cards}


def _headline(gov: Path, instance: str, *, actor: str | None = None, confirm: bool = True, **fields) -> tuple[int, str, str]:
    argv = ["project", "headline", "--workspace-root", str(gov), "--instance", instance, "--title", fields.get("title", "Cust"),
            "--now", fields.get("now", "Wiring the maintenance page."), "--done", fields.get("done", "Signed package out.")]
    for key in ("stage", "status"):
        if fields.get(key):
            argv += [f"--{key}", fields[key]]
    if actor:
        argv += ["--actor", actor]
    argv.append("--confirm" if confirm else "--dry-run")
    return _cli(*argv)


def _headline_files(gov: Path) -> list[str]:
    base = gov / "5_tasks" / "records" / "advisor_headlines"
    return sorted(p.relative_to(gov).as_posix() for p in base.rglob("*.md")) if base.is_dir() else []


# ===========================================================================
# item 1: advisor headline command (dry-run / confirm / others refused / Owner / limits) + stale
# ===========================================================================

def test_item1_headline_dry_run_confirm_refusals_owner_and_stale(rig):
    from tools.aipos_cli.advisor_headline import headline_declaration, headline_hint_lines, is_stale, latest_headlines, write_headline
    from tools.aipos_cli.clock import utc_now

    gc = rig["gc"]
    rc, out, err = _headline(gc, ADV_X, confirm=False, stage="delivery")
    _show(f"[item1 dry-run rc={rc}]\n{out}{err}")
    assert rc == 0 and "预演(零写入)" in out and _headline_files(gc) == []
    rc, out, err = _headline(gc, ADV_X, stage="delivery", title="Cust")
    _show(f"[item1 confirm rc={rc}]\n{out}{err}")
    assert rc == 0 and "已写简报" in out and "落账: verdict=PASS" in out
    files = _headline_files(gc)
    assert len(files) == 1 and files[0].startswith(f"5_tasks/records/advisor_headlines/{ADV_X}/headline_{ADV_X}_")
    text = (gc / files[0]).read_text(encoding="utf-8")
    assert "record_type: advisor_headline" in text and f"written_by: {ADV_X}" in text and "fixture-f246" not in text
    assert _git(rig["home"], "status", "--porcelain", "--", f"{C}/5_tasks/records/advisor_headlines") == ""  # landed
    rc, out, err = _headline(gc, ADV_X, actor=ADV_Y)
    _show(f"[item1 other advisor writes X's headline rc={rc}] {err.strip()}")
    assert rc == 1 and "拒(not_self)" in err and len(_headline_files(gc)) == 1
    rc, out, err = _headline(gc, f"advisor-z.{C}.h1")
    _show(f"[item1 not an advisor rc={rc}] {err.strip()}")
    assert rc == 1 and "拒(not_advisor)" in err
    rc, out, err = _headline(rig["gs"], ADV_S, actor="owner")
    _show(f"[item1 Owner writes where no Owner credential rc={rc}] {err.strip()}")
    assert rc == 1 and "拒(no_credential)" in err and "not-a-secret" not in err
    rc, out, err = _headline(gc, ADV_Y, actor="owner", title="Chief", now="Waiting for the customer scope.", done="Takeover review done.")
    _show(f"[item1 Owner writes Y's headline rc={rc}] {out.strip()}")
    assert rc == 0 and "写入方 owner" in out
    limit = headline_declaration()["limits"]["now"]
    rc, out, err = _headline(gc, ADV_X, now="x" * (limit + 1))
    assert rc == 1 and "拒(too_long)" in err
    # stale: a headline written stale_hours ago -> stale; the advisor's loop-status / next hint appears once
    hours = float(headline_declaration()["stale_hours"])
    write_headline(rig["gs"], instance=ADV_S, title="Solo", now_text="Old news.", done="Old done.", confirm=True,
                   moment=utc_now() - timedelta(hours=hours + 1))
    latest = latest_headlines(rig["gs"])[ADV_S]
    hint = headline_hint_lines(rig["gs"])
    _show(f"[item1 stale headline] {latest} | hint={hint}")
    assert is_stale(latest) and len(hint) == 1 and "小时未更新" in hint[0] and f"--instance {ADV_S}" in hint[0]
    assert headline_hint_lines(gc, ADV_X) == []  # fresh = no hint
    assert set(latest_headlines(gc)) == {ADV_X, ADV_Y}


# ===========================================================================
# item 3: stall judgment (inside / outside the threshold, no record at all)
# ===========================================================================

def test_item3_stall_judgment_threshold_and_no_record(rig):
    from tools.aipos_cli.board_home import card_last_activity, home_declaration, stall_rows
    from tools.aipos_cli.clock import utc_now
    from tools.aipos_cli.machine_zone import card_stats

    gc = rig["gc"]
    spec = home_declaration()["stall"]
    assert spec["threshold_hours"] == 48
    rows = [r for r in card_stats(gc)["rows"] if r["group"] == "inflight"]
    judged = {r["task_id"]: r for r in stall_rows(gc, rows, now=utc_now())}
    _show("[item3 stall rows] " + json.dumps({k: {x: v[x] for x in ("last_activity", "activity_source", "idle_hours", "stalled")}
                                               for k, v in judged.items()}, ensure_ascii=False))
    assert judged["X-1"]["stalled"] is False and judged["X-1"]["idle_hours"] < 1
    assert judged["X-2"]["stalled"] is True and 4.9 * 24 < judged["X-2"]["idle_hours"] < 5.1 * 24
    assert judged["X-3"]["stalled"] is True and judged["X-3"]["idle_hours"] > 8.9 * 24
    # a fresh loop run record / claim record = activity: X-2 comes back inside the threshold
    _record(gc, "claims", "X-2", "claim_X-2_new.md", days=1)
    again = {r["task_id"]: r for r in stall_rows(gc, rows, now=utc_now())}
    assert again["X-2"]["stalled"] is False and again["X-2"]["activity_source"] == "claims"
    # no record at all (card file not found either) = stalled, idle unknown
    none = stall_rows(gc, [{"task_id": "NOPE-1", "card_id": "NOPE-1", "title": "missing"}], now=utc_now())[0]
    assert card_last_activity(gc, "NOPE-1") == {"at": None, "source": None} and none["stalled"] is True and none["idle_hours"] is None
    # read-only: the judgment changes no card state
    assert "status: claimed" in rig["cards"]["stale"].read_text(encoding="utf-8")


# ===========================================================================
# item 5: envelope display — an envelope covered by a newer project authorization in use is no longer "in use"
# ===========================================================================

def test_item5_envelope_covered_by_newer_authorization_is_superseded(rig):
    from tools.aipos_cli.autonomy_policy import (
        AUTHORIZATION_FRONTMATTER_ORDER,
        authorization_revision_relpath,
        envelope_overview,
        project_authorization_declaration,
    )
    from tools.aipos_cli.clock import iso_z, utc_now
    from tools.aipos_cli.record_writer import render_markdown

    gc = rig["gc"]
    before = {r["policy_id"]: (r["current"], r["superseded_by"]) for r in envelope_overview(gc)["envelopes"]}
    repo = "app-r"
    now = utc_now()
    record = {"record_type": project_authorization_declaration()["record_type"], "authorization_id": f"auth_{C}", "revision": 1,
              "project": C, "status": "active", "approved_by_owner": True, "owner_approval_ref": "fixture-f246", "action": "grant",
              "revised_at": iso_z(now), "active_from": iso_z(now - timedelta(hours=1)), "expires_at": iso_z(now + timedelta(days=30)),
              "max_tasks": 50, "lanes": [{"repo": repo, "task_modes": ["code", "docs"], "drivers": [ADV_X]}], "hosts": ["h1"],
              "launch_harnesses": [], "zones_open": [], "supersedes_policies": [], "previous_revision": None, "notes": ""}
    meta = {k: record[k] for k in AUTHORIZATION_FRONTMATTER_ORDER}
    _write(gc / authorization_revision_relpath(gc, f"auth_{C}", 1), render_markdown(meta, "# fixture grant\n", AUTHORIZATION_FRONTMATTER_ORDER))
    after = {r["policy_id"]: (r["current"], r["superseded_by"], r["status"]) for r in envelope_overview(gc)["envelopes"]}
    _show(f"[item5 envelopes before] {before}\n[item5 envelopes after authorization] {after}")
    x_pid = next(p for p in after if "advisor_x" in p)
    y_pid = next(p for p in after if p != x_pid)
    assert before[x_pid] == (True, None)
    assert after[x_pid] == (False, f"auth_{C}", "superseded")  # covered (driver + mode + lane) by the newer grant in use
    assert after[y_pid][0] is True and after[y_pid][1] is None  # Y is not a driver of the grant: still in use
    from tools.aipos_cli.board_pages import collect_overview

    card = next(c for c in collect_overview(rig["home"])["projects"] if c["project"] == C)
    _show(f"[item5 engineering overview envelopes in use] {card['envelopes']}")
    assert card["envelopes"]["active"][0] == f"auth_{C}" and x_pid not in card["envelopes"]["active"] and y_pid in card["envelopes"]["active"]


# ===========================================================================
# items 2 / 4 / 6 home page, project brief, nav and truth-cache-over-HTTP cases + declaration i18n — AIPOS-F314: the board under
# web/ has been removed entirely, so these page-level cases were removed with it (readers shared with `lybra overview` stay covered).
# ===========================================================================
