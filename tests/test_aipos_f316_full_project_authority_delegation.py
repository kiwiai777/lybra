"""AIPOS-F316 (Owner ruling 2026-12-18): Owner-grantable Tier3 op on delegations + --full-project-authority,
auto-discovery of connection.json under --home-root for `lybra owner confirm`, wider default challenge window.

All tests run exclusively inside pytest tmp_path (temporary home_root / governance_root / in-process fake gate).
Never touches real governance roots, real home roots, real gate sockets, or real credentials.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
# Fixed clock for the pure-API cases (both sides of those calls pass ``now=NOW`` explicitly).
# AIPOS-F329: challenges that the CLI later confirms must be issued on the REAL clock - the CLI
# confirm path reads the wall clock and the product TTL stays at 1h, so a fixed past ``now`` is a time bomb.
NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)


def _real_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# fixtures (same shape as test_aipos_f303_lybra_advisor_delegation.py)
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
    "scopes": ["owner_delegated"],
    "projects": ["alpha"],
    "token_ref": "svc-lybra-advisor",
    "expires_at": "2030-12-31T00:00:00Z",
    "fingerprint": "sha256:adv01",
}
DELEGATE = "lybra-advisor.alpha.testbox"
INTENT = "Owner approved alpha ops"
OWNER_TOKEN = "fake-owner-token"
ADVISOR_TOKEN = "fake-advisor-token"


class _FakeGateClient:
    """Stands in for confirm_client.GateClient: dispatches call_tool to the REAL gate handlers under a fixed capability.
    Records every (verb, args). Never opens a socket."""

    calls: list[tuple[str, dict[str, Any]]] = []
    cap: dict[str, Any] = dict(OWNER_CAP)

    def __init__(self, base_url: str, token: str, timeout: float = 30.0) -> None:
        self.base_url = base_url
        self.token = token

    def initialize(self) -> dict[str, Any]:
        return {}

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from tools.mcp_server import tools as gate

        _FakeGateClient.calls.append((name, dict(args)))
        with gate.request_capability_scope(dict(_FakeGateClient.cap)):
            return _parse_mcp_result(gate.TOOL_HANDLERS[name](args))


def _parse_mcp_result(res: dict[str, Any]) -> dict[str, Any]:
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    content = res.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text"):
        return json.loads(content[0]["text"])
    return res


def _write_conn(path: Path, rpc_url: str, tokens: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"config_version": 1, "mode": "service_v0", "mcp": {"rpc_url": rpc_url}, "tokens": tokens}), encoding="utf-8")
    path.chmod(0o600)


def _owner_entry() -> dict[str, Any]:
    return {"role": "owner", "token": OWNER_TOKEN, "agent_instance": "owner.alpha.testbox", "token_ref": "svc-owner",
            "fingerprint": "sha256:own01"}


def _advisor_entry() -> dict[str, Any]:
    return {"role": "lybra-advisor", "token": ADVISOR_TOKEN, "agent_instance": DELEGATE, "token_ref": "svc-lybra-advisor",
            "fingerprint": "sha256:adv01"}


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
        "repos": {"default": project, "items": {project: str(code_repo)}},
    }
    (gov / "project.json").write_text(json.dumps(project_json, indent=2), encoding="utf-8")
    # the project's own workspace connection file carries NO tokens (so auto-discovery never picks it up)
    (gov / ".lybra" / "connection.json").write_text(
        json.dumps({"config_version": 1, "workspace_root": str(gov), "mcp": {"rpc_url": "http://127.0.0.1:17118/mcp"}, "tokens": []}),
        encoding="utf-8",
    )
    return gov


def _init_governance_git(gov: Path) -> None:
    """tmp governance repo with a bare origin (so post-write landing N6 commit+push succeeds and rc is the clean 0)."""

    def _git(cwd: Path, *args_: str) -> None:
        subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@lybra.local", *args_], cwd=str(cwd), check=True,
                       capture_output=True, text=True, timeout=60)

    remote = gov.parent / "alpha-remote.git"
    remote.mkdir(parents=True, exist_ok=True)
    _git(remote, "init", "--bare", "-q", "-b", "main")
    _git(gov, "init", "-q", "-b", "main")
    _git(gov, "remote", "add", "origin", str(remote))
    _git(gov, "add", "-A")
    _git(gov, "commit", "-q", "-m", "fixture baseline")
    _git(gov, "push", "-q", "-u", "origin", "main")


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """tmp home root with project alpha + a station connection.json holding owner AND advisor tokens + fake gate client."""
    from tools.aipos_cli import confirm_client

    gov = _init_project_root(tmp_path, "alpha")
    _init_governance_git(gov)
    monkeypatch.setenv("LYBRA_HOME_ROOT", str(tmp_path))
    monkeypatch.setenv("LYBRA_WORKSPACE_ROOT", str(gov))
    monkeypatch.setenv("LYBRA_LANG", "en")
    conn = tmp_path / "station" / ".lybra" / "connection.json"
    _write_conn(conn, "http://127.0.0.1:1/mcp", [_owner_entry(), _advisor_entry()])
    monkeypatch.setattr(confirm_client, "GateClient", _FakeGateClient)
    _FakeGateClient.calls = []
    _FakeGateClient.cap = dict(OWNER_CAP)
    # cwd never has a connection.json (auto-discovery must not depend on the checkout)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return {"home": tmp_path, "gov": gov, "conn": conn, "monkeypatch": monkeypatch}


def _cli(argv: list[str]) -> tuple[int, str]:
    from tools.aipos_cli.aipos_cli import build_parser
    from tools.aipos_cli.owner_delegation import run_owner_delegation_cli

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = run_owner_delegation_cli(build_parser().parse_args(argv))
    return rc, buf.getvalue()


def _main_cli(argv: list[str]) -> tuple[int, str]:
    """full `lybra` entry in-process (for `project grant sign --confirm`)."""
    from tools.aipos_cli.aipos_cli import main

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = main(argv)
    return rc, buf.getvalue()


def _issue_via_cli(envd: dict[str, Any], extra: list[str], *, cap: dict[str, Any] = OWNER_CAP) -> tuple[int, dict[str, Any]]:
    _FakeGateClient.cap = dict(cap)
    rc, out = _cli([
        "owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "alpha", "--owner-intent-ref", INTENT,
        "--home-root", str(envd["home"]), "--confirm", "--json", "--lang", "en", "--connection-json", str(envd["conn"]), *extra,
    ])
    return rc, (json.loads(out) if out.strip().startswith("{") else {"raw": out})


def _grant_sign_argv(envd: dict[str, Any], did: str, *, zone: str = "production") -> list[str]:
    return [
        "project", "grant", "sign", "alpha", "--home-root", str(envd["home"]),
        "--grant-lane", "alpha", "--task-mode", "code", "--driver", "advisor.alpha.testbox", "--host", "testbox",
        "--launch-harness", "pi", "--open-zone", zone, "--confirm", "--token-role", "lybra-advisor",
        "--owner-intent-ref", INTENT, "--delegation-id", did, "--connection-json", str(envd["conn"]),
    ]


def _auth_records(envd: dict[str, Any]) -> list[dict[str, Any]]:
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    out = []
    for p in sorted((envd["gov"] / "5_tasks" / "records" / "authorizations").rglob("r*.md")):
        fm, _, _ = parse_markdown_frontmatter(p.read_text(encoding="utf-8"))
        out.append({"path": p, "fm": fm})
    return out


def _challenge_files(home: Path) -> list[str]:
    d = home / "_lybra" / "challenges"
    return sorted(p.name for p in d.glob("*.md")) if d.is_dir() else []


def _verbs() -> list[str]:
    return [name for name, _ in _FakeGateClient.calls]


# ===========================================================================
# (g) single-source declarations
# ===========================================================================

def test_g_schema_single_source_and_helpers() -> None:
    from tools.aipos_cli.owner_delegation import delegation_declaration, full_project_authority_ops, owner_grantable_tier3_ops

    od = delegation_declaration()
    ops = od["ops"]
    assert ops["owner_grantable_tier3"] == ["grant_open_forbidden_zone"]
    assert set(ops["owner_grantable_tier3"]) <= set(ops["tier3"])
    assert set(ops["owner_grantable_tier3"]).isdisjoint(ops["tier1_2"])
    # non-grantable Tier3 ops stay non-delegable
    assert {"delegation_expand", "owner_credential_rotate", "owner_credential_revoke", "safety_override"}.isdisjoint(ops["owner_grantable_tier3"])
    # 件③: default challenge window widened 900s -> 3600s
    assert od["challenge_ttl_seconds"] == 3600
    # 件①: one-step flag declaration
    fpa = od["full_project_authority"]
    assert fpa["cli_flag"] == "--full-project-authority" and fpa["mutually_exclusive_with"] == "--ops"
    assert fpa["ops_from"] == ["ops.tier1_2", "ops.owner_grantable_tier3"]
    assert fpa["single_implementation"].endswith("owner_delegation.full_project_authority_ops")
    # 返工 F-2: the same flag is declared on both issue and rebind (one implementation, no second op set)
    assert fpa["commands"] == ["lybra owner delegate issue", "lybra owner delegate rebind"]
    assert "--full-project-authority" in od["rebind"]["description"]
    # 返工 F-3: credential lookup order is declared single-source (workspace root first, then cwd, then --home-root discovery)
    assert "--workspace-root/.lybra/connection.json" in od["description"] or "<workspace_root>/.lybra/connection.json" in od["description"]
    for lang in ("zh", "en"):
        assert "--workspace-root" in od["texts"][lang]["gate_connection_missing"], lang
    assert owner_grantable_tier3_ops() == ["grant_open_forbidden_zone"]
    assert full_project_authority_ops() == ops["tier1_2"] + ["grant_open_forbidden_zone"]
    # new error code + texts, en zero CJK
    assert "DELEGATION_TIER3_OP_OWNER_ONLY" in od["error_codes"]
    for key in ("DELEGATION_TIER3_OP_OWNER_ONLY", "full_project_authority_conflict", "gate_connection_discovered",
                "gate_connection_ambiguous", "gate_connection_missing"):
        assert key in od["texts"]["zh"] and key in od["texts"]["en"], key
        assert not CJK_RE.search(od["texts"]["en"][key]), key


# ===========================================================================
# (a) 件① main acceptance: --full-project-authority → advisor opens production in ONE step, zero challenge
# ===========================================================================

def test_a_full_project_authority_one_step_open_production(env: dict[str, Any]) -> None:
    from tools.aipos_cli.owner_delegation import full_project_authority_ops

    # 1) Owner issues with the one-step flag through the gate pair (no --ops given)
    rc, rep = _issue_via_cli(env, ["--full-project-authority"])
    assert rc == 0, rep
    assert rep["ok"] and rep["via"] == "gate" and rep["result"]["wrote"]
    assert _verbs() == ["lybra_owner_delegation_issue_dry_run", "lybra_owner_delegation_issue_confirm"]
    rec = rep["result"]["record"]
    did = rec["delegation_id"]
    assert rec["allowed_ops"] == full_project_authority_ops() and "grant_open_forbidden_zone" in rec["allowed_ops"]
    assert rec["issued_by"] == "owner"  # gate-verified Owner credential issued it (advisor = delegate instance id)
    rev1 = env["home"] / "_lybra" / "delegations" / did / "r0001.md"
    assert rev1.is_file() and "grant_open_forbidden_zone" in rev1.read_text(encoding="utf-8")
    assert OWNER_TOKEN not in json.dumps(rep)

    # 2) Advisor: `project grant sign --open-zone production --confirm` via the real CLI → gate → single implementation
    _FakeGateClient.cap = dict(ADVISOR_CAP)
    _FakeGateClient.calls = []
    rc, out = _main_cli(_grant_sign_argv(env, did))
    assert rc == 0, out  # signed + N6 landing committed/pushed to the bare origin (orthogonal to this card, kept green on purpose)
    assert _verbs() == ["lybra_owner_decision_record_dry_run", "lybra_owner_decision_record_confirm"], _verbs()
    recs = _auth_records(env)
    assert len(recs) == 1, recs
    fm = recs[0]["fm"]
    assert fm["delegate_actor"] == DELEGATE and fm["owner_intent_ref"] == INTENT and fm["delegation_id"] == did
    assert "production" in json.dumps(fm.get("zones_open") or fm.get("project_authorization", {}).get("zones_open") or fm)
    assert "production" in recs[0]["path"].read_text(encoding="utf-8")
    # 件① core promise: NO Tier3 challenge was ever created / confirmed / consumed
    assert _challenge_files(env["home"]) == []
    assert not any("challenge" in v for v in _verbs())
    assert ADVISOR_TOKEN not in out and OWNER_TOKEN not in out

    # 2b) `project grant extend --open-zone production --confirm` rides the same grant (merged in; still zero challenge)
    _FakeGateClient.calls = []
    extend_argv = [a for a in _grant_sign_argv(env, did)]
    extend_argv[2] = "extend"
    rc, out = _main_cli(extend_argv)
    assert rc == 0, out
    recs = _auth_records(env)
    assert len(recs) == 2, [str(r["path"]) for r in recs]
    assert all(r["fm"]["delegate_actor"] == DELEGATE and r["fm"]["delegation_id"] == did for r in recs)
    assert _challenge_files(env["home"]) == [] and not any("challenge" in v for v in _verbs())

    # 3) The same delegation does NOT make Tier3 free for ops outside the grant: delegation_expand still needs a challenge
    from tools.mcp_server import tools as gate

    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        exp = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": DELEGATE, "projects": ["alpha", "beta"], "owner_intent_ref": INTENT, "delegation_id": did}
        ))
    assert not exp.get("ok") and exp.get("error_code") == "TIER3_CHALLENGE_REQUIRED", exp
    assert _challenge_files(env["home"]) == [f"{exp['challenge_id']}.md"]


def test_a2_explicit_ops_grant_and_zero_regression_without_it(env: dict[str, Any]) -> None:
    from tools.aipos_cli.owner_delegation import show_delegation
    from tools.mcp_server import tools as gate

    # a default delegation (no grant) keeps the Tier3 challenge (zero regression)
    rc, rep2 = _issue_via_cli(env, [])
    assert rc == 0, rep2
    did_plain = rep2["result"]["delegation_id"]
    assert "grant_open_forbidden_zone" not in show_delegation(env["home"], did_plain)["allowed_ops"]

    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        payload = _grant_payload(env, "grant-plain-1", ["production"])
        denied = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run({**payload, "delegation_id": did_plain}))
        assert not denied.get("ok") and denied.get("error_code") == "TIER3_CHALLENGE_REQUIRED", denied

    # (AIPOS-F330: issued after the plain-only case; with this one in force the plain one no longer mints a challenge)
    # explicit --ops grant (not the flag) is equivalent for the granted op only
    rc, rep = _issue_via_cli(env, ["--ops", "grant_sign", "--ops", "grant_open_forbidden_zone"])
    assert rc == 0, rep
    did_grant = rep["result"]["delegation_id"]
    assert rep["result"]["record"]["allowed_ops"] == ["grant_sign", "grant_open_forbidden_zone"]

    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        allowed = _parse_mcp_result(gate.lybra_owner_decision_record_dry_run({**payload, "decision_id": "grant-grant-1", "delegation_id": did_grant}))
        assert allowed.get("ok") and allowed.get("dry_run_token"), allowed
    assert _challenge_files(env["home"]) == [f"{denied['challenge_id']}.md"]


def _grant_payload(envd: dict[str, Any], decision_id: str, zones: list[str]) -> dict[str, Any]:
    from tools.aipos_cli import autonomy_policy as ap

    block = ap.authorization_block(
        envd["gov"], action="grant", lanes=[{"repo": "alpha", "task_modes": ["code"], "drivers": ["advisor.alpha.testbox"]}],
        hosts=["testbox"], launch_harnesses=["pi"], zones_open=zones, quota_mode=ap.QUOTA_MODE_OBSERVE,
    )
    return {"decision_id": decision_id, "workspace_root": str(envd["gov"]), "owner_intent_ref": INTENT, "project_authorization": block}


# ===========================================================================
# (b) an advisor can never grant itself the Tier3 op; unknown ops still refused
# ===========================================================================

def test_b_advisor_cannot_self_grant_tier3_op(env: dict[str, Any]) -> None:
    from tools.aipos_cli import owner_delegation as od
    from tools.mcp_server import tools as gate

    did = od.issue_delegation(env["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT,
                              issuer_role="owner", dry_run=False, now=NOW)["delegation_id"]
    snapshot = sorted(str(p) for p in (env["home"] / "_lybra").rglob("*.md"))

    # library level: advisor expansion carrying the Tier3 op = refused before any challenge is minted
    res = od.issue_delegation(
        env["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT, issuer_role="lybra-advisor",
        issuer_instance=DELEGATE, delegation_id=did, allowed_ops=["grant_sign", "grant_open_forbidden_zone"],
        dry_run=False, create_challenge_on_tier3=True, now=NOW,
    )
    assert not res["ok"] and res["code"] == "DELEGATION_TIER3_OP_OWNER_ONLY" and not res.get("challenge_id"), res
    assert CJK_RE.search(res["message"])  # default zh text
    # gate level (credential-verified): same refusal, zero writes, no challenge verb
    _FakeGateClient.cap = dict(ADVISOR_CAP)
    _FakeGateClient.calls = []
    rc, out = _cli([
        "owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "alpha", "--owner-intent-ref", INTENT,
        "--delegation-id", did, "--ops", "grant_sign", "--ops", "grant_open_forbidden_zone",
        "--home-root", str(env["home"]), "--confirm", "--json", "--lang", "en", "--token-role", "lybra-advisor",
        "--connection-json", str(env["conn"]),
    ])
    assert rc == 3 and json.loads(out)["error_code"] == "DELEGATION_TIER3_OP_OWNER_ONLY", out
    assert not CJK_RE.search(out)
    assert _verbs() == ["lybra_owner_delegation_issue_dry_run"]
    with gate.request_capability_scope(dict(ADVISOR_CAP)):
        denied = _parse_mcp_result(gate.lybra_owner_delegation_issue_dry_run(
            {"delegate_instance": DELEGATE, "projects": ["alpha"], "owner_intent_ref": INTENT, "delegation_id": did,
             "allowed_ops": ["grant_open_forbidden_zone"]}
        ))
        assert not denied.get("ok") and denied.get("error_code") == "DELEGATION_TIER3_OP_OWNER_ONLY"
    assert sorted(str(p) for p in (env["home"] / "_lybra").rglob("*.md")) == snapshot
    assert _challenge_files(env["home"]) == []
    assert sorted(p.name for p in (env["home"] / "_lybra" / "delegations" / did).glob("r*.md")) == ["r0001.md"]

    # other Tier3 ops remain non-grantable even for the Owner; unknown ops still DELEGATION_OP_NOT_ALLOWED
    for bad in ("safety_override", "delegation_expand", "owner_credential_rotate", "not_an_op"):
        r = od.issue_delegation(env["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT,
                                issuer_role="owner", allowed_ops=["grant_sign", bad], dry_run=True, now=NOW)
        assert not r["ok"] and r["code"] == "DELEGATION_OP_NOT_ALLOWED", (bad, r)
    # advisor still cannot add the op even with a (forged) challenge_id in hand
    forged = od.issue_delegation(
        env["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT, issuer_role="lybra-advisor",
        issuer_instance=DELEGATE, delegation_id=did, allowed_ops=["grant_open_forbidden_zone"], challenge_id="chal_forged",
        dry_run=False, now=NOW,
    )
    assert forged["code"] == "DELEGATION_TIER3_OP_OWNER_ONLY"


# ===========================================================================
# (c) --full-project-authority × --ops = usage error (exit 2), gate untouched
# ===========================================================================

def test_c_flag_and_ops_are_mutually_exclusive(env: dict[str, Any]) -> None:
    rc, out = _cli([
        "owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "alpha", "--owner-intent-ref", INTENT,
        "--home-root", str(env["home"]), "--full-project-authority", "--ops", "grant_sign", "--confirm", "--json", "--lang", "en",
        "--connection-json", str(env["conn"]),
    ])
    assert rc == 2 and json.loads(out)["code"] == "USAGE" and "--ops" in out, out
    assert not CJK_RE.search(out)
    assert _FakeGateClient.calls == []
    assert not (env["home"] / "_lybra").exists()
    # local preview with the flag lists the full op set (zero writes) and the parser exposes the flag
    from tools.aipos_cli.aipos_cli import build_parser

    ns = build_parser().parse_args(["owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "*", "--owner-intent-ref", INTENT,
                                    "--home-root", str(env["home"]), "--full-project-authority"])
    assert ns.full_project_authority is True and ns.projects == ["*"]
    rc, out = _cli([
        "owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "*", "--owner-intent-ref", INTENT,
        "--home-root", str(env["home"]), "--full-project-authority", "--json", "--lang", "en",
    ])
    assert rc == 0 and "grant_open_forbidden_zone" in json.loads(out)["message"], out
    assert not (env["home"] / "_lybra").exists() and _FakeGateClient.calls == []


# ===========================================================================
# (d) 件③: challenge window = 3600s (record + library + schema agree)
# ===========================================================================

def test_d_challenge_ttl_is_one_hour(env: dict[str, Any]) -> None:
    from tools.aipos_cli import owner_delegation as od

    did = od.issue_delegation(env["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT,
                              issuer_role="owner", dry_run=False, now=NOW)["delegation_id"]
    req = od.issue_delegation(env["home"], delegate_instance=DELEGATE, projects=["alpha", "beta"], owner_intent_ref=INTENT,
                              issuer_role="lybra-advisor", issuer_instance=DELEGATE, delegation_id=did, dry_run=False, now=NOW)
    assert req["code"] == "TIER3_CHALLENGE_REQUIRED"
    rec = next(c for c in od.list_challenges(env["home"]) if c["challenge_id"] == req["challenge_id"])
    created = datetime.fromisoformat(rec["created_at"].replace("Z", "+00:00"))
    expires = datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00"))
    assert expires - created == timedelta(seconds=3600)
    assert od.delegation_declaration()["challenge_ttl_seconds"] == 3600
    # explicit ttl_seconds still wins (unchanged behaviour)
    custom = od.create_challenge(env["home"], delegate_actor=DELEGATE, op="grant_open_forbidden_zone", project="alpha",
                                 params={"x": 1}, delegation_id=did, base_revision=1, ttl_seconds=120, now=NOW)
    c2 = next(c for c in od.list_challenges(env["home"]) if c["challenge_id"] == custom["challenge_id"])
    assert datetime.fromisoformat(c2["expires_at"].replace("Z", "+00:00")) - NOW == timedelta(seconds=120)


# ===========================================================================
# (e) 件②: `owner confirm --confirm` auto-discovers the station connection.json under --home-root
# ===========================================================================

def _pending_challenge(envd: dict[str, Any]) -> str:
    from tools.aipos_cli import owner_delegation as od

    issued_at = _real_now()  # AIPOS-F329: same clock as the CLI confirm path (TTL unchanged)
    did = od.issue_delegation(envd["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT,
                              issuer_role="owner", dry_run=False, now=issued_at)["delegation_id"]
    req = od.issue_delegation(envd["home"], delegate_instance=DELEGATE, projects=["alpha", "beta"], owner_intent_ref=INTENT,
                              issuer_role="lybra-advisor", issuer_instance=DELEGATE, delegation_id=did, dry_run=False, now=issued_at)
    assert req["code"] == "TIER3_CHALLENGE_REQUIRED"
    return req["challenge_id"]


def test_e_owner_confirm_auto_discovers_connection_json(env: dict[str, Any]) -> None:
    cid = _pending_challenge(env)
    # 1) no --connection-json, cwd has no file: the station file under --home-root is discovered and used (never early)
    rc, out = _cli(["owner", "confirm", cid, "--home-root", str(env["home"]), "--confirm", "--json", "--lang", "en"])
    assert rc == 0, out
    rep = json.loads(out)
    assert rep["ok"] and rep["result"]["challenge"]["status"] == "confirmed"
    assert rep["connection_json"] == str(env["conn"]) and rep["connection_discovered"] and str(env["conn"]) in rep["connection_discovered"]
    assert _verbs() == ["lybra_owner_challenge_confirm_dry_run", "lybra_owner_challenge_confirm_confirm"]
    assert OWNER_TOKEN not in out and not CJK_RE.search(out)

    # 2) ambiguity: a second station file with a DIFFERENT gate address = refuse before touching the gate, paths only
    conn_b = env["home"] / "station-b" / ".lybra" / "connection.json"
    _write_conn(conn_b, "http://127.0.0.1:2/mcp", [_owner_entry()])
    cid2 = _pending_challenge(env)
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "confirm", cid2, "--home-root", str(env["home"]), "--confirm", "--json", "--lang", "en"])
    assert rc == 3, out
    rep2 = json.loads(out)
    assert rep2["early"] and not rep2["gate_url"] and str(env["conn"]) in rep2["error"] and str(conn_b) in rep2["error"]
    assert OWNER_TOKEN not in out and not CJK_RE.search(out)
    assert _FakeGateClient.calls == []
    # same gate address in both stations = not ambiguous (first by path order wins)
    _write_conn(conn_b, "http://127.0.0.1:1/mcp", [_owner_entry()])
    rc, out = _cli(["owner", "confirm", cid2, "--home-root", str(env["home"]), "--confirm", "--json", "--lang", "en"])
    assert rc == 0, out
    assert json.loads(out)["connection_json"] == str(env["conn"])  # station < station-b

    # 3) explicit --connection-json wins over discovery; cwd file wins over discovery too
    cid3 = _pending_challenge(env)
    rc, out = _cli(["owner", "confirm", cid3, "--home-root", str(env["home"]), "--confirm", "--json", "--lang", "en",
                    "--connection-json", str(conn_b)])
    assert rc == 0 and json.loads(out)["connection_json"] == str(conn_b) and json.loads(out)["connection_discovered"] is None

    # 4) nothing viable under the home root = the existing gate_connection_missing refusal (zero regression), hint lists the search
    empty = env["home"] / "empty-home"
    (empty / "station" / ".lybra").mkdir(parents=True)
    (empty / "station" / ".lybra" / "connection.json").write_text(json.dumps({"mcp": {"rpc_url": "http://127.0.0.1:1/mcp"}, "tokens": []}), encoding="utf-8")
    env["monkeypatch"].chdir(empty)
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "confirm", cid3, "--home-root", str(empty), "--confirm", "--json", "--lang", "en"])
    assert rc == 3 and json.loads(out)["early"] and "--home-root" in json.loads(out)["error"], out
    assert _FakeGateClient.calls == []

    # 5) `delegate issue --confirm` uses the same discovery (one entry point)
    conn_b.unlink()
    env["monkeypatch"].chdir(env["home"] / "elsewhere")
    rc, out = _cli(["owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "alpha", "--owner-intent-ref", INTENT,
                    "--home-root", str(env["home"]), "--confirm", "--json", "--lang", "en"])
    assert rc == 0 and json.loads(out)["connection_json"] == str(env["conn"]), out


# ===========================================================================
# (f) the grant is still a delegation: revocation / expiry / project scope keep failing closed
# ===========================================================================

def test_f_grant_respects_revocation_expiry_and_project_scope(env: dict[str, Any]) -> None:
    from tools.aipos_cli import owner_delegation as od

    did = od.issue_delegation(env["home"], delegate_instance=DELEGATE, projects=["alpha"], owner_intent_ref=INTENT,
                              issuer_role="owner", allowed_ops=od.full_project_authority_ops(), dry_run=False, now=NOW,
                              expires_at=(NOW + timedelta(days=30)).isoformat())["delegation_id"]
    chk = od.check_delegated_op(env["home"], DELEGATE, "alpha", "grant_open_forbidden_zone", {"project_authorization": {"zones_open": ["production"]}},
                                owner_intent_ref=INTENT, delegation_id=did, now=NOW)
    assert chk["ok"] and chk["allowed"] and chk["tier"] == "delegated_tier3" and not chk.get("challenge_id")
    assert chk["trace"] == {"delegate_actor": DELEGATE, "owner_intent_ref": INTENT, "delegation_id": did}
    # project not covered / no intent ref / wrong delegate = unchanged refusals
    assert od.check_delegated_op(env["home"], DELEGATE, "beta", "grant_open_forbidden_zone", {}, owner_intent_ref=INTENT, delegation_id=did, now=NOW)["code"] == "DELEGATION_PROJECT_NOT_COVERED"
    assert od.check_delegated_op(env["home"], DELEGATE, "alpha", "grant_open_forbidden_zone", {}, owner_intent_ref="", delegation_id=did, now=NOW)["code"] == "OWNER_INTENT_REF_REQUIRED"
    assert od.check_delegated_op(env["home"], "lybra-advisor.alpha.otherbox", "alpha", "grant_open_forbidden_zone", {}, owner_intent_ref=INTENT, delegation_id=did, now=NOW)["code"] == "DELEGATION_NOT_FOUND"
    # a Tier3 op outside the grant still demands the challenge
    assert od.check_delegated_op(env["home"], DELEGATE, "alpha", "safety_override", {}, owner_intent_ref=INTENT, delegation_id=did,
                                 now=NOW, create_challenge_on_tier3=False)["code"] == "TIER3_CHALLENGE_REQUIRED"
    # expiry
    later = NOW + timedelta(days=400)
    assert od.check_delegated_op(env["home"], DELEGATE, "alpha", "grant_open_forbidden_zone", {}, owner_intent_ref=INTENT, delegation_id=did, now=later)["code"] == "DELEGATION_EXPIRED"
    # revocation (offline, immediate) kills the grant
    assert od.revoke_delegation(env["home"], delegation_id=did, reason="Owner pulled the grant", dry_run=False, now=NOW)["ok"]
    denied = od.check_delegated_op(env["home"], DELEGATE, "alpha", "grant_open_forbidden_zone", {}, owner_intent_ref=INTENT, delegation_id=did, now=NOW)
    assert denied["code"] == "DELEGATION_REVOKED"


# ===========================================================================
# (h) regression guards: subprocess CLI parse + default delegation unchanged
# ===========================================================================

def test_h_cli_parses_flag_and_default_issue_unchanged(tmp_path: Path) -> None:
    r = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli", "owner", "delegate", "issue", "--help"],
        cwd=str(REPO_ROOT), env={**dict(__import__("os").environ), "PYTHONPATH": str(REPO_ROOT)}, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0 and "--full-project-authority" in r.stdout
    r2 = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli", "owner", "confirm", "--help"],
        cwd=str(REPO_ROOT), env={**dict(__import__("os").environ), "PYTHONPATH": str(REPO_ROOT)}, capture_output=True, text=True, timeout=60,
    )
    assert r2.returncode == 0 and "--home-root" in r2.stdout and "--workspace-root" in r2.stdout
    # 返工 F-2: rebind exposes the flag and its --ops help names the Owner-grantable Tier3 op
    r3 = subprocess.run(
        [sys.executable, "-m", "tools.aipos_cli", "owner", "delegate", "rebind", "--help"],
        cwd=str(REPO_ROOT), env={**dict(__import__("os").environ), "PYTHONPATH": str(REPO_ROOT)}, capture_output=True, text=True, timeout=60,
    )
    assert r3.returncode == 0 and "--full-project-authority" in r3.stdout, r3.stderr
    assert "--ops" in r3.stdout and "grant_open_forbidden_zone" in r3.stdout and "Owner-only" in r3.stdout


# ===========================================================================
# (i) 返工 F-2: `owner delegate rebind --full-project-authority` = the rebound delegation carries the full op set
# ===========================================================================

NEW_DELEGATE = "lybra-advisor.alpha.otherbox"
NEW_CAP = {**ADVISOR_CAP, "agent_instance": NEW_DELEGATE}


def _lybra_snapshot(home: Path) -> list[str]:
    d = home / "_lybra"
    return sorted(f"{p.relative_to(home)}:{p.read_text(encoding='utf-8')}" for p in d.rglob("*.md")) if d.is_dir() else []


def _rebind_argv(envd: dict[str, Any], old: str, *extra: str) -> list[str]:
    return [
        "owner", "delegate", "rebind", "--from-delegation", old, "--to-instance", NEW_DELEGATE, "--owner-intent-ref", INTENT,
        "--home-root", str(envd["home"]), "--json", "--lang", "en", "--connection-json", str(envd["conn"]), *extra,
    ]


def test_i_rebind_accepts_full_project_authority(env: dict[str, Any]) -> None:
    from tools.aipos_cli.aipos_cli import build_parser
    from tools.aipos_cli import owner_delegation as od
    from tools.aipos_cli.owner_delegation import full_project_authority_ops

    # 0) parser: flag on rebind, default off (inherit)
    ns = build_parser().parse_args(["owner", "delegate", "rebind", "--from-delegation", "d", "--to-instance", NEW_DELEGATE,
                                    "--owner-intent-ref", INTENT, "--full-project-authority"])
    assert ns.full_project_authority is True and ns.ops is None
    ns0 = build_parser().parse_args(["owner", "delegate", "rebind", "--from-delegation", "d", "--to-instance", NEW_DELEGATE,
                                     "--owner-intent-ref", INTENT])
    assert ns0.full_project_authority is False

    # 1) Owner issues a plain Tier1/2 delegation through the gate pair
    rc, rep = _issue_via_cli(env, ["--ops", "project_advance"])
    assert rc == 0, rep
    old = rep["result"]["delegation_id"]
    assert rep["result"]["record"]["allowed_ops"] == ["project_advance"]
    snap = _lybra_snapshot(env["home"])

    # 2) zero regression: rebind WITHOUT the flag inherits the old ops (local preview, zero writes)
    _FakeGateClient.calls = []
    rc, out = _cli(_rebind_argv(env, old))
    assert rc == 0 and json.loads(out)["preview"]["allowed_ops"] == ["project_advance"], out
    # 2b) with the flag: preview lists the full op set (one implementation), still zero writes, gate untouched
    rc, out = _cli(_rebind_argv(env, old, "--full-project-authority"))
    assert rc == 0, out
    prev = json.loads(out)["preview"]
    assert prev["allowed_ops"] == full_project_authority_ops() and "grant_open_forbidden_zone" in prev["allowed_ops"]
    assert prev["rebound_from"] == old and prev["delegate_instance"] == NEW_DELEGATE
    assert _lybra_snapshot(env["home"]) == snap and _FakeGateClient.calls == [] and not CJK_RE.search(out)

    # 3) --ops × --full-project-authority on rebind = usage error (exit 2), gate untouched, zero writes
    rc, out = _cli(_rebind_argv(env, old, "--ops", "project_advance", "--full-project-authority", "--confirm"))
    assert rc == 2 and json.loads(out)["code"] == "USAGE" and "--ops" in out, out
    assert _FakeGateClient.calls == [] and _lybra_snapshot(env["home"]) == snap and not CJK_RE.search(out)

    # 4) advisor credential: refused gate-side (REBIND_REQUIRES_OWNER), only the dry-run verb reached, zero writes
    _FakeGateClient.cap = dict(ADVISOR_CAP)
    _FakeGateClient.calls = []
    rc, out = _cli(_rebind_argv(env, old, "--full-project-authority", "--confirm"))
    assert rc == 3 and json.loads(out)["error_code"] == "REBIND_REQUIRES_OWNER", out
    assert _verbs() == ["lybra_owner_delegation_rebind_dry_run"] and _lybra_snapshot(env["home"]) == snap

    # 5) Owner --confirm: two hops; the NEW delegation carries the full op set, rebound_from set, old revoked
    _FakeGateClient.cap = dict(OWNER_CAP)
    _FakeGateClient.calls = []
    rc, out = _cli(_rebind_argv(env, old, "--full-project-authority", "--confirm"))
    assert rc == 0, out
    rep = json.loads(out)
    assert rep["ok"] and rep["via"] == "gate" and rep["credential_role"] == "owner"
    assert _verbs() == ["lybra_owner_delegation_rebind_dry_run", "lybra_owner_delegation_rebind_confirm"], _verbs()
    new_id = rep["result"]["delegation_id"]
    assert new_id != old and rep["result"]["from_delegation"] == old and rep["result"]["old_revoked"] is True
    rec = od.show_delegation(env["home"], new_id)
    assert rec["delegate_instance"] == NEW_DELEGATE and rec["rebound_from"] == old
    assert rec["allowed_ops"] == full_project_authority_ops()
    assert od.show_delegation(env["home"], old)["status"] == "revoked"
    assert OWNER_TOKEN not in out and not CJK_RE.search(out)

    # 6) the NEW delegate opens production in ONE step under the rebound delegation: zero challenge, tier = delegated_tier3
    _FakeGateClient.cap = dict(NEW_CAP)
    _FakeGateClient.calls = []
    rc, out = _main_cli(_grant_sign_argv(env, new_id))
    assert rc == 0, out
    assert _verbs() == ["lybra_owner_decision_record_dry_run", "lybra_owner_decision_record_confirm"], _verbs()
    recs = _auth_records(env)
    assert len(recs) == 1 and recs[0]["fm"]["delegate_actor"] == NEW_DELEGATE and recs[0]["fm"]["delegation_id"] == new_id
    assert "production" in recs[0]["path"].read_text(encoding="utf-8")
    assert _challenge_files(env["home"]) == [] and not any("challenge" in v for v in _verbs())
    assert OWNER_TOKEN not in out and ADVISOR_TOKEN not in out

    # 7) --ops on rebind may name the Owner-grantable Tier3 op explicitly (same gate-side Owner check as the flag)
    rc, rep = _issue_via_cli(env, ["--ops", "project_advance"])
    old2 = rep["result"]["delegation_id"]
    _FakeGateClient.cap = dict(NEW_CAP)
    _FakeGateClient.calls = []
    rc, out = _cli(_rebind_argv(env, old2, "--ops", "grant_open_forbidden_zone", "--confirm"))
    assert rc == 3 and json.loads(out)["error_code"] == "REBIND_REQUIRES_OWNER", out
    assert _verbs() == ["lybra_owner_delegation_rebind_dry_run"]
    _FakeGateClient.cap = dict(OWNER_CAP)
    _FakeGateClient.calls = []
    rc, out = _cli(_rebind_argv(env, old2, "--ops", "grant_open_forbidden_zone", "--confirm"))
    assert rc == 0 and json.loads(out)["result"]["old_revoked"] is True, out
    assert od.show_delegation(env["home"], json.loads(out)["result"]["delegation_id"])["allowed_ops"] == ["grant_open_forbidden_zone"]


# ===========================================================================
# (j) 返工 F-3: --workspace-root makes <workspace_root>/.lybra/connection.json the first candidate (before cwd, before discovery)
# ===========================================================================

def test_j_workspace_root_connection_priority(env: dict[str, Any]) -> None:
    home = env["home"]
    confirm_verbs = ["lybra_owner_challenge_confirm_dry_run", "lybra_owner_challenge_confirm_confirm"]
    # a second station under the home root pointing at a DIFFERENT gate → home-root discovery alone is ambiguous
    conn_b = home / "station-b" / ".lybra" / "connection.json"
    _write_conn(conn_b, "http://127.0.0.1:2/mcp", [_owner_entry()])
    # workspace-root candidate
    ws = home / "ws-root"
    ws_conn = ws / ".lybra" / "connection.json"
    _write_conn(ws_conn, "http://127.0.0.1:1/mcp", [_owner_entry()])

    # 1) --workspace-root given → its file wins over cwd AND over the (ambiguous) home-root discovery; no discovery note
    cid = _pending_challenge(env)
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "confirm", cid, "--workspace-root", str(ws), "--home-root", str(home), "--confirm", "--json", "--lang", "en"])
    assert rc == 0, out
    rep = json.loads(out)
    assert rep["connection_json"] == str(ws_conn) and rep["connection_discovered"] is None and rep["ok"]
    assert _verbs() == confirm_verbs and OWNER_TOKEN not in out and not CJK_RE.search(out)

    # 2) the workspace file also wins over a cwd file (cwd = station-b → gate 2)
    env["monkeypatch"].chdir(home / "station-b")
    cid = _pending_challenge(env)
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "confirm", cid, "--workspace-root", str(ws), "--confirm", "--json", "--lang", "en"])
    assert rc == 0 and json.loads(out)["connection_json"] == str(ws_conn) and _verbs() == confirm_verbs, out

    # 3) explicit --connection-json still beats the workspace file
    cid = _pending_challenge(env)
    rc, out = _cli(["owner", "confirm", cid, "--workspace-root", str(ws), "--connection-json", str(conn_b), "--confirm", "--json", "--lang", "en"])
    assert rc == 0 and json.loads(out)["connection_json"] == str(conn_b), out

    # 4) --workspace-root without a file there = falls through the existing chain: cwd (none) → --home-root discovery (viable again: same gate)
    _write_conn(conn_b, "http://127.0.0.1:1/mcp", [_owner_entry()])
    env["monkeypatch"].chdir(home / "elsewhere")
    cid = _pending_challenge(env)
    rc, out = _cli(["owner", "confirm", cid, "--workspace-root", str(home / "no-such-ws"), "--home-root", str(home), "--confirm", "--json", "--lang", "en"])
    rep = json.loads(out)
    assert rc == 0 and rep["connection_json"] == str(env["conn"]) and rep["connection_discovered"], out

    # 5) fail-closed: a workspace file that exists but lacks the owner role = gate_credential_unreadable (no fall-through), gate untouched
    ws2 = home / "ws-advisor-only"
    ws2_conn = ws2 / ".lybra" / "connection.json"
    _write_conn(ws2_conn, "http://127.0.0.1:1/mcp", [_advisor_entry()])
    cid = _pending_challenge(env)
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "confirm", cid, "--workspace-root", str(ws2), "--home-root", str(home), "--confirm", "--json", "--lang", "en"])
    rep = json.loads(out)
    assert rc == 3 and rep["early"] and str(ws2_conn) in rep["error"] and "owner" in rep["error"], out
    assert _FakeGateClient.calls == [] and ADVISOR_TOKEN not in out and not CJK_RE.search(out)

    # 6) nothing viable anywhere = the existing gate_connection_missing refusal, hint now names --workspace-root too
    empty = home / "empty-home"
    (empty / "elsewhere").mkdir(parents=True)
    env["monkeypatch"].chdir(empty / "elsewhere")
    cid = _pending_challenge(env)
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "confirm", cid, "--workspace-root", str(empty / "no-ws"), "--home-root", str(empty), "--confirm", "--json", "--lang", "en"])
    rep = json.loads(out)
    assert rc == 3 and rep["early"] and "--workspace-root" in rep["error"] and "--home-root" in rep["error"], out
    assert _FakeGateClient.calls == [] and not CJK_RE.search(out)

    # 7) `delegate issue --confirm` shares the same entry point / order; `rebind --confirm` too (flag attached by attach_workspace_root_flags)
    env["monkeypatch"].chdir(home / "elsewhere")
    _FakeGateClient.calls = []
    rc, out = _cli(["owner", "delegate", "issue", "--delegate", DELEGATE, "--projects", "alpha", "--owner-intent-ref", INTENT,
                    "--workspace-root", str(ws), "--home-root", str(home), "--confirm", "--json", "--lang", "en"])
    assert rc == 0 and json.loads(out)["connection_json"] == str(ws_conn), out
    did = json.loads(out)["result"]["delegation_id"]
    rc, out = _cli(["owner", "delegate", "rebind", "--from-delegation", did, "--to-instance", NEW_DELEGATE, "--owner-intent-ref", INTENT,
                    "--workspace-root", str(ws), "--home-root", str(home), "--confirm", "--json", "--lang", "en"])
    assert rc == 0 and json.loads(out)["connection_json"] == str(ws_conn), out
