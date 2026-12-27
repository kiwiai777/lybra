"""AIPOS-F303 (P3-1, P0-B): Formal lybra-advisor role & Owner graded delegation tests.

All tests run exclusively inside pytest tmp_path (temporary home_root / governance_root / gate context).
Never touches real governance roots, real home roots, or real credentials.
"""
from __future__ import annotations

import argparse
import contextlib
import io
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
    # AIPOS-F343: 这三条由代码拦截(test_d / test_e / test_g), Owner 裁定不再写进章程
    assert "Owner 的决定由 Owner 做" in rendered
    assert not any(rule in rendered for rule in ("高风险操作只由 Owner 确认", "不持有 Owner 凭据", "委托撤销即停"))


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

    # 8) Delegation expansion by lybra-advisor requires Tier3 delegation_expand challenge (caller = the delegate itself)
    expand_kwargs = dict(
        delegate_instance=delegate,
        projects=["alpha", "beta"],
        owner_intent_ref="Expand to beta",
        issuer_role="lybra-advisor",
        issuer_instance=delegate,
        delegation_id=did,
        now=now,
    )
    # 8a) another advisor instance cannot even request the expansion (DELEGATION_EXPAND_SELF_ONLY, no challenge created)
    cross = od.issue_delegation(tmp_path, dry_run=False, **{**expand_kwargs, "issuer_instance": "lybra-advisor.alpha.otherbox"})
    assert not cross["ok"] and cross["code"] == "DELEGATION_EXPAND_SELF_ONLY" and not cross.get("challenge_id")
    # 8b) preview never creates a challenge (zero-write); the real request does
    exp_prev = od.issue_delegation(tmp_path, dry_run=True, create_challenge_on_tier3=False, **expand_kwargs)
    assert not exp_prev["ok"] and exp_prev["code"] == "TIER3_CHALLENGE_REQUIRED" and not exp_prev.get("challenge_id")
    exp_req = od.issue_delegation(tmp_path, dry_run=False, **expand_kwargs)
    assert not exp_req["ok"] and exp_req["code"] == "TIER3_CHALLENGE_REQUIRED"
    exp_cid = exp_req["challenge_id"]
    assert od.confirm_challenge(tmp_path, challenge_id=exp_cid, confirmer_role="owner", dry_run=False, now=now)["ok"]
    exp_ok = od.issue_delegation(tmp_path, dry_run=False, challenge_id=exp_cid, **expand_kwargs)
    assert exp_ok["ok"] and exp_ok["revision"] == 2
    assert exp_ok["record"]["issued_by"] == delegate and exp_ok["record"]["confirmed_challenge_id"] == exp_cid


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

    # 2) issue --confirm with the gate unreachable (no connection.json in cwd) = refused before touching anything,
    #    zero writes, English error (authorization writes only ever go through the gate; never a local self-assert)
    p2 = _run_cli([
        "owner", "delegate", "issue",
        "--delegate", delegate,
        "--projects", "alpha",
        "--owner-intent-ref", "Owner approved alpha ops",
        "--home-root", str(tmp_path),
        "--confirm", "--json", "--lang", "en",
    ])
    assert p2.returncode == 3, (p2.returncode, p2.stdout, p2.stderr)
    data2 = json.loads(p2.stdout)
    assert not data2["ok"] and data2["early"] and data2["via"] == "gate"
    assert not CJK_RE.search(data2["error"])
    assert list((tmp_path / "_lybra" / "delegations").glob("**/*.md")) == []
    # list / show / revoke below use a delegation written by the single implementation (Owner path)
    from tools.aipos_cli.owner_delegation import issue_delegation

    did = issue_delegation(
        tmp_path, delegate_instance=delegate, projects=["alpha"], owner_intent_ref="Owner approved alpha ops",
        issuer_role="owner", dry_run=False, lang="en",
    )["delegation_id"]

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


# ---------------------------------------------------------------------------
# (i) Gate-routed two-hop: `issue --confirm` / `owner confirm --confirm` go through the gate
#     (in-process fake GateClient → REAL gate handlers; never the real gate on this machine)
# ---------------------------------------------------------------------------

OWNER_CAP = {
    "role": "owner",
    "role_class": "owner",
    "agent_instance": "owner.alpha.testbox",
    "scopes": ["owner_decision_record", "owner_confirm"],
    "projects": ["alpha"],
    "token_ref": "svc-owner",
    "expires_at": "2030-12-31T00:00:00Z",
    "fingerprint": "sha256:own01",
}
ADVISOR_CAP = {
    "role": "lybra-advisor",
    "role_class": "lybra-advisor",
    "agent_instance": "lybra-advisor.alpha.testbox",
    # rework F-5: aligned with roles.schema roles[lybra-advisor].scopes — the formal role never holds owner_decision_record;
    # the delegated decision-record verbs admit it via their declared delegated_scope (owner_delegated)
    "scopes": ["owner_delegated"],
    "projects": ["alpha"],
    "token_ref": "svc-lybra-advisor",
    "expires_at": "2030-12-31T00:00:00Z",
    "fingerprint": "sha256:adv01",
}


class _FakeGateClient:
    """Stands in for confirm_client.GateClient: dispatches call_tool to the REAL gate handlers under a fixed capability.
    Records every (verb, args) so tests can assert the two-hop shape. Never opens a socket."""

    calls: list[tuple[str, dict[str, Any]]] = []

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url
        self.token = token

    def initialize(self) -> dict[str, Any]:
        return {}

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from tools.mcp_server import tools as gate

        _FakeGateClient.calls.append((name, dict(args)))
        with gate.request_capability_scope(dict(_FakeGateClient.cap)):
            return _parse_mcp_result(gate.TOOL_HANDLERS[name](args))


_FakeGateClient.cap = dict(OWNER_CAP)  # type: ignore[attr-defined]


def _install_fake_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    conn = tmp_path / "station" / ".lybra" / "connection.json"
    conn.parent.mkdir(parents=True)
    conn.write_text(
        json.dumps(
            {
                "config_version": 1,
                "mode": "service_v0",
                "mcp": {"rpc_url": "http://127.0.0.1:1/mcp"},
                "tokens": [{"role": "owner", "token": "fake-owner-token", "agent_instance": "owner.alpha.testbox",
                            "token_ref": "svc-owner", "fingerprint": "sha256:own01"}],
            }
        ),
        encoding="utf-8",
    )
    from tools.aipos_cli import confirm_client

    monkeypatch.setattr(confirm_client, "GateClient", _FakeGateClient)
    _FakeGateClient.calls = []
    return conn


def _cli_namespace(argv: list[str]) -> argparse.Namespace:
    from tools.aipos_cli.aipos_cli import build_parser

    return build_parser().parse_args(argv)


def _cli_in_process(argv: list[str]) -> tuple[int, str]:
    from tools.aipos_cli.owner_delegation import run_owner_delegation_cli

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = run_owner_delegation_cli(_cli_namespace(argv))
    return rc, buf.getvalue()


def test_i_gate_routed_issue_and_challenge_confirm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.mcp_server import tools as gate

    _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tmp_path / "alpha"))
    conn = _install_fake_gate(monkeypatch, tmp_path)
    delegate = "lybra-advisor.alpha.testbox"
    intent = "Owner approved alpha ops"

    # 1) Owner: issue --confirm via gate two-hop → revision r0001 written under the gate's home root
    rc, out = _cli_in_process([
        "owner", "delegate", "issue", "--delegate", delegate, "--projects", "alpha", "--owner-intent-ref", intent,
        "--home-root", str(tmp_path), "--confirm", "--json", "--lang", "en", "--connection-json", str(conn),
    ])
    assert rc == 0, out
    rep = json.loads(out)
    assert rep["ok"] and rep["via"] == "gate" and rep["result"]["wrote"] and rep["credential_role"] == "owner"
    assert rep["credential_fingerprint"] and "fake-owner-token" not in out
    did = rep["result"]["delegation_id"]
    verbs = [name for name, _ in _FakeGateClient.calls]
    assert verbs == ["lybra_owner_delegation_issue_dry_run", "lybra_owner_delegation_issue_confirm"]
    revs = sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md"))
    assert revs == ["r0001.md"]
    assert not CJK_RE.search(out)

    before = sorted(str(p) for p in (tmp_path / "_lybra").rglob("*.md"))
    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        # 2) Advisor credential: fresh issue refused gate-side (DELEGATION_ISSUE_REQUIRES_OWNER), nothing written
        denied = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": delegate, "projects": ["alpha"], "owner_intent_ref": intent}
        ))
        assert not denied.get("ok") and denied.get("error_code") == "DELEGATION_ISSUE_REQUIRES_OWNER"
        # expanding someone else's delegation = refused too (no challenge minted)
        cross = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": "lybra-advisor.alpha.otherbox", "projects": ["alpha", "beta"], "owner_intent_ref": intent,
             "delegation_id": did}
        ))
        assert not cross.get("ok") and cross.get("error_code") == "DELEGATION_ISSUE_REQUIRES_OWNER"
        assert sorted(str(p) for p in (tmp_path / "_lybra").rglob("*.md")) == before

        # 3) Advisor: expansion request of its OWN delegation → gate mints the Tier3 challenge (dry-run, no revision yet)
        exp = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": delegate, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did}
        ))
        assert not exp.get("ok") and exp.get("error_code") == "TIER3_CHALLENGE_REQUIRED"
        cid = exp["challenge_id"]
        assert cid.startswith("chal_") and "lybra owner confirm" in exp["confirm_command"]
        assert sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md"]

        # 4) Advisor self-confirm refused (acceptance d) — even with the OWNER_CONFIRMED literal
        self_cf = _parse_mcp_result(gate.lybra_owner_challenge_confirm_dry_run({"challenge_id": cid}))
        assert not self_cf.get("ok") and self_cf.get("error_code") == "CHALLENGE_CONFIRM_REQUIRES_OWNER"
        self_cf2 = _parse_mcp_result(
            gate.lybra_owner_challenge_confirm_confirm({"dry_run_token": "nope", "owner_confirmation_token": "OWNER_CONFIRMED"})
        )
        assert not self_cf2.get("ok") and self_cf2.get("error_code") == "CHALLENGE_CONFIRM_REQUIRES_OWNER"
        assert "`confirmed`" not in (tmp_path / "_lybra" / "challenges" / f"{cid}.md").read_text(encoding="utf-8")
        # the CLI two-hop with the advisor credential says the same (no local fallback)
        _FakeGateClient.cap = dict(ADVISOR_CAP)  # type: ignore[attr-defined]
        rc_adv, out_adv = _cli_in_process([
            "owner", "confirm", cid, "--home-root", str(tmp_path), "--confirm", "--json", "--lang", "en",
            "--connection-json", str(conn),
        ])
        assert rc_adv == 3 and json.loads(out_adv)["error_code"] == "CHALLENGE_CONFIRM_REQUIRES_OWNER", out_adv

    # 5) Owner confirms the challenge through the gate pair (same credential both hops) → status confirmed
    _FakeGateClient.cap = dict(OWNER_CAP)  # type: ignore[attr-defined]
    rc, out = _cli_in_process([
        "owner", "confirm", cid, "--home-root", str(tmp_path), "--confirm", "--json", "--lang", "en",
        "--connection-json", str(conn),
    ])
    assert rc == 0, out
    rep = json.loads(out)
    assert rep["ok"] and rep["result"]["challenge"]["status"] == "confirmed" and rep["result"]["challenge"]["confirmed_by"]
    assert [name for name, _ in _FakeGateClient.calls[-2:]] == [
        "lybra_owner_challenge_confirm_dry_run", "lybra_owner_challenge_confirm_confirm"
    ]
    assert "`confirmed`" in (tmp_path / "_lybra" / "challenges" / f"{cid}.md").read_text(encoding="utf-8")

    # 6) Advisor retries the expansion with challenge_id → r0002 (issued_by = advisor, challenge consumed; r0001 untouched)
    r1_path = tmp_path / "_lybra" / "delegations" / did / "r0001.md"
    r1_before = r1_path.read_text(encoding="utf-8")
    advisor_scope = gate.request_capability_scope(dict(ADVISOR_CAP))
    advisor_scope.__enter__()
    dr = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
        {"delegate_instance": delegate, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did,
         "challenge_id": cid}
    ))
    assert dr.get("ok") and dr.get("dry_run_token"), dr
    cf = _parse_mcp_result(gate.lybra_owner_delegation_issue_confirm(
        {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED"}
    ))
    assert cf.get("ok") and cf["revision"] == 2 and cf["record"]["issued_by"] == delegate
    assert sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md", "r0002.md"]
    assert r1_path.read_text(encoding="utf-8") == r1_before

    # 7) Token replay: the dry-run token is single-use → STALE_DRY_RUN; the consumed challenge → CHALLENGE_INVALID
    replay_tok = _parse_mcp_result(gate.lybra_owner_delegation_issue_confirm(
        {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED"}
    ))
    assert not replay_tok.get("ok") and replay_tok.get("error_code") == "STALE_DRY_RUN"
    replay_chal = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
        {"delegate_instance": delegate, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did,
         "challenge_id": cid}
    ))
    assert not replay_chal.get("ok") and replay_chal.get("error_code") == "CHALLENGE_INVALID"

    # 8) Gate-side gates: unknown parameter / missing token / literal missing, all refuse without writing
    assert _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run({"delegate_instance": delegate, "projects": ["alpha"],
                                                                       "owner_intent_ref": intent, "home_root": "/x"})).get("error_code") == "UNKNOWN_PARAMETER"
    assert _parse_mcp_result(gate.lybra_owner_delegation_issue_confirm({"owner_confirmation_token": "OWNER_CONFIRMED"})).get("error_code") == "MISSING_DRY_RUN_TOKEN"
    assert _parse_mcp_result(gate.lybra_owner_delegation_issue_confirm({"dry_run_token": "abc"})).get("error_code") == "OWNER_CONFIRMATION_REQUIRED"
    advisor_scope.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# (k) credential_guard on --owner-intent-ref (local preview AND gate-routed), lang plumbing
# ---------------------------------------------------------------------------

def test_k_credential_guard_and_lang(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.mcp_server import tools as gate

    _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tmp_path / "alpha"))
    conn = _install_fake_gate(monkeypatch, tmp_path)
    delegate = "lybra-advisor.alpha.testbox"
    leak = "token=sk-live-abcdefghijklmnop1234"

    # 1) local preview: credential-like owner_intent_ref refused, nothing written
    rc, out = _cli_in_process([
        "owner", "delegate", "issue", "--delegate", delegate, "--projects", "alpha", "--owner-intent-ref", leak,
        "--home-root", str(tmp_path), "--json", "--lang", "en",
    ])
    assert rc == 3 and json.loads(out)["code"] == "CREDENTIAL_LEAK_REFUSED", out
    assert not (tmp_path / "_lybra" / "delegations").exists()
    # 2) gate-routed: same refusal comes from the single implementation behind the gate (no token, no write)
    rc, out = _cli_in_process([
        "owner", "delegate", "issue", "--delegate", delegate, "--projects", "alpha", "--owner-intent-ref", leak,
        "--home-root", str(tmp_path), "--confirm", "--json", "--lang", "en", "--connection-json", str(conn),
    ])
    assert rc == 3 and json.loads(out)["error_code"] == "CREDENTIAL_LEAK_REFUSED", out
    assert [name for name, _ in _FakeGateClient.calls] == ["lybra_owner_delegation_issue_dry_run"]
    assert not (tmp_path / "_lybra" / "delegations").exists()
    assert leak not in out
    # 3) default zh messages via gate (lang plumbing defaults to zh)
    rc, out = _cli_in_process([
        "owner", "delegate", "issue", "--delegate", delegate, "--projects", "alpha", "--owner-intent-ref", "ok intent",
        "--home-root", str(tmp_path), "--confirm", "--json", "--connection-json", str(conn),
    ])
    assert rc == 0 and CJK_RE.search(json.loads(out)["message"]), out
    # 4) unknown challenge / bad expiry through the gate are plain refusals (exit 3)
    rc, out = _cli_in_process([
        "owner", "confirm", "chal_does_not_exist", "--home-root", str(tmp_path), "--confirm", "--json",
        "--connection-json", str(conn),
    ])
    assert rc == 3 and json.loads(out)["error_code"] == "CHALLENGE_INVALID", out


# ---------------------------------------------------------------------------
# (j) Tier3 through the decision-record verb: challenge → Owner confirm via gate → retry with challenge_id
# ---------------------------------------------------------------------------

def test_j_tier3_forbidden_zone_challenge_via_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import autonomy_policy as ap
    from tools.aipos_cli.owner_delegation import issue_delegation
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter
    from tools.mcp_server import tools as gate

    gov = _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))
    delegate = "lybra-advisor.alpha.testbox"
    intent = "Owner wants production zone opened for release"
    did = issue_delegation(tmp_path, delegate_instance=delegate, projects=["alpha"], owner_intent_ref=intent,
                           issuer_role="owner", dry_run=False)["delegation_id"]

    def _payload(decision_id: str, zones: list[str], challenge_id: str | None = None) -> dict[str, Any]:
        block = ap.authorization_block(
            gov, action="grant", lanes=[{"repo": "alpha", "task_modes": ["code"], "drivers": ["advisor.alpha.testbox"]}],
            hosts=["testbox"], launch_harnesses=["pi"], zones_open=zones, quota_mode=ap.QUOTA_MODE_OBSERVE,
        )
        payload: dict[str, Any] = {"decision_id": decision_id, "workspace_root": str(gov), "owner_intent_ref": intent,
                                   "project_authorization": block}
        if challenge_id:
            payload["challenge_id"] = challenge_id
        return payload

    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        # 1) Tier3 op → one-time challenge (no dry-run token, nothing written)
        t3 = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-t3-1", ["production"])))
        assert not t3.get("ok") and t3.get("error_code") == "TIER3_CHALLENGE_REQUIRED"
        cid = t3["challenge_id"]
        assert cid.startswith("chal_") and not t3.get("dry_run_token")
        assert list((gov / "5_tasks" / "records" / "authorizations").rglob("r*.md")) == []
        # 2) advisor self-confirm refused
        self_cf = _parse_mcp_result(gate.lybra_owner_challenge_confirm_dry_run({"challenge_id": cid}))
        assert not self_cf.get("ok") and self_cf.get("error_code") == "CHALLENGE_CONFIRM_REQUIRES_OWNER"

    with gate.request_capability_scope(dict(OWNER_CAP)):
        # 3) Owner credential confirms with the SAME params (gate pair)
        dr = _parse_mcp_result(gate.lybra_owner_challenge_confirm_dry_run({"challenge_id": cid}))
        assert dr.get("ok") and dr.get("dry_run_token"), dr
        cf = _parse_mcp_result(gate.lybra_owner_challenge_confirm_confirm(
            {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED"}
        ))
        assert cf.get("ok") and cf["challenge"]["status"] == "confirmed"

    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        # 4) retry with the confirmed challenge → passes; three-factor provenance written
        gdr = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-t3-1", ["production"], cid)))
        assert gdr.get("ok"), gdr
        gcf = _parse_mcp_result(gate.lybra_owner_decision_record_confirm(
            {"dry_run_token": gdr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED", "workspace_root": str(gov)}
        ))
        assert gcf.get("ok"), gcf
        auth_files = list((gov / "5_tasks" / "records" / "authorizations").rglob("r*.md"))
        assert len(auth_files) == 1
        auth_fm, _, _ = parse_markdown_frontmatter(auth_files[0].read_text(encoding="utf-8"))
        assert (auth_fm["delegate_actor"], auth_fm["delegation_id"]) == (delegate, did)
        # 5) params mismatch with a fresh challenge + replay of the consumed one → refused
        t3b = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-t3-2", ["credentials"])))
        assert not t3b.get("ok") and t3b["challenge_id"] != cid
        mismatch = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-t3-2", ["credentials"], cid)))
        assert not mismatch.get("ok") and mismatch.get("error_code") == "CHALLENGE_INVALID"


# ---------------------------------------------------------------------------
# rework helpers (AIPOS-F303A round 1)
# ---------------------------------------------------------------------------

def _challenge_rec(home_root: Path, challenge_id: str) -> dict[str, Any]:
    from tools.aipos_cli import owner_delegation as od

    return next(c for c in od.list_challenges(home_root) if c.get("challenge_id") == challenge_id)


def _md_snapshot(home_root: Path) -> list[str]:
    return sorted(str(p) for p in (home_root / "_lybra").rglob("*.md"))


# ---------------------------------------------------------------------------
# (e2) rework F-1: revoke supersedes the delegation's challenges; re-issue with that challenge_id
#      = DELEGATION_REVOKED at library AND gate-handler level, zero writes (no r0003)
# ---------------------------------------------------------------------------

def test_e2_revoke_blocks_challenge_revival_library_and_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od
    from tools.mcp_server import tools as gate

    _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tmp_path / "alpha"))
    delegate = "lybra-advisor.alpha.testbox"
    intent = "Owner approved alpha ops"
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)

    did = od.issue_delegation(
        tmp_path, delegate_instance=delegate, projects=["alpha"], owner_intent_ref=intent, issuer_role="owner", dry_run=False, now=now
    )["delegation_id"]
    expand_kwargs = dict(
        delegate_instance=delegate, projects=["alpha", "beta"], owner_intent_ref=intent,
        issuer_role="lybra-advisor", issuer_instance=delegate, delegation_id=did, now=now,
    )
    # 1) advisor requests expansion -> challenge bound to r0001; Owner confirms it (confirmed, not yet consumed)
    req = od.issue_delegation(tmp_path, dry_run=False, **expand_kwargs)
    assert req["code"] == "TIER3_CHALLENGE_REQUIRED"
    cid = req["challenge_id"]
    rec = _challenge_rec(tmp_path, cid)
    assert (rec["delegation_id"], rec["base_revision"], rec["params"]["delegate_instance"]) == (did, 1, delegate)
    assert od.confirm_challenge(tmp_path, challenge_id=cid, confirmer_role="owner", dry_run=False, now=now)["ok"]
    # a second, still-pending challenge (different params) under the same delegation
    cid2 = od.issue_delegation(tmp_path, dry_run=False, **{**expand_kwargs, "projects": ["alpha", "gamma"]})["challenge_id"]
    assert _challenge_rec(tmp_path, cid2)["status"] == "pending"

    # 2) Owner revokes: preview lists the challenges that will be superseded and writes nothing
    prev = od.revoke_delegation(tmp_path, delegation_id=did, reason="Immediate stop", dry_run=True, now=now)
    assert prev["ok"] and sorted(prev["superseded_challenges"]) == sorted([cid, cid2])
    assert _challenge_rec(tmp_path, cid)["status"] == "confirmed"
    rev = od.revoke_delegation(tmp_path, delegation_id=did, reason="Immediate stop", dry_run=False, now=now)
    assert rev["ok"] and rev["wrote"] and rev["revision"] == 2 and sorted(rev["superseded_challenges"]) == sorted([cid, cid2])
    assert cid in rev["message"]
    for c in (cid, cid2):
        after = _challenge_rec(tmp_path, c)
        assert after["status"] == "superseded" and after["superseded_reason"] == "delegation_revoked"
        assert after["superseded_by_delegation_revision"] == 2
        assert "`superseded`" in (tmp_path / "_lybra" / "challenges" / f"{c}.md").read_text(encoding="utf-8")
    assert sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md", "r0002.md"]
    snapshot = _md_snapshot(tmp_path)

    # 3) library: advisor re-runs issue carrying the superseded challenge_id -> DELEGATION_REVOKED, no r0003, no new challenge
    again = od.issue_delegation(tmp_path, dry_run=False, challenge_id=cid, **expand_kwargs)
    assert not again["ok"] and again["code"] == "DELEGATION_REVOKED" and not again.get("challenge_id")
    again_pending = od.issue_delegation(tmp_path, dry_run=False, challenge_id=cid2, **{**expand_kwargs, "projects": ["alpha", "gamma"]})
    assert again_pending["code"] == "DELEGATION_REVOKED" and not again_pending.get("challenge_id")
    # without a challenge_id either (not a generic TIER3 / requires-owner answer)
    bare = od.issue_delegation(tmp_path, dry_run=True, create_challenge_on_tier3=False, **expand_kwargs)
    assert bare["code"] == "DELEGATION_REVOKED" and not bare.get("challenge_id")
    assert len(od.list_challenges(tmp_path)) == 2
    assert sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md", "r0002.md"]
    assert _md_snapshot(tmp_path) == snapshot
    # a superseded challenge can no longer be confirmed by the Owner
    assert od.confirm_challenge(tmp_path, challenge_id=cid, confirmer_role="owner", dry_run=False, now=now)["code"] == "CHALLENGE_INVALID"
    assert _md_snapshot(tmp_path) == snapshot

    # 4) gate handler level: same refusal, zero writes
    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        denied = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": delegate, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did, "challenge_id": cid}
        ))
        assert not denied.get("ok") and denied.get("error_code") == "DELEGATION_REVOKED" and not denied.get("challenge_id")
        denied_bare = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": delegate, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did}
        ))
        assert not denied_bare.get("ok") and denied_bare.get("error_code") == "DELEGATION_REVOKED"
        forged = _parse_mcp_result(gate.lybra_owner_delegation_issue_confirm(
            {"dry_run_token": "forged", "owner_confirmation_token": "OWNER_CONFIRMED"}
        ))
        assert not forged.get("ok")
    assert sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md", "r0002.md"]
    assert _md_snapshot(tmp_path) == snapshot
    # CLI challenge list (en, zero CJK) shows delegation + base revision
    rc, out = _cli_in_process(["owner", "challenge", "list", "--home-root", str(tmp_path), "--lang", "en"])
    assert rc == 0 and f"delegation={did}" in out and "base=r0001" in out and "status=superseded" in out
    assert not CJK_RE.search(out)


# ---------------------------------------------------------------------------
# (f2) rework F-2: advisor B cannot expand advisor A's delegation (library + gate), zero challenge / zero writes;
#      Owner confirm preview shows delegation_id, delegate_instance and the before/after diff
# ---------------------------------------------------------------------------

def test_f2_cross_advisor_takeover_refused_and_owner_preview_shows_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import owner_delegation as od
    from tools.mcp_server import tools as gate

    _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(tmp_path / "alpha"))
    advisor_a, advisor_b = "lybra-advisor.alpha.testbox", "lybra-advisor.beta.testbox"
    intent = "Owner approved alpha ops"
    now = datetime.now(timezone.utc).replace(microsecond=0)  # gate handlers run on the wall clock (challenge TTL 3600s since AIPOS-F316 件③)
    did = od.issue_delegation(
        tmp_path, delegate_instance=advisor_a, projects=["alpha"], owner_intent_ref=intent, issuer_role="owner", dry_run=False, now=now
    )["delegation_id"]
    expand = dict(projects=["alpha", "beta"], owner_intent_ref=intent, delegation_id=did, issuer_role="lybra-advisor", now=now)
    snapshot = _md_snapshot(tmp_path)

    # 1) library: B under its own name, or impersonating A -> direct reject, no challenge minted, nothing written
    takeover = od.issue_delegation(tmp_path, delegate_instance=advisor_b, issuer_instance=advisor_b, dry_run=False, **expand)
    assert not takeover["ok"] and takeover["code"] == "DELEGATION_EXPAND_SELF_ONLY" and not takeover.get("challenge_id")
    assert did in takeover["message"]
    impersonate = od.issue_delegation(tmp_path, delegate_instance=advisor_a, issuer_instance=advisor_b, dry_run=False, **expand)
    assert not impersonate["ok"] and impersonate["code"] == "DELEGATION_EXPAND_SELF_ONLY" and not impersonate.get("challenge_id")
    assert od.list_challenges(tmp_path) == [] and _md_snapshot(tmp_path) == snapshot

    # 2) gate handlers: B (owner_delegated) -> refused at the gate, no challenge, no dry-run token; forged confirm refuses
    cap_b = {**ADVISOR_CAP, "agent_instance": advisor_b, "fingerprint": "sha256:adv02"}
    with gate.request_capability_scope(dict(cap_b)):
        g_take = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": advisor_b, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did}
        ))
        assert not g_take.get("ok") and g_take.get("error_code") == "DELEGATION_EXPAND_SELF_ONLY"
        assert not g_take.get("challenge_id") and not g_take.get("dry_run_token")
        g_imp = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": advisor_a, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did}
        ))
        assert not g_imp.get("ok") and g_imp.get("error_code") == "DELEGATION_ISSUE_REQUIRES_OWNER"
        g_cf = _parse_mcp_result(gate.lybra_owner_delegation_issue_confirm(
            {"dry_run_token": "forged", "owner_confirmation_token": "OWNER_CONFIRMED"}
        ))
        assert not g_cf.get("ok")
    assert od.list_challenges(tmp_path) == [] and _md_snapshot(tmp_path) == snapshot

    # 3) A's own request mints the challenge; the Owner confirm preview names delegation / delegate / base / diff
    req = od.issue_delegation(tmp_path, delegate_instance=advisor_a, issuer_instance=advisor_a, dry_run=False, **expand)
    assert req["code"] == "TIER3_CHALLENGE_REQUIRED"
    cid = req["challenge_id"]
    rec = _challenge_rec(tmp_path, cid)
    assert (rec["delegation_id"], rec["delegate_actor"], rec["base_revision"]) == (did, advisor_a, 1)
    body = (tmp_path / "_lybra" / "challenges" / f"{cid}.md").read_text(encoding="utf-8")
    assert f"delegation_id: `{did}`" in body and "base_revision: `1`" in body
    prev = od.confirm_challenge(tmp_path, challenge_id=cid, confirmer_role="owner", dry_run=True, lang="en", now=now)
    assert prev["ok"] and prev["dry_run"] and not prev["wrote"]
    assert (prev["delegation_id"], prev["delegate_instance"], prev["base_revision"]) == (did, advisor_a, 1)
    assert prev["diff"] and "alpha -> alpha,beta" in prev["diff"] and f"{did} r0001 -> r0002" in prev["diff"]
    assert did in prev["message"] and advisor_a in prev["message"]
    assert _challenge_rec(tmp_path, cid)["status"] == "pending"
    with gate.request_capability_scope(dict(OWNER_CAP)):
        dr = _parse_mcp_result(gate.lybra_owner_challenge_confirm_dry_run({"challenge_id": cid, "lang": "en"}))
        assert dr.get("ok"), dr
        assert (dr["delegation_id"], dr["delegate_instance"], dr["base_revision"]) == (did, advisor_a, 1)
        assert "alpha -> alpha,beta" in dr["diff"] and did in dr["message"] and advisor_a in dr["message"]
        assert dr["challenge"]["params"]["delegate_instance"] == advisor_a
        cf = _parse_mcp_result(gate.lybra_owner_challenge_confirm_confirm(
            {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED"}
        ))
        assert cf.get("ok") and cf["delegation_id"] == did and cf["delegate_instance"] == advisor_a and cf["diff"]
    assert not CJK_RE.search(prev["message"] + str(prev["diff"])) and not CJK_RE.search(dr["message"])
    # even with the challenge_id in hand, B still cannot route A's expansion through itself (gate ownership check)
    with gate.request_capability_scope(dict(cap_b)):
        b_use = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": advisor_b, "projects": ["alpha", "beta"], "owner_intent_ref": intent, "delegation_id": did, "challenge_id": cid}
        ))
        assert not b_use.get("ok") and b_use.get("error_code") == "DELEGATION_EXPAND_SELF_ONLY"
    assert sorted(p.name for p in (tmp_path / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md"]
    # A consumes it -> r0002
    ok = od.issue_delegation(tmp_path, delegate_instance=advisor_a, issuer_instance=advisor_a, dry_run=False, challenge_id=cid, **expand)
    assert ok["ok"] and ok["revision"] == 2 and ok["record"]["delegate_instance"] == advisor_a


# ---------------------------------------------------------------------------
# (m) rework F-3: Tier3 digest binds the normalized FULL payload (hosts / lanes / harnesses / quota_mode ...);
#     changing any of them after the Owner confirm = CHALLENGE_PARAMS_MISMATCH; stale base revision = refused
# ---------------------------------------------------------------------------

def test_m_f3_full_payload_digest_and_stale_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.aipos_cli import autonomy_policy as ap
    from tools.aipos_cli import owner_delegation as od
    from tools.mcp_server import tools as gate

    gov = _init_project_root(tmp_path, "alpha")
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))
    delegate = "lybra-advisor.alpha.testbox"
    intent = "Owner wants production zone opened"
    now = datetime.now(timezone.utc).replace(microsecond=0)  # gate handlers run on the wall clock (challenge TTL 3600s since AIPOS-F316 件③)
    did = od.issue_delegation(
        tmp_path, delegate_instance=delegate, projects=["alpha"], owner_intent_ref=intent, issuer_role="owner", dry_run=False, now=now
    )["delegation_id"]
    auth_root = gov / "5_tasks" / "records" / "authorizations"

    def _payload(decision_id: str, *, challenge_id: str | None = None, **overrides: Any) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "lanes": [{"repo": "alpha", "task_modes": ["code"], "drivers": ["advisor.alpha.testbox"]}],
            "hosts": ["testbox"], "launch_harnesses": ["pi"], "zones_open": ["production"], "quota_mode": ap.QUOTA_MODE_OBSERVE,
        }
        kw.update(overrides)
        block = ap.authorization_block(gov, action="grant", **kw)
        payload: dict[str, Any] = {
            "decision_id": decision_id, "workspace_root": str(gov), "owner_intent_ref": intent, "project_authorization": block,
        }
        if challenge_id:
            payload["challenge_id"] = challenge_id
        return payload

    # 1) Tier3 -> challenge; the record keeps the full normalized payload (server stamps excluded) + base revision
    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        t3 = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-f3-1")))
        assert not t3.get("ok") and t3.get("error_code") == "TIER3_CHALLENGE_REQUIRED"
        cid = t3["challenge_id"]
    rec = _challenge_rec(tmp_path, cid)
    assert (rec["delegation_id"], rec["base_revision"]) == (did, 1)
    pa = rec["params"]["project_authorization"]
    assert pa["hosts"] == ["testbox"] and pa["quota_mode"] == ap.QUOTA_MODE_OBSERVE and pa["launch_harnesses"] == ["pi"]
    assert pa["lanes"] == [{"repo": "alpha", "task_modes": ["code"], "drivers": ["advisor.alpha.testbox"]}]
    assert "active_from" not in pa and "revised_at" not in pa

    # 2) Owner confirm preview (library + gate) shows the key params before the confirm
    prev = od.confirm_challenge(tmp_path, challenge_id=cid, confirmer_role="owner", dry_run=True, lang="en", now=now)
    assert prev["ok"] and prev["base_revision"] == 1 and "hosts" in prev["message"] and "quota_mode" in prev["message"]
    with gate.request_capability_scope(dict(OWNER_CAP)):
        dr = _parse_mcp_result(gate.lybra_owner_challenge_confirm_dry_run({"challenge_id": cid, "lang": "en"}))
        assert dr.get("ok") and dr["base_revision"] == 1 and dr["params"]["project_authorization"]["hosts"] == ["testbox"]
        assert "testbox" in dr["message"] and "production" in dr["message"] and not CJK_RE.search(dr["message"])
        cf = _parse_mcp_result(gate.lybra_owner_challenge_confirm_confirm(
            {"dry_run_token": dr["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED"}
        ))
        assert cf.get("ok") and cf["challenge"]["status"] == "confirmed"

    # 3) after the confirm, any other parameter changed -> CHALLENGE_PARAMS_MISMATCH (no dry-run token, nothing written)
    variants = (
        {"hosts": ["otherbox"]},
        {"quota_mode": ap.QUOTA_MODE_HARD_CAP},
        {"launch_harnesses": ["other-harness"]},
        {"lanes": [{"repo": "alpha", "task_modes": ["review"], "drivers": ["advisor.alpha.testbox"]}]},
        {"lanes": [{"repo": "alpha", "task_modes": ["code"], "drivers": ["advisor.other.testbox"]}]},
    )
    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        for changed in variants:
            res = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-f3-1", challenge_id=cid, **changed)))
            assert not res.get("ok") and res.get("error_code") == "CHALLENGE_PARAMS_MISMATCH", (changed, res)
            assert not res.get("dry_run_token")
        assert _challenge_rec(tmp_path, cid)["status"] == "confirmed"
        assert list(auth_root.rglob("r*.md")) == []  # refused before any record work
        # the identical payload (fresh server stamps) still passes; the challenge is consumed at the record confirm
        ok = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run(_payload("grant-f3-1", challenge_id=cid)))
        assert ok.get("ok"), ok
        assert _challenge_rec(tmp_path, cid)["status"] == "confirmed"  # dry-run alone does not consume
        okc = _parse_mcp_result(gate.lybra_owner_decision_record_confirm(
            {"dry_run_token": ok["dry_run_token"], "owner_confirmation_token": "OWNER_CONFIRMED", "workspace_root": str(gov)}
        ))
        assert okc.get("ok"), okc
    assert _challenge_rec(tmp_path, cid)["status"] == "consumed"
    assert len(list(auth_root.rglob("r*.md"))) == 1

    # 4) library: stale base — the Owner revises the delegation after a challenge was minted -> confirm AND consume refused
    did2 = od.issue_delegation(
        tmp_path, delegate_instance="lybra-advisor.gamma.testbox", projects=["alpha"], owner_intent_ref=intent,
        issuer_role="owner", dry_run=False, now=now,
    )["delegation_id"]
    params_prod = {"action": "grant", "authorization_id": "auth_alpha", "zones_open": ["production"]}
    gamma = "lybra-advisor.gamma.testbox"
    cid2 = od.check_delegated_op(tmp_path, gamma, "alpha", "grant_sign", params_prod, owner_intent_ref=intent, now=now)["challenge_id"]
    assert _challenge_rec(tmp_path, cid2)["base_revision"] == 1
    revised = od.issue_delegation(
        tmp_path, delegate_instance=gamma, projects=["alpha", "beta"], owner_intent_ref=intent, issuer_role="owner",
        delegation_id=did2, dry_run=False, now=now,
    )
    assert revised["ok"] and revised["revision"] == 2
    stale_confirm = od.confirm_challenge(tmp_path, challenge_id=cid2, confirmer_role="owner", dry_run=False, lang="en", now=now)
    assert not stale_confirm["ok"] and stale_confirm["code"] == "CHALLENGE_PARAMS_MISMATCH" and did2 in stale_confirm["message"]
    assert _challenge_rec(tmp_path, cid2)["status"] == "pending"
    # a confirmed challenge from before the revision is refused at consume time as well
    did3 = od.issue_delegation(
        tmp_path, delegate_instance="lybra-advisor.delta.testbox", projects=["alpha"], owner_intent_ref=intent,
        issuer_role="owner", dry_run=False, now=now,
    )["delegation_id"]
    delta = "lybra-advisor.delta.testbox"
    cid3 = od.check_delegated_op(tmp_path, delta, "alpha", "grant_sign", params_prod, owner_intent_ref=intent, now=now)["challenge_id"]
    assert od.confirm_challenge(tmp_path, challenge_id=cid3, confirmer_role="owner", dry_run=False, now=now)["ok"]
    assert od.issue_delegation(
        tmp_path, delegate_instance=delta, projects=["alpha", "beta"], owner_intent_ref=intent, issuer_role="owner",
        delegation_id=did3, dry_run=False, now=now,
    )["revision"] == 2
    stale_consume = od.check_delegated_op(
        tmp_path, delta, "alpha", "grant_sign", params_prod, owner_intent_ref=intent, challenge_id=cid3, consume_challenge=True, now=now
    )
    assert not stale_consume["allowed"] and stale_consume["code"] == "CHALLENGE_PARAMS_MISMATCH"
    assert _challenge_rec(tmp_path, cid3)["status"] == "confirmed"
    # revoked delegation: the pending challenge can no longer be confirmed by the Owner
    od.revoke_delegation(tmp_path, delegation_id=did2, reason="stop", dry_run=False, now=now)
    assert od.confirm_challenge(tmp_path, challenge_id=cid2, confirmer_role="owner", dry_run=False, now=now)["code"] == "CHALLENGE_INVALID"
