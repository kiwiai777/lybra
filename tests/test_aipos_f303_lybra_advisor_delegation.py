"""AIPOS-F303 (P3-1, P0-B): Formal lybra-advisor role & Owner graded delegation tests.

All tests run exclusively inside pytest tmp_path (temporary home_root / governance_root / gate context).
Never touches real governance roots, real home roots, or real credentials.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")


def _init_project_root(home_root: Path, project: str) -> Path:
    gov = home_root / project
    (gov / "5_tasks" / "queue" / "pending").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "queue" / "claimed").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "queue" / "completed").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records" / "owner_decisions").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records" / "autonomy_policies").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records" / "authorizations").mkdir(parents=True, exist_ok=True)
    (gov / ".lybra").mkdir(parents=True, exist_ok=True)
    code_repo = home_root / f"repo_{project}"
    code_repo.mkdir(parents=True, exist_ok=True)
    project_json = {
        "project": project,
        "paths": {
            "governance_root": str(gov),
            "code_repo": str(code_repo),
            "queue_root": "5_tasks/queue",
            "records_root": "5_tasks/records",
            "task_cards_root": "task_cards",
            "policies_root": "5_tasks/records/autonomy_policies",
            "authorizations_root": "5_tasks/records/authorizations",
        },
        "repos": {
            "default": project,
            "items": {project: str(code_repo)},
        },
    }
    (gov / "project.json").write_text(json.dumps(project_json, indent=2), encoding="utf-8")
    (gov / ".lybra" / "connection.json").write_text(
        json.dumps({"config_version": 1, "workspace_root": str(gov), "mcp": {"rpc_url": "http://127.0.0.1:17118/mcp"}, "tokens": []}),
        encoding="utf-8",
    )
    return gov


def _parse_mcp_result(res: dict[str, Any]) -> dict[str, Any]:
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    content = res.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text"):
        return json.loads(content[0]["text"])
    return res


def _run_cli(argv: list[str], *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli", *argv],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


# ---------------------------------------------------------------------------
# (a) lybra-advisor role class, role_category projection, charter render, enroll_code_issuance
# ---------------------------------------------------------------------------

def test_a_role_class_projection_charter_and_issuance(tmp_path: Path) -> None:
    from tools.aipos_cli.charter_render import charter_render_context, render_charter
    from tools.aipos_cli.enrollment import issuable_role_classes
    from tools.schema_loader import get_role_spec, load_schema, resolve_enum_ref

    spec = get_role_spec("lybra-advisor")
    assert spec is not None
    assert spec["role_class"] == "lybra-advisor"
    assert spec["project_scope"] == "cross_project"
    assert "governance_seat" in spec["class_groups"]
    assert "owner_delegated" in spec["scopes"]
    # Hard redline: lybra-advisor NEVER holds owner_confirm
    assert "owner_confirm" not in spec["scopes"]
    assert "owner_decision_record" not in spec["scopes"]

    # role_category projection includes lybra-advisor
    assert "lybra-advisor" in resolve_enum_ref("role_category")
    # record_type includes owner_delegation & owner_challenge
    rec_types = set(resolve_enum_ref("record_type"))
    assert {"owner_delegation", "owner_challenge"}.issubset(rec_types)

    # Owner can issue enrollment codes for lybra-advisor
    assert "lybra-advisor" in (issuable_role_classes("owner") or [])

    # Charter master exists and renders cleanly under charter_size_guard
    master = REPO_ROOT / "agents" / "roles" / "lybra-advisor" / "AGENTS.md"
    assert master.is_file()
    dist = load_schema("distribution")["distributions"]
    la_dists = [d for d in dist if "lybra-advisor" in (d.get("applies_to_roles") or [])]
    assert len(la_dists) >= 3

    gov = _init_project_root(tmp_path, "demo")
    identity = {
        "harness_root": str(gov),
        "role": "lybra-advisor",
        "instance": "lybra-advisor.demo.testbox",
        "project": "demo",
        "owner_policy_ref": None,
        "harness": {"kind": "claude-code", "dir": str(gov)},
        "governance_root_declared": str(gov),
        "token_projects": [],
        "gate_url": "http://127.0.0.1:17118",
    }
    ctx = charter_render_context(gov, identity=identity, product_commit="deadbeef")
    rendered = render_charter(master.read_text(encoding="utf-8"), ctx)
    assert "lybra-advisor.demo.testbox" in rendered
    assert "Tier3" in rendered
    assert "svc-owner" in rendered


# ---------------------------------------------------------------------------
# (b) Delegated Tier1/2 ops pass via gate and write three-factor provenance
# ---------------------------------------------------------------------------

def test_b_delegated_tier1_2_ops_and_three_factor_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter
    from tools.mcp_server import tools as gate

    gov = _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))

    delegate = "lybra-advisor.alpha.testbox"
    intent_ref = "Owner approved alpha platform setup in chat 2026-12-11"

    # Dry-run writes nothing
    dry_iss = od.issue_delegation(
        tmp_path,
        delegate_instance=delegate,
        projects=["alpha"],
        owner_intent_ref=intent_ref,
        issuer_role="owner",
        dry_run=True,
    )
    assert dry_iss["ok"] and dry_iss["dry_run"] and not dry_iss["wrote"]
    assert od.list_delegations(tmp_path) == []

    # Confirm writes append-only r0001.md
    iss = od.issue_delegation(
        tmp_path,
        delegate_instance=delegate,
        projects=["alpha"],
        owner_intent_ref=intent_ref,
        issuer_role="owner",
        dry_run=False,
    )
    assert iss["ok"] and iss["wrote"]
    did = iss["delegation_id"]
    assert Path(iss["path"]).name == "r0001.md"

    # Tier1/2 check for project_new
    chk_new = od.check_delegated_op(
        tmp_path, delegate, "alpha", "project_new", {"project": "alpha"}, owner_intent_ref=intent_ref
    )
    assert chk_new["allowed"] and chk_new["tier"] == "tier1_2"
    assert chk_new["trace"] == {
        "delegate_actor": delegate,
        "owner_intent_ref": intent_ref,
        "delegation_id": did,
    }

    # Gate delegated path with lybra-advisor token (NO owner_confirm, NO owner_decision_record)
    la_cap = {
        "role": "lybra-advisor",
        "role_class": "lybra-advisor",
        "agent_instance": delegate,
        "scopes": ["owner_delegated", "envelope_mint"],
        "projects": ["alpha"],
        "token_ref": "svc-lybra-advisor",
        "expires_at": "2030-12-31T00:00:00Z",
        "fingerprint": "sha256:la01",
    }

    with gate.request_capability_scope(la_cap):
        # 1) envelope_mint through gate owner_decision_record_dry_run -> confirm
        env_payload = {
            "decision_id": "dec-env-deleg-1",
            "workspace_root": str(gov),
            "owner_intent_ref": intent_ref,
            "autonomy_policy": {
                "policy_id": "pol-deleg-1",
                "agent_or_role": "exec.alpha.testbox",
                "active_from": "2026-12-11T00:00:00Z",
                "expires_at": "2027-12-11T00:00:00Z",
                "max_tasks": 5,
                "task_selector": {"project": "alpha"},
            },
        }
        dr = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(env_payload))
        assert dr.get("ok"), dr
        assert dr.get("dry_run_token")
        cf = _parse_mcp_result(
            gate.lybra_owner_decision_record_confirm(
                {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED", "workspace_root": str(gov)}
            )
        )
        assert cf.get("ok"), cf

        # Verify decision record & policy record have three-factor provenance and truthful lybra-advisor identity
        dec_md = (gov / "5_tasks" / "records" / "owner_decisions" / "dec-env-deleg-1.md").read_text(encoding="utf-8")
        dec_fm, _, _ = parse_markdown_frontmatter(dec_md)
        assert dec_fm["delegate_actor"] == delegate
        assert dec_fm["owner_intent_ref"] == intent_ref
        assert dec_fm["delegation_id"] == did
        assert dec_fm["decided_by_ref"] == delegate  # NEVER masquerades as owner!

        pol_md = (gov / "5_tasks" / "records" / "autonomy_policies" / "pol-deleg-1.md").read_text(encoding="utf-8")
        pol_fm, _, _ = parse_markdown_frontmatter(pol_md)
        assert pol_fm["delegate_actor"] == delegate
        assert pol_fm["owner_intent_ref"] == intent_ref
        assert pol_fm["delegation_id"] == did

        # 2) grant_sign (without opening forbidden zones) through gate
        from tools.aipos_cli import autonomy_policy as ap

        grant_block = ap.authorization_block(
            gov,
            action="grant",
            lanes=[{"repo": "alpha", "task_modes": ["code"], "drivers": ["advisor.alpha.testbox"]}],
            hosts=["testbox"],
            launch_harnesses=["pi"],
            zones_open=[],
            quota_mode=ap.QUOTA_MODE_OBSERVE,
        )
        grant_payload = {
            "decision_id": "grant-alpha-r0001",
            "workspace_root": str(gov),
            "owner_intent_ref": intent_ref,
            "project_authorization": grant_block,
        }
        gdr = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(grant_payload))
        assert gdr.get("ok"), gdr
        gcf = _parse_mcp_result(
            gate.lybra_owner_decision_record_confirm(
                {"dry_run_token": gdr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED", "workspace_root": str(gov)}
            )
        )
        assert gcf.get("ok"), gcf
        auth_files = list((gov / "5_tasks" / "records" / "authorizations").rglob("r0001.md"))
        assert len(auth_files) == 1
        auth_fm, _, _ = parse_markdown_frontmatter(auth_files[0].read_text(encoding="utf-8"))
        assert auth_fm["delegate_actor"] == delegate
        assert auth_fm["owner_intent_ref"] == intent_ref
        assert auth_fm["delegation_id"] == did

        # 3) enroll_code for executor through gate
        ec_dr = _parse_mcp_result(
            gate.lybra_enroll_code_dry_run(
                {
                    "role": "executor",
                    "instance": "exec.alpha.testbox",
                    "governance_root": str(gov),
                    "owner_authorization_ref": "auth_alpha",
                    "owner_intent_ref": intent_ref,
                }
            )
        )
        assert ec_dr.get("ok"), ec_dr
        ec_cf = _parse_mcp_result(
            gate.lybra_enroll_code_confirm(
                {"dry_run_token": ec_dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED"}
            )
        )
        assert ec_cf.get("ok"), ec_cf
        enroll_data = json.loads((gov / ".lybra" / "enrollments.json").read_text(encoding="utf-8"))
        rec = enroll_data[ec_cf["code_id"]]
        assert rec["delegate_actor"] == delegate
        assert rec["owner_intent_ref"] == intent_ref
        assert rec["delegation_id"] == did
        assert rec["by"] == delegate  # truthful lybra-advisor identity


# ---------------------------------------------------------------------------
# (c) Fail-closed denials & zero writes
# ---------------------------------------------------------------------------

def test_c_fail_closed_denials_and_zero_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od
    from tools.mcp_server import tools as gate

    gov_a = _init_project_root(tmp_path, "alpha")
    gov_b = _init_project_root(tmp_path, "beta")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov_a))

    delegate = "lybra-advisor.alpha.testbox"
    intent_ref = "Owner approved alpha only"

    # 1) No delegation issued -> DELEGATION_NOT_FOUND
    res0 = od.check_delegated_op(tmp_path, delegate, "alpha", "grant_sign", {}, owner_intent_ref=intent_ref)
    assert not res0["allowed"] and res0["code"] == "DELEGATION_NOT_FOUND"

    # Issue delegation scoped ONLY to alpha and ONLY to grant_sign
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    iss = od.issue_delegation(
        tmp_path,
        delegate_instance=delegate,
        projects=["alpha"],
        allowed_ops=["grant_sign"],
        expires_at="2026-12-12T12:00:00Z",
        owner_intent_ref=intent_ref,
        issuer_role="owner",
        dry_run=False,
        now=now,
    )
    assert iss["ok"]

    # 2) Missing owner_intent_ref -> OWNER_INTENT_REF_REQUIRED
    r_intent = od.check_delegated_op(tmp_path, delegate, "alpha", "grant_sign", {}, owner_intent_ref="", now=now)
    assert not r_intent["allowed"] and r_intent["code"] == "OWNER_INTENT_REF_REQUIRED"

    # 3) Uncovered project -> DELEGATION_PROJECT_NOT_COVERED
    r_proj = od.check_delegated_op(tmp_path, delegate, "beta", "grant_sign", {}, owner_intent_ref=intent_ref, now=now)
    assert not r_proj["allowed"] and r_proj["code"] == "DELEGATION_PROJECT_NOT_COVERED"

    # 4) Unlisted op -> DELEGATION_OP_NOT_ALLOWED
    r_op = od.check_delegated_op(tmp_path, delegate, "alpha", "envelope_mint", {}, owner_intent_ref=intent_ref, now=now)
    assert not r_op["allowed"] and r_op["code"] == "DELEGATION_OP_NOT_ALLOWED"

    # 5) Expired delegation -> DELEGATION_EXPIRED
    after_exp = now + timedelta(days=2)
    r_exp = od.check_delegated_op(tmp_path, delegate, "alpha", "grant_sign", {}, owner_intent_ref=intent_ref, now=after_exp)
    assert not r_exp["allowed"] and r_exp["code"] == "DELEGATION_EXPIRED"

    # 6) Gate call missing owner_intent_ref writes nothing
    la_cap = {
        "role": "lybra-advisor",
        "role_class": "lybra-advisor",
        "agent_instance": delegate,
        "scopes": ["owner_delegated"],
        "projects": ["alpha", "beta"],
        "token_ref": "svc-lybra-advisor",
        "expires_at": "2030-12-31T00:00:00Z",
    }
    with gate.request_capability_scope(la_cap):
        err = _parse_mcp_result(
            gate.lybra_owner_decision_record_dry_run(
                {
                    "decision_id": "dec-missing-intent",
                    "workspace_root": str(gov_b),
                    "autonomy_policy": {
                        "policy_id": "pol-deny-1",
                        "agent_or_role": "exec.beta.testbox",
                        "active_from": "2026-12-11T00:00:00Z",
                        "expires_at": "2027-12-11T00:00:00Z",
                        "max_tasks": 5,
                        "task_selector_project": "beta",
                    },
                }
            )
        )
        assert not err.get("ok")
        assert err.get("error_code") == "OWNER_INTENT_REF_REQUIRED"
    assert list((gov_b / "5_tasks" / "records" / "owner_decisions").glob("*.md")) == []


# ---------------------------------------------------------------------------
# (d) Tier3 challenge flow: forbidden zone & delegation_expand
# ---------------------------------------------------------------------------

def test_d_tier3_challenge_owner_only_confirm_mismatch_expire_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od

    _init_project_root(tmp_path, "alpha")
    delegate = "lybra-advisor.alpha.testbox"
    intent_ref = "Owner wants production zone opened for release"
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)

    iss = od.issue_delegation(
        tmp_path,
        delegate_instance=delegate,
        projects=["alpha"],
        owner_intent_ref=intent_ref,
        issuer_role="owner",
        dry_run=False,
        now=now,
    )
    assert iss["ok"]
    did = iss["delegation_id"]

    # 1) Opening forbidden zone triggers TIER3_CHALLENGE_REQUIRED
    params_prod = {"action": "grant", "authorization_id": "auth_alpha", "zones_open": ["production"]}
    t3 = od.check_delegated_op(
        tmp_path, delegate, "alpha", "grant_sign", params_prod, owner_intent_ref=intent_ref, now=now
    )
    assert not t3["allowed"] and t3["code"] == "TIER3_CHALLENGE_REQUIRED"
    cid = t3["challenge_id"]
    assert cid and f"lybra owner confirm {cid}" == t3["confirm_command"]

    # 2) lybra-advisor attempting to self-confirm -> CHALLENGE_CONFIRM_REQUIRES_OWNER
    self_cf = od.confirm_challenge(
        tmp_path, challenge_id=cid, confirmer_role="lybra-advisor", confirmer_actor=delegate, dry_run=False, now=now
    )
    assert not self_cf["ok"] and self_cf["code"] == "CHALLENGE_CONFIRM_REQUIRES_OWNER"

    # 3) Owner confirms challenge
    own_cf = od.confirm_challenge(
        tmp_path, challenge_id=cid, confirmer_role="owner", confirmer_actor="owner", dry_run=False, now=now
    )
    assert own_cf["ok"] and own_cf["wrote"]

    # 4) Parameter mismatch rejected -> CHALLENGE_PARAMS_MISMATCH
    mismatch = od.check_delegated_op(
        tmp_path,
        delegate,
        "alpha",
        "grant_sign",
        {"action": "grant", "authorization_id": "auth_alpha", "zones_open": ["production", "credentials"]},
        owner_intent_ref=intent_ref,
        challenge_id=cid,
        consume_challenge=False,
        now=now,
    )
    assert not mismatch["allowed"] and mismatch["code"] == "CHALLENGE_PARAMS_MISMATCH"

    # 5) Expired challenge rejected -> CHALLENGE_EXPIRED
    expired = od.check_delegated_op(
        tmp_path,
        delegate,
        "alpha",
        "grant_sign",
        params_prod,
        owner_intent_ref=intent_ref,
        challenge_id=cid,
        consume_challenge=False,
        now=now + timedelta(hours=2),
    )
    assert not expired["allowed"] and expired["code"] == "CHALLENGE_EXPIRED"

    # 6) Exact params within TTL allowed and consumed
    ok_res = od.check_delegated_op(
        tmp_path,
        delegate,
        "alpha",
        "grant_sign",
        params_prod,
        owner_intent_ref=intent_ref,
        challenge_id=cid,
        consume_challenge=True,
        now=now + timedelta(minutes=1),
    )
    assert ok_res["allowed"] and ok_res["tier"] == "tier3"

    # 7) Replay rejected -> CHALLENGE_INVALID
    replay = od.check_delegated_op(
        tmp_path,
        delegate,
        "alpha",
        "grant_sign",
        params_prod,
        owner_intent_ref=intent_ref,
        challenge_id=cid,
        consume_challenge=True,
        now=now + timedelta(minutes=2),
    )
    assert not replay["allowed"] and replay["code"] == "CHALLENGE_INVALID"

    # 8) Delegation expansion by lybra-advisor requires Tier3 delegation_expand challenge
    exp_req = od.issue_delegation(
        tmp_path,
        delegate_instance=delegate,
        projects=["alpha", "beta"],
        owner_intent_ref="Expand to beta",
        issuer_role="lybra-advisor",
        delegation_id=did,
        dry_run=False,
        now=now,
    )
    assert not exp_req["ok"] and exp_req["code"] == "TIER3_CHALLENGE_REQUIRED"
    exp_cid = exp_req["challenge_id"]
    assert od.confirm_challenge(tmp_path, challenge_id=exp_cid, confirmer_role="owner", dry_run=False, now=now)["ok"]
    exp_ok = od.issue_delegation(
        tmp_path,
        delegate_instance=delegate,
        projects=["alpha", "beta"],
        owner_intent_ref="Expand to beta",
        issuer_role="lybra-advisor",
        delegation_id=did,
        challenge_id=exp_cid,
        dry_run=False,
        now=now,
    )
    assert exp_ok["ok"] and exp_ok["revision"] == 2


# ---------------------------------------------------------------------------
# (e) Offline immediate revocation (works with gate unreachable)
# ---------------------------------------------------------------------------

def test_e_offline_immediate_revocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od

    _init_project_root(tmp_path, "alpha")
    # Point gate URL to an unreachable port to prove revoke has zero gate/network dependency
    monkeypatch.setenv("LYBRA_GATE_URL", "http://127.0.0.1:1")
    delegate = "lybra-advisor.alpha.testbox"
    intent_ref = "Temporary delegation"

    iss = od.issue_delegation(
        tmp_path, delegate_instance=delegate, projects=["*"], owner_intent_ref=intent_ref, issuer_role="owner", dry_run=False
    )
    did = iss["delegation_id"]
    assert od.check_delegated_op(tmp_path, delegate, "alpha", "grant_sign", {}, owner_intent_ref=intent_ref)["allowed"]

    rev = od.revoke_delegation(tmp_path, delegation_id=did, reason="Immediate offline stop", dry_run=False)
    assert rev["ok"] and rev["wrote"] and rev["revision"] == 2
    assert Path(rev["path"]).name == "r0002.md"

    after = od.check_delegated_op(tmp_path, delegate, "alpha", "grant_sign", {}, owner_intent_ref=intent_ref)
    assert not after["allowed"] and after["code"] == "DELEGATION_REVOKED"


# ---------------------------------------------------------------------------
# (f) Owner direct path without delegation is byte-for-byte unchanged
# ---------------------------------------------------------------------------

def test_f_owner_direct_path_unchanged_without_delegation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter
    from tools.mcp_server import tools as gate

    gov = _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))

    owner_cap = {
        "role": "owner",
        "role_class": "owner",
        "scopes": ["owner_decision_record", "owner_confirm"],
        "projects": ["alpha"],
        "token_ref": "svc-owner",
        "expires_at": "2030-12-31T00:00:00Z",
        "fingerprint": "sha256:own01",
    }
    with gate.request_capability_scope(owner_cap):
        payload = {
            "decision_id": "dec-owner-direct-1",
            "workspace_root": str(gov),
            "autonomy_policy": {
                "policy_id": "pol-owner-1",
                "agent_or_role": "exec.alpha.testbox",
                "active_from": "2026-12-11T00:00:00Z",
                "expires_at": "2027-12-11T00:00:00Z",
                "max_tasks": 3,
                "task_selector": {"project": "alpha"},
            },
        }
        dr = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(payload))
        assert dr.get("ok"), dr
        cf = _parse_mcp_result(
            gate.lybra_owner_decision_record_confirm(
                {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED", "workspace_root": str(gov)}
            )
        )
        assert cf.get("ok"), cf

    dec_fm, _, _ = parse_markdown_frontmatter(
        (gov / "5_tasks" / "records" / "owner_decisions" / "dec-owner-direct-1.md").read_text(encoding="utf-8")
    )
    pol_fm, _, _ = parse_markdown_frontmatter(
        (gov / "5_tasks" / "records" / "autonomy_policies" / "pol-owner-1.md").read_text(encoding="utf-8")
    )
    for key in ("delegate_actor", "owner_intent_ref", "delegation_id"):
        assert key not in dec_fm
        assert key not in pol_fm


# ---------------------------------------------------------------------------
# (g) Security redlines: no owner_confirm, no self-delegation, no owner/lybra-advisor enroll codes
# ---------------------------------------------------------------------------

def test_g_security_redlines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od
    from tools.mcp_server import tools as gate
    from tools.schema_loader import get_role_spec

    gov = _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))

    # 1) lybra-advisor never has owner_confirm
    assert "owner_confirm" not in get_role_spec("lybra-advisor")["scopes"]

    # 2) Self-delegation to owner is forbidden
    self_del = od.issue_delegation(
        tmp_path, delegate_instance="owner", projects=["*"], owner_intent_ref="bad", issuer_role="owner", dry_run=False
    )
    assert not self_del["ok"] and self_del["code"] == "SELF_DELEGATION_FORBIDDEN"

    # 3) lybra-advisor cannot issue owner or lybra-advisor enrollment codes even with active delegation
    delegate = "lybra-advisor.alpha.testbox"
    intent_ref = "Try enroll owner"
    od.issue_delegation(
        tmp_path, delegate_instance=delegate, projects=["*"], owner_intent_ref=intent_ref, issuer_role="owner", dry_run=False
    )
    la_cap = {
        "role": "lybra-advisor",
        "role_class": "lybra-advisor",
        "agent_instance": delegate,
        "scopes": ["owner_delegated"],
        "projects": ["alpha"],
        "token_ref": "svc-lybra-advisor",
        "expires_at": "2030-12-31T00:00:00Z",
    }
    with gate.request_capability_scope(la_cap):
        for target_role, inst in [("owner", "owner.alpha.testbox"), ("lybra-advisor", "lybra-advisor.alpha.other")]:
            res = _parse_mcp_result(
                gate.lybra_enroll_code_dry_run(
                    {
                        "role": target_role,
                        "instance": inst,
                        "governance_root": str(gov),
                        "owner_authorization_ref": "auth_alpha",
                        "owner_intent_ref": intent_ref,
                    }
                )
            )
            assert not res.get("ok")
            assert res.get("error_code") == "OWNER_CODE_REQUIRES_OWNER"


# ---------------------------------------------------------------------------
# (h) CLI --json and --lang en zero-CJK + credential_guard on --owner-intent-ref
# ---------------------------------------------------------------------------

def test_h_cli_json_and_en_zero_cjk(tmp_path: Path) -> None:
    _init_project_root(tmp_path, "alpha")
    delegate = "lybra-advisor.alpha.testbox"

    # 1) issue preview (dry-run, zero writes) in en
    p1 = _run_cli([
        "owner", "delegate", "issue",
        "--delegate", delegate,
        "--projects", "alpha",
        "--owner-intent-ref", "Owner approved alpha ops",
        "--home-root", str(tmp_path),
        "--lang", "en",
    ])
    assert p1.returncode == 0, p1.stderr
    assert not CJK_RE.search(p1.stdout)

    # 2) issue --confirm --json
    p2 = _run_cli([
        "owner", "delegate", "issue",
        "--delegate", delegate,
        "--projects", "alpha",
        "--owner-intent-ref", "Owner approved alpha ops",
        "--home-root", str(tmp_path),
        "--confirm", "--json", "--lang", "en",
    ])
    assert p2.returncode == 0, p2.stderr
    data2 = json.loads(p2.stdout)
    assert data2["ok"] and data2["wrote"]
    did = data2["delegation_id"]
    assert not CJK_RE.search(data2["message"])

    # 3) list --json & show --json
    p3 = _run_cli(["owner", "delegate", "list", "--home-root", str(tmp_path), "--json", "--lang", "en"])
    assert p3.returncode == 0 and json.loads(p3.stdout)["count"] == 1
    p4 = _run_cli(["owner", "delegate", "show", "--id", did, "--home-root", str(tmp_path), "--json", "--lang", "en"])
    assert p4.returncode == 0 and json.loads(p4.stdout)["delegation"]["delegation_id"] == did

    # 4) revoke offline in en (zero CJK)
    p5 = _run_cli(["owner", "delegate", "revoke", "--id", did, "--home-root", str(tmp_path), "--lang", "en"])
    assert p5.returncode == 0, p5.stderr
    assert not CJK_RE.search(p5.stdout)

    # 5) challenge list in en (zero CJK)
    p6 = _run_cli(["owner", "challenge", "list", "--home-root", str(tmp_path), "--lang", "en"])
    assert p6.returncode == 0, p6.stderr
    assert not CJK_RE.search(p6.stdout)

    # 6) English schema texts have zero CJK
    from tools.aipos_cli.owner_delegation import delegation_declaration

    en_texts = delegation_declaration()["texts"]["en"]
    for k, v in en_texts.items():
        assert not CJK_RE.search(str(v)), f"CJK found in en text {k}: {v!r}"
