"""AIPOS-F330: which delegation is used when one lybra-advisor instance holds several.

Automatic matching, challenge-bound retry, strict explicit id + pointer to a sufficient sibling, coexistence notice on issue,
unreadable expiry isolation. Everything lives under pytest tmp_path; times derive from the run-time clock.
"""
from __future__ import annotations

import json
import re
import shlex
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f316_full_project_authority_delegation as f316  # noqa: E402
from test_aipos_f316_full_project_authority_delegation import env  # noqa: E402,F401  (fixture reuse)
import test_aipos_f306_master_advancer_and_rebind as f306  # noqa: E402
from test_aipos_f306_master_advancer_and_rebind import rig, two  # noqa: E402,F401  (fixture reuse)
from tools.aipos_cli import owner_delegation as od  # noqa: E402

ADVISOR = f316.DELEGATE
OTHER = "lybra-advisor.alpha.otherbox"
INTENT = f316.INTENT
OPEN_ZONE = "grant_open_forbidden_zone"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
EARLIER = NOW - timedelta(hours=3)
LATER = NOW - timedelta(hours=1)
CJK_RE = f316.CJK_RE


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _issue(home: Path, ops: list[str] | None, at: datetime, *, projects: tuple[str, ...] = ("alpha",), expires: datetime | None = None,
           delegate: str = ADVISOR, did: str | None = None) -> str:
    res = od.issue_delegation(home, delegate_instance=delegate, projects=list(projects), owner_intent_ref=INTENT, allowed_ops=ops,
                              expires_at=_iso(expires) if expires else None, delegation_id=did, dry_run=False, now=at)
    assert res["ok"], res
    return str(res["delegation_id"])


def _check(home: Path, op: str, params: dict[str, Any] | None = None, *, project: str = "alpha", delegate: str = ADVISOR,
           now: datetime = NOW, **kw: Any) -> dict[str, Any]:
    return od.check_delegated_op(home, delegate, project, op, params or {}, owner_intent_ref=INTENT, now=now, **kw)


def _snapshot(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted((home / "_lybra").rglob("*")) if p.is_file()}


def _set_expiry(home: Path, did: str, raw: str) -> None:
    path = sorted((home / "_lybra" / "delegations" / did).glob("r*.md"))[-1]
    text, n = re.subn(r"^expires_at:.*$", lambda _m: f"expires_at: {raw}", path.read_text(encoding="utf-8"), count=1, flags=re.M)
    assert n == 1
    path.write_text(text, encoding="utf-8")


def _confirmed_challenge(home: Path, params: dict[str, Any]) -> str:
    req = _check(home, OPEN_ZONE, params)
    assert req["code"] == "TIER3_CHALLENGE_REQUIRED", req
    done = od.confirm_challenge(home, challenge_id=req["challenge_id"], confirmer_role="owner", now=NOW)
    assert done["ok"], done
    return str(req["challenge_id"])


# --- automatic matching ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("op", "tier"), [("grant_sign", "tier1_2"), (OPEN_ZONE, "delegated_tier3")])
def test_auto_picks_older_delegation_that_covers_the_op(tmp_path: Path, op: str, tier: str) -> None:
    old = _issue(tmp_path, [op], EARLIER)
    _issue(tmp_path, ["project_new"], LATER)
    before = _snapshot(tmp_path)
    res = _check(tmp_path, op)
    assert res["allowed"] and res["tier"] == tier
    assert res["delegation_id"] == res["trace"]["delegation_id"] == res["delegation"]["delegation_id"] == old
    assert _snapshot(tmp_path) == before  # no challenge minted


def test_auto_skips_expired_and_prefers_newest_eligible(tmp_path: Path) -> None:
    _issue(tmp_path, ["grant_sign"], EARLIER)
    mid = _issue(tmp_path, ["grant_sign"], EARLIER + timedelta(minutes=5))
    _issue(tmp_path, ["grant_sign"], LATER, expires=NOW - timedelta(minutes=1))
    assert _check(tmp_path, "grant_sign")["delegation_id"] == mid


@pytest.mark.parametrize("shape", [lambda z: {"zones_open": z}, lambda z: {"project_authorization": {"zones_open": z}}])
@pytest.mark.parametrize("op", ["grant_sign", "grant_extend", "grant_upgrade"])
def test_zones_open_selects_by_escalated_op(tmp_path: Path, op: str, shape: Any) -> None:
    wide = _issue(tmp_path, [op, OPEN_ZONE], EARLIER)
    narrow = _issue(tmp_path, [op], LATER)
    opened = _check(tmp_path, op, shape(["production"]))
    assert opened["allowed"] and opened["op"] == OPEN_ZONE and opened["delegation_id"] == wide
    plain = _check(tmp_path, op, shape([]))
    assert plain["op"] == op and plain["delegation_id"] == narrow


def test_same_second_tie_does_not_depend_on_listing_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for did in ("deleg_b", "deleg_a", "deleg_c"):
        _issue(tmp_path, ["grant_sign"], LATER, did=did)
    real = od.list_delegations
    for order in (False, True):
        monkeypatch.setattr(od, "list_delegations",
                            lambda *a, _r=order, **k: sorted(real(*a, **k), key=lambda r: r["delegation_id"], reverse=_r))
        assert {_check(tmp_path, "grant_sign")["delegation_id"] for _ in range(3)} == {"deleg_a"}


def test_permissions_are_never_combined_across_delegations(tmp_path: Path) -> None:
    op_missing = _issue(tmp_path, ["project_new"], EARLIER)  # alpha, no grant_sign
    _issue(tmp_path, ["grant_sign"], LATER, projects=("beta",))  # grant_sign, not alpha
    res = _check(tmp_path, "grant_sign")
    assert not res["allowed"] and res["code"] == "DELEGATION_OP_NOT_ALLOWED" and res["delegation_id"] == op_missing


def test_refusal_code_comes_from_the_closest_delegation(tmp_path: Path) -> None:
    def auto(op: str = "grant_sign") -> tuple[Any, Any]:
        before = _snapshot(tmp_path) if (tmp_path / "_lybra").exists() else {}
        res = _check(tmp_path, op)
        assert not res["allowed"] and "alternative_delegation_id" not in res
        assert (_snapshot(tmp_path) if before else {}) == before
        return res["code"], res.get("delegation_id")

    assert auto() == ("DELEGATION_NOT_FOUND", None)
    first = _issue(tmp_path, ["grant_sign"], EARLIER)
    second = _issue(tmp_path, ["grant_sign"], LATER)
    od.revoke_delegation(tmp_path, delegation_id=second, now=NOW - timedelta(minutes=30))
    od.revoke_delegation(tmp_path, delegation_id=first, now=NOW - timedelta(minutes=20))
    assert auto() == ("DELEGATION_REVOKED", first)  # most recently revoked
    _issue(tmp_path, ["grant_sign"], EARLIER, expires=NOW - timedelta(hours=2))
    expired = _issue(tmp_path, ["grant_sign"], LATER, expires=NOW)
    assert auto() == ("DELEGATION_EXPIRED", expired)
    beta = _issue(tmp_path, ["grant_sign"], EARLIER, projects=("beta",))
    assert auto() == ("DELEGATION_PROJECT_NOT_COVERED", beta)
    covering = _issue(tmp_path, ["project_new"], EARLIER)
    assert auto() == ("DELEGATION_OP_NOT_ALLOWED", covering)


def test_tier3_challenge_binds_newest_covering_delegation(tmp_path: Path) -> None:
    _issue(tmp_path, ["grant_sign"], EARLIER)
    newest = _issue(tmp_path, ["project_new"], EARLIER + timedelta(minutes=1))
    _issue(tmp_path, ["grant_sign"], LATER, projects=("beta",))
    res = _check(tmp_path, OPEN_ZONE)
    assert res["code"] == "TIER3_CHALLENGE_REQUIRED" and res["delegation_id"] == newest
    assert od.list_challenges(tmp_path)[0]["delegation_id"] == newest


# --- retry with a challenge id -----------------------------------------------------------------------------------------


def test_challenge_stays_usable_after_a_newer_delegation_and_is_single_use(tmp_path: Path) -> None:
    params = {"zones_open": ["production"]}
    old = _issue(tmp_path, ["grant_sign"], EARLIER)
    cid = _confirmed_challenge(tmp_path, params)
    _issue(tmp_path, ["project_new"], NOW)
    ok = _check(tmp_path, OPEN_ZONE, params, challenge_id=cid, consume_challenge=True)
    assert ok["allowed"] and ok["tier"] == "tier3" and ok["trace"]["delegation_id"] == old
    before = _snapshot(tmp_path)
    assert _check(tmp_path, OPEN_ZONE, params, challenge_id=cid)["code"] == "CHALLENGE_INVALID"
    assert _snapshot(tmp_path) == before


def test_challenge_bound_refusals(tmp_path: Path) -> None:
    params = {"zones_open": ["production"]}
    did = _issue(tmp_path, ["grant_sign"], EARLIER)
    _issue(tmp_path, ["grant_sign"], EARLIER, delegate=OTHER)
    cid = _confirmed_challenge(tmp_path, params)
    before = _snapshot(tmp_path)

    def code(**kw: Any) -> str:
        res = _check(tmp_path, kw.pop("op", OPEN_ZONE), kw.pop("params", params), **{"challenge_id": cid, **kw})
        assert not res["allowed"]
        return str(res["code"])

    assert code(challenge_id="chal_missing") == "CHALLENGE_INVALID"
    assert code(delegate=OTHER) == "CHALLENGE_PARAMS_MISMATCH"  # someone else's challenge
    assert code(params={"zones_open": ["credentials"]}) == "CHALLENGE_PARAMS_MISMATCH"
    assert code(op="grant_sign", params={}) == "CHALLENGE_PARAMS_MISMATCH"  # not the op the Owner confirmed
    assert code(project="beta") == "DELEGATION_PROJECT_NOT_COVERED"
    assert _snapshot(tmp_path) == before
    unbound = od.create_challenge(tmp_path, delegate_actor=ADVISOR, op=OPEN_ZONE, project="alpha", params=params, now=NOW)["challenge_id"]
    assert od.confirm_challenge(tmp_path, challenge_id=unbound, confirmer_role="owner", now=NOW)["ok"]
    assert code(challenge_id=unbound) == "CHALLENGE_PARAMS_MISMATCH"
    _issue(tmp_path, ["grant_sign"], NOW, did=did)  # revised after the challenge
    assert code() == "CHALLENGE_PARAMS_MISMATCH"
    od.revoke_delegation(tmp_path, delegation_id=did, now=NOW)
    _issue(tmp_path, ["project_new"], NOW)
    assert code() == "DELEGATION_REVOKED"  # never re-selected onto the newer delegation


# --- explicit id -------------------------------------------------------------------------------------------------------


def test_explicit_id_without_the_op_points_to_the_sufficient_one_and_mints_no_challenge(tmp_path: Path) -> None:
    old = _issue(tmp_path, ["grant_sign"], EARLIER)
    new = _issue(tmp_path, od.full_project_authority_ops(), LATER)
    before = _snapshot(tmp_path)
    for lang in ("zh", "en"):
        res = _check(tmp_path, OPEN_ZONE, delegation_id=old, lang=lang)
        assert not res["allowed"] and res["code"] == "DELEGATION_OP_NOT_ALLOWED" and res["delegation_id"] == old
        assert res["alternative_delegation_id"] == new and "challenge_id" not in res
        assert new in res["alternative_delegation_hint"] and res["alternative_delegation_hint"] in res["message"]
        assert "--delegation-id" in res["message"]
        assert bool(CJK_RE.search(res["message"])) is (lang == "zh")
    assert _snapshot(tmp_path) == before
    assert _check(tmp_path, OPEN_ZONE)["delegation_id"] == new


@pytest.mark.parametrize("why", ["op", "expired", "revoked", "project", "unreadable"])
def test_explicit_id_is_never_silently_replaced(tmp_path: Path, why: str) -> None:
    chosen = _issue(tmp_path, ["project_new"] if why == "op" else ["grant_sign"], LATER,
                    projects=("beta",) if why == "project" else ("alpha",), expires=NOW if why == "expired" else None)
    if why == "revoked":
        od.revoke_delegation(tmp_path, delegation_id=chosen, now=NOW)
    if why == "unreadable":
        _set_expiry(tmp_path, chosen, "garbage")
    expected = {"op": "DELEGATION_OP_NOT_ALLOWED", "expired": "DELEGATION_EXPIRED", "revoked": "DELEGATION_REVOKED",
                "project": "DELEGATION_PROJECT_NOT_COVERED", "unreadable": "DELEGATION_EXPIRES_AT_INVALID"}[why]
    foreign = _issue(tmp_path, ["grant_sign"], EARLIER, delegate=OTHER)
    alone = _check(tmp_path, "grant_sign", delegation_id=chosen)
    assert alone["code"] == expected and "alternative_delegation_id" not in alone and foreign not in json.dumps(alone, default=str)
    good = _issue(tmp_path, ["grant_sign"], EARLIER)
    before = _snapshot(tmp_path)
    res = _check(tmp_path, "grant_sign", delegation_id=chosen)
    assert not res["allowed"] and res["code"] == expected and res["delegation_id"] == chosen
    assert res["alternative_delegation_id"] == good
    assert _snapshot(tmp_path) == before


def test_other_instances_delegations_are_neither_used_nor_mentioned(tmp_path: Path) -> None:
    foreign = _issue(tmp_path, od.full_project_authority_ops(), LATER, delegate=OTHER)
    mine = _issue(tmp_path, ["project_new"], EARLIER)
    for kw in ({}, {"delegation_id": mine}, {"delegation_id": foreign}, {"challenge_id": "chal_none"}):
        res = _check(tmp_path, "grant_sign", **kw)
        assert not res["allowed"] and foreign not in json.dumps(res, default=str)
    tier3 = _check(tmp_path, OPEN_ZONE)  # still needs the Owner: several delegations never add up to Tier3
    assert tier3["code"] == "TIER3_CHALLENGE_REQUIRED" and tier3["delegation_id"] == mine


# --- unreadable expiry -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["garbage", "2026-13-45T00:00:00Z", "'2026-13-45T00:00:00Z'"])
def test_unreadable_expiry_is_refused_and_isolated(tmp_path: Path, raw: str) -> None:
    bad = _issue(tmp_path, ["grant_sign"], LATER)
    _set_expiry(tmp_path, bad, raw)
    for kw in ({}, {"delegation_id": bad}):
        res = _check(tmp_path, "grant_sign", **kw)
        assert not res["allowed"] and res["code"] == "DELEGATION_EXPIRES_AT_INVALID" and res["delegation_id"] == bad
        assert bad in res["message"] and raw.strip("'") in res["message"]
    good = _issue(tmp_path, ["grant_sign"], EARLIER)
    assert _check(tmp_path, "grant_sign")["delegation_id"] == good
    listed = od.issue_delegation(tmp_path, delegate_instance=ADVISOR, projects=["alpha"], owner_intent_ref=INTENT, dry_run=True, now=NOW)
    assert [c["delegation_id"] for c in listed["coexisting_delegations"]] == [good]


def test_unreadable_latest_revision_never_falls_back_to_the_previous_one(tmp_path: Path) -> None:
    did = _issue(tmp_path, ["grant_sign"], EARLIER)
    od.revoke_delegation(tmp_path, delegation_id=did, now=LATER)
    _set_expiry(tmp_path, did, "[broken")  # the whole revoking revision no longer parses
    res = _check(tmp_path, "grant_sign")
    assert not res["allowed"] and res["code"] == "DELEGATION_EXPIRES_AT_INVALID" and res["delegation_id"] == did
    assert "r0002.md" in res["message"]
    assert od.revoke_delegation(tmp_path, delegation_id=did, now=NOW)["ok"]  # the Owner can still revoke it for good
    assert _check(tmp_path, "grant_sign")["code"] == "DELEGATION_REVOKED"


def test_empty_expiry_is_still_open_ended(tmp_path: Path) -> None:
    did = _issue(tmp_path, ["grant_sign"], LATER)
    _set_expiry(tmp_path, did, "''")
    assert _check(tmp_path, "grant_sign", now=NOW + timedelta(days=9999))["delegation_id"] == did


# --- notice on issue / rebind ------------------------------------------------------------------------------------------


def test_issue_lists_overlapping_delegations_still_in_force(tmp_path: Path) -> None:
    home = tmp_path / "home with space"
    home.mkdir()
    old = _issue(home, ["grant_sign", "project_new"], EARLIER, projects=("*",))
    _issue(home, ["grant_sign"], EARLIER, projects=("beta",))
    _issue(home, ["grant_sign"], EARLIER, expires=LATER)
    _issue(home, ["grant_sign"], EARLIER, delegate=OTHER)
    gone = _issue(home, ["grant_sign"], EARLIER)
    od.revoke_delegation(home, delegation_id=gone, now=LATER)
    for dry_run, lang in ((True, "en"), (False, "zh")):
        res = od.issue_delegation(home, delegate_instance=ADVISOR, projects=["alpha"], owner_intent_ref=INTENT,
                                  allowed_ops=["project_new", "enroll_code"], dry_run=dry_run, now=NOW, lang=lang)
        (item,) = res["coexisting_delegations"]
        assert item["delegation_id"] == old and item["projects"] == ["*"]
        assert item["ops_only_in_existing"] == ["grant_sign"] and item["ops_only_in_new"] == ["enroll_code"]
        assert item["revoke_command"] in res["message"]
        assert bool(CJK_RE.search(res["message"])) is (lang == "zh")
    assert "coexisting" not in Path(res["path"]).read_text(encoding="utf-8")  # a hint, never part of the archive
    new = res["delegation_id"]
    # revising the new one does not list itself; the copied command really revokes, after which the notice is gone
    revised = od.issue_delegation(home, delegate_instance=ADVISOR, projects=["alpha"], owner_intent_ref=INTENT,
                                  allowed_ops=["project_new"], delegation_id=new, dry_run=True, now=NOW)
    assert [c["delegation_id"] for c in revised["coexisting_delegations"]] == [old]
    argv = shlex.split(item["revoke_command"])
    assert argv[0] == "lybra"
    rc, out = f316._cli(argv[1:])
    assert rc == 0, out
    clean = od.issue_delegation(home, delegate_instance=ADVISOR, projects=["alpha"], owner_intent_ref=INTENT,
                                allowed_ops=["project_new"], delegation_id=new, dry_run=True, now=NOW, lang="en")
    assert clean["coexisting_delegations"] == [] and "\n" not in clean["message"]


def test_rebind_notice_never_lists_the_delegation_it_revokes(tmp_path: Path) -> None:
    old = _issue(tmp_path, ["grant_sign"], EARLIER)
    kept = _issue(tmp_path, ["project_new"], EARLIER, delegate=OTHER)
    for dry_run in (True, False):
        res = od.rebind_delegation(tmp_path, from_delegation=old, to_instance=OTHER, owner_intent_ref=INTENT, dry_run=dry_run, now=NOW)
        assert [c["delegation_id"] for c in res["coexisting_delegations"]] == [kept]
        assert res["coexisting_delegations"][0]["revoke_command"] in res["message"]


# --- declarations ------------------------------------------------------------------------------------------------------


def test_selection_rules_and_texts_are_declared() -> None:
    decl = od.delegation_declaration()
    sel = decl["selection"]
    assert sel["alternative_fields"] == ["alternative_delegation_id", "alternative_delegation_hint"]
    assert sel["coexisting_field"] == "coexisting_delegations"
    assert callable(getattr(od, sel["single_implementation"].rsplit(".", 1)[1]))
    for key in ("alternative_delegation_hint", "delegation_expiry_unreadable", "coexisting_notice", "coexisting_item", "coexisting_revoke_cmd"):
        zh, en = decl["texts"]["zh"][key], decl["texts"]["en"][key]
        assert set(re.findall(r"{(\w+)}", zh)) == set(re.findall(r"{(\w+)}", en)), key
        assert not CJK_RE.search(en), key


# --- real entries ------------------------------------------------------------------------------------------------------


def _gate(verb: str, args: dict[str, Any], cap: dict[str, Any] | None = None) -> dict[str, Any]:
    from tools.mcp_server import tools as gate

    with gate.request_capability_scope(dict(cap or f316.ADVISOR_CAP)):
        return f316._parse_mcp_result(gate.TOOL_HANDLERS[verb](args))


def _confirm_args(env: dict[str, Any], token: str) -> dict[str, Any]:
    return {"dry_run_token": token, "owner_confirmation_token": "OWNER_CONFIRMED", "workspace_root": str(env["gov"])}


def test_gate_two_phase_uses_and_records_the_matching_delegation(env: dict[str, Any]) -> None:
    wide = _issue(env["home"], ["grant_sign", OPEN_ZONE], EARLIER)
    _issue(env["home"], ["project_new"], LATER)
    dry = _gate("lybra_owner_decision_record_dry_run", f316._grant_payload(env, "f330-1", ["production"]))
    assert dry.get("ok") and dry.get("dry_run_token"), dry
    _issue(env["home"], ["grant_sign", OPEN_ZONE], NOW)  # a newer match between the two hops must not take over
    done = _gate("lybra_owner_decision_record_confirm", _confirm_args(env, dry["dry_run_token"]))
    assert done.get("ok"), done
    (rec,) = f316._auth_records(env)
    assert rec["fm"]["delegation_id"] == wide and f316._challenge_files(env["home"]) == []


def test_gate_confirm_refuses_when_the_pinned_delegation_is_revoked_in_between(env: dict[str, Any]) -> None:
    other = _issue(env["home"], ["grant_sign"], EARLIER)
    pinned = _issue(env["home"], ["grant_sign"], LATER)
    dry = _gate("lybra_owner_decision_record_dry_run", f316._grant_payload(env, "f330-2", []))
    assert dry.get("ok"), dry
    od.revoke_delegation(env["home"], delegation_id=pinned)
    done = _gate("lybra_owner_decision_record_confirm", _confirm_args(env, dry["dry_run_token"]))
    assert not done.get("ok") and done["error_code"] == "DELEGATION_REVOKED" and done["delegation_id"] == pinned
    assert done["alternative_delegation_id"] == other and f316._auth_records(env) == []


def test_gate_and_cli_surface_the_alternative(env: dict[str, Any]) -> None:
    old = _issue(env["home"], ["grant_sign"], EARLIER)
    new = _issue(env["home"], ["grant_sign", OPEN_ZONE], LATER)
    res = _gate("lybra_owner_decision_record_dry_run", {**f316._grant_payload(env, "f330-3", ["production"]), "delegation_id": old})
    assert res["error_code"] == "DELEGATION_OP_NOT_ALLOWED" and res["delegation_id"] == old
    assert res["alternative_delegation_id"] == new
    assert res["suggested_next_action"] == res["alternative_delegation_hint"] and new in res["message"]
    f316._FakeGateClient.cap = dict(f316.ADVISOR_CAP)
    argv = f316._grant_sign_argv(env, old)
    for args in (argv, [a for a in argv if a != "--confirm"]):  # confirm and human-readable preview
        rc, out = f316._main_cli(args)
        assert rc != 0 and f"--delegation-id {new}" in out, out
    preview = [a for a in argv if a != "--confirm"] + ["--json"]
    rc, out = f316._main_cli(preview)
    assert json.loads(out)["previews"][0]["alternative_delegation_id"] == new
    assert f316._challenge_files(env["home"]) == [] and f316._auth_records(env) == []


def test_gate_challenge_retry_after_a_newer_delegation(env: dict[str, Any]) -> None:
    old = _issue(env["home"], ["grant_sign"], EARLIER)
    payload = f316._grant_payload(env, "f330-4", ["production"])
    cid = _gate("lybra_owner_decision_record_dry_run", payload)["challenge_id"]
    # an advisor cannot confirm its own challenge, however many delegations it holds
    assert _gate("lybra_owner_challenge_confirm_dry_run", {"challenge_id": cid})["error_code"] == "CHALLENGE_CONFIRM_REQUIRES_OWNER"
    assert od.confirm_challenge(env["home"], challenge_id=cid, confirmer_role="owner")["ok"]
    _issue(env["home"], ["project_new"], NOW)
    dry = _gate("lybra_owner_decision_record_dry_run", {**payload, "challenge_id": cid})
    assert dry.get("ok"), dry
    assert _gate("lybra_owner_decision_record_confirm", _confirm_args(env, dry["dry_run_token"])).get("ok")
    assert f316._auth_records(env)[0]["fm"]["delegation_id"] == old
    replay = _gate("lybra_owner_decision_record_dry_run", {**payload, "challenge_id": cid})
    assert replay["error_code"] == "CHALLENGE_INVALID"


def test_issue_notice_via_cli_preview_and_gate(env: dict[str, Any]) -> None:
    old = _issue(env["home"], ["grant_sign"], EARLIER)
    before = _snapshot(env["home"])
    argv = ["owner", "delegate", "issue", "--delegate", ADVISOR, "--projects", "alpha", "--ops", "project_new",
            "--owner-intent-ref", INTENT, "--home-root", str(env["home"]), "--lang", "en"]
    rc, out = f316._cli(argv)
    assert rc == 0 and f"lybra owner delegate revoke {old} --home-root" in out and not CJK_RE.search(out), out
    rc, out = f316._cli([*argv, "--json"])
    assert [c["delegation_id"] for c in json.loads(out)["coexisting_delegations"]] == [old]
    assert _snapshot(env["home"]) == before
    gate_dry = _gate("lybra_owner_delegation_issue_dry_run",
                     {"delegate_instance": ADVISOR, "projects": ["alpha"], "owner_intent_ref": INTENT}, f316.OWNER_CAP)
    assert [c["delegation_id"] for c in gate_dry["coexisting_delegations"]] == [old] and old in gate_dry["message"]
    rc, rep = f316._issue_via_cli(env, ["--ops", "project_new"])
    assert rc == 0 and [c["delegation_id"] for c in rep["result"]["coexisting_delegations"]] == [old] and old in rep["message"]


def test_driver_entry_selects_by_project_advance(env: dict[str, Any]) -> None:
    home, gov = env["home"], env["gov"]
    _issue(home, ["project_advance"], LATER, delegate=OTHER)
    narrow = _issue(home, ["project_new"], LATER)
    assert od.resolve_driver_delegation(home, gov, ADVISOR)["code"] == "DELEGATION_OP_NOT_ALLOWED"
    old = _issue(home, ["project_advance"], EARLIER)
    ok = od.resolve_driver_delegation(home, gov, ADVISOR)
    assert ok["allowed"] and ok["delegation_id"] == ok["trace"]["delegation_id"] == old
    pinned = od.resolve_driver_delegation(home, gov, ADVISOR, delegation_id=narrow)
    assert not pinned["allowed"] and pinned["alternative_delegation_id"] == old
    _set_expiry(home, old, "garbage")
    od.revoke_delegation(home, delegation_id=narrow)
    assert od.resolve_driver_delegation(home, gov, ADVISOR)["code"] == "DELEGATION_EXPIRES_AT_INVALID"


def test_loop_start_runs_on_the_delegation_that_covers_project_advance(two, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    gov = Path(two.gov)
    project = json.loads((gov / "project.json").read_text(encoding="utf-8"))["project"]
    home = Path(f306._loop_env(two, monkeypatch, token_role_class="advisor"))
    card = f306.f134.OTA_CARD
    f306._lane_card(gov, card, "ota")

    def start() -> Any:
        return f306.run_loop(card, two.gov, actor=f306.MASTER_LOOP, out=f316.io.StringIO(), watch=f306._stop_watch, max_wait=1, interval=0.05)

    _issue(home, ["project_new"], LATER, projects=(project,), delegate=f306.MASTER_LOOP)
    refused = start()
    assert "[DELEGATION_OP_NOT_ALLOWED]" in refused.message and not f306._loop_records(gov, card)
    old = _issue(home, ["project_advance"], EARLIER, projects=(project,), delegate=f306.MASTER_LOOP)
    res = start()
    records = f306._loop_records(gov, card)
    assert records, res.message
    assert f306._fm(records[-1])[0]["delegation_id"] == old
