"""AIPOS-F302 (P2-4, P0-A): Risk-tiered audit (L1_LOW/L2_STANDARD/L3_HIGH) & defect triage tests.

All tests run exclusively inside pytest `tmp_path` temporary governance roots and never touch
real project governance roots or real credentials.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest

from tools.aipos_cli.aipos_cli import main as cli_main
from tools.aipos_cli.audit_derivation import build_forensic_anchor_section
from tools.aipos_cli.draft_validator import validate_draft_metadata
from tools.aipos_cli.risk_tier import (
    RiskTierError,
    classify_task_risk,
    form_correction_dispositions,
    render_risk_tier_anchor_line,
    risk_tier_declaration,
    risk_tier_order,
    risk_tier_ranks,
    triage_defect,
)
from tools.schema_loader import code_repo_schema_root, load_schema

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def _make_temp_gov_root(tmp_path: Path) -> Path:
    gov = tmp_path / "gov"
    for state in ("pending", "claimed", "blocked", "completed"):
        (gov / "5_tasks" / "queue" / state).mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "drafts").mkdir(parents=True, exist_ok=True)
    (gov / "5_tasks" / "records").mkdir(parents=True, exist_ok=True)
    (gov / "project.json").write_text(
        json.dumps(
            {
                "project": "demo-f302",
                "paths": {
                    "queue_root": "5_tasks/queue",
                    "records_root": "5_tasks/records",
                    "return_root": "task_cards",
                    "verdict_root": "task_cards",
                },
                "code_repo": str(tmp_path / "code"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return gov


def _write_card(gov: Path, state: str, task_id: str, fm_lines: list[str], body: str = "# Card\n") -> Path:
    path = gov / "5_tasks" / "queue" / state / f"{task_id.lower()}.md"
    content = "---\n" + "\n".join(fm_lines) + "\n---\n" + body
    path.write_text(content, encoding="utf-8")
    return path


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = cli_main(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _base_draft_metadata(**overrides: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "task_id": "DEMO-100",
        "title": "Demo task",
        "project": "demo-f302",
        "assigned_to": "exec.demo",
        "agent_instance": "exec.demo",
        "context_bundle": "exec.demo",
        "task_mode": "docs",
        "task_class": "simple",
        "priority": "normal",
        "status": "pending",
        "created_by": "advisor.demo",
        "needs_owner": False,
        "output_target": "docs/readme.md",
        "artifact_policy": "formal_write",
    }
    meta.update(overrides)
    return meta


def test_schema_single_source_declarations_and_zero_cjk_in_en() -> None:
    root = code_repo_schema_root()
    enums = load_schema("enums", root)["enums"]
    assert "audit_risk_tier" in enums
    assert "form_correction_disposition" in enums
    assert risk_tier_order() == ("L1_LOW", "L2_STANDARD", "L3_HIGH")
    assert risk_tier_ranks() == {"L1_LOW": 1, "L2_STANDARD": 2, "L3_HIGH": 3}
    assert form_correction_dispositions() == ("non_blocking_parallel", "blocking_substantive")

    card_fields = load_schema("card", root)["fields"]
    assert "risk_tier" in card_fields
    assert card_fields["risk_tier"]["$enum"] == "audit_risk_tier"
    assert card_fields["risk_tier"]["required"] is False

    verbs_doc = load_schema("verbs", root)
    gov_cmds = verbs_doc["governance_root_resolution"]["commands"]
    assert "audit classify" in gov_cmds
    assert "audit triage-defect" in gov_cmds

    decl = risk_tier_declaration()
    assert decl["single_implementation"] == "tools/aipos_cli/risk_tier"
    for code in ("RISK_TIER_INVALID", "RISK_TIER_DOWNGRADE_FORBIDDEN", "TASK_NOT_FOUND"):
        assert code in decl["error_codes"]

    en_texts = decl["texts"]["en"]
    for key, val in en_texts.items():
        assert not _CJK_RE.search(str(val)), f"CJK found in verbs.lybra_risk_tier.texts.en.{key}: {val!r}"

    triage = decl["defect_triage"]
    for group in ("non_blocking_parallel", "blocking_substantive"):
        for code, entry in triage[group].items():
            assert not _CJK_RE.search(str(entry.get("description_en", ""))), (
                f"CJK found in defect_triage.{group}.{code}.description_en"
            )


def test_classify_l1_l2_l3_deterministic(tmp_path: Path) -> None:
    gov = _make_temp_gov_root(tmp_path)

    # L1_LOW: docs/governance low-risk card without independent audit or high-risk paths
    l1_card = _base_draft_metadata(task_id="DEMO-L1", task_mode="docs", task_class="simple")
    r1 = classify_task_risk(gov, l1_card)
    assert r1["floor_tier"] == "L1_LOW"
    assert r1["declared_tier"] is None
    assert r1["effective_tier"] == "L1_LOW"
    assert r1["independent_audit_required"] is False
    assert r1["incremental_evidence_reuse"] is False
    assert r1["full_audit_required"] is False

    # L2_STANDARD: standard code card without high-risk paths
    l2_card = _base_draft_metadata(
        task_id="DEMO-L2",
        task_mode="code",
        task_class="standard",
        lane={"repo": "demo", "paths": ["tools/aipos_cli/helper.py", "tests/"]},
    )
    r2 = classify_task_risk(gov, l2_card)
    assert r2["floor_tier"] == "L2_STANDARD"
    assert r2["effective_tier"] == "L2_STANDARD"
    assert r2["independent_audit_required"] is True
    assert r2["incremental_evidence_reuse"] is True
    assert r2["full_audit_required"] is False

    # L3_HIGH triggers
    l3_cases = [
        _base_draft_metadata(task_id="DEMO-L3-PATH-SCHEMA", task_mode="code", lane={"paths": ["schema/"]}),
        _base_draft_metadata(task_id="DEMO-L3-PATH-AUTH", task_mode="code", lane={"paths": ["tools/auth_guard.py"]}),
        _base_draft_metadata(task_id="DEMO-L3-PATH-DEPLOY", task_mode="code", lane={"paths": ["tools/deploy_gate.py"]}),
        _base_draft_metadata(task_id="DEMO-L3-PATH-SEC", task_mode="code", lane={"paths": ["tools/security_check.py"]}),
        _base_draft_metadata(task_id="DEMO-L3-PATH-FORB", task_mode="code", lane={"paths": ["tools/forbidden_ops.py"]}),
        _base_draft_metadata(task_id="DEMO-L3-OV-STR", task_mode="docs", owner_verify="required"),
        _base_draft_metadata(task_id="DEMO-L3-OV-BOOL", task_mode="docs", owner_verify=True),
        _base_draft_metadata(task_id="DEMO-L3-NO", task_mode="docs", needs_owner=True),
        _base_draft_metadata(task_id="DEMO-L3-COMPLEX", task_mode="docs", task_class="complex"),
        _base_draft_metadata(task_id="DEMO-L3-CAP", task_mode="docs", requires_capabilities=["gui_session"]),
    ]
    for card in l3_cases:
        res = classify_task_risk(gov, card)
        assert res["floor_tier"] == "L3_HIGH", f"Expected L3_HIGH for {card['task_id']}, got {res}"
        assert res["effective_tier"] == "L3_HIGH"
        assert res["independent_audit_required"] is True
        assert res["incremental_evidence_reuse"] is False
        assert res["full_audit_required"] is True

    # changed_paths elevates an otherwise L2 card to L3_HIGH
    r_changed = classify_task_risk(gov, l2_card, changed_paths=["tools/aipos_cli/credential_guard.py"])
    assert r_changed["floor_tier"] == "L3_HIGH"
    assert r_changed["full_audit_required"] is True
    assert r_changed["incremental_evidence_reuse"] is False


def test_classify_upgrade_allowed_downgrade_and_invalid_forbidden(tmp_path: Path) -> None:
    gov = _make_temp_gov_root(tmp_path)

    # Legal upgrades on a docs card
    docs_up_l2 = _base_draft_metadata(task_id="DEMO-UP2", task_mode="docs", risk_tier="L2_STANDARD")
    r_up2 = classify_task_risk(gov, docs_up_l2)
    assert r_up2["floor_tier"] == "L1_LOW"
    assert r_up2["declared_tier"] == "L2_STANDARD"
    assert r_up2["effective_tier"] == "L2_STANDARD"
    assert r_up2["incremental_evidence_reuse"] is True
    assert any("upgraded_by_declaration" in item for item in r_up2["reasons"])

    docs_up_l3 = _base_draft_metadata(task_id="DEMO-UP3", task_mode="docs", risk_tier="L3_HIGH")
    r_up3 = classify_task_risk(gov, docs_up_l3)
    assert r_up3["floor_tier"] == "L1_LOW"
    assert r_up3["effective_tier"] == "L3_HIGH"
    assert r_up3["full_audit_required"] is True
    assert r_up3["incremental_evidence_reuse"] is False

    # Forbidden downgrades
    high_card_l1 = _base_draft_metadata(
        task_id="DEMO-DOWN1",
        task_mode="code",
        lane={"paths": ["schema/"]},
        risk_tier="L1_LOW",
    )
    with pytest.raises(RiskTierError) as exc_l1:
        classify_task_risk(gov, high_card_l1)
    assert exc_l1.value.code == "RISK_TIER_DOWNGRADE_FORBIDDEN"

    high_card_l2 = _base_draft_metadata(
        task_id="DEMO-DOWN2",
        task_mode="code",
        owner_verify="required",
        risk_tier="L2_STANDARD",
    )
    with pytest.raises(RiskTierError) as exc_l2:
        classify_task_risk(gov, high_card_l2)
    assert exc_l2.value.code == "RISK_TIER_DOWNGRADE_FORBIDDEN"

    std_card_l1 = _base_draft_metadata(task_id="DEMO-DOWN3", task_mode="code", task_class="standard", risk_tier="L1_LOW")
    with pytest.raises(RiskTierError) as exc_l3:
        classify_task_risk(gov, std_card_l1)
    assert exc_l3.value.code == "RISK_TIER_DOWNGRADE_FORBIDDEN"

    # Invalid tier value
    invalid_card = _base_draft_metadata(task_id="DEMO-INV", task_mode="docs", risk_tier="L9_UNKNOWN")
    with pytest.raises(RiskTierError) as exc_inv:
        classify_task_risk(gov, invalid_card)
    assert exc_inv.value.code == "RISK_TIER_INVALID"


def test_draft_validator_blocks_risk_tier_downgrade_and_invalid(tmp_path: Path) -> None:
    gov = _make_temp_gov_root(tmp_path)

    # Valid upgrade passes risk_tier validation
    ok_meta = _base_draft_metadata(task_id="DEMO-V1", task_mode="docs", risk_tier="L2_STANDARD")
    res_ok = validate_draft_metadata(gov, ok_meta)
    assert not any("RISK_TIER_" in reason for reason in res_ok["blocking_reasons"])

    # Downgrade blocked
    down_meta = _base_draft_metadata(
        task_id="DEMO-V2",
        task_mode="code",
        lane={"paths": ["schema/"]},
        risk_tier="L2_STANDARD",
    )
    res_down = validate_draft_metadata(gov, down_meta)
    assert any("RISK_TIER_DOWNGRADE_FORBIDDEN" in reason for reason in res_down["blocking_reasons"])

    # Invalid value blocked
    inv_meta = _base_draft_metadata(task_id="DEMO-V3", task_mode="docs", risk_tier="INVALID_TIER")
    res_inv = validate_draft_metadata(gov, inv_meta)
    assert any("RISK_TIER_INVALID" in reason for reason in res_inv["blocking_reasons"])


def test_audit_derivation_forensic_anchor_injects_risk_tier_guidance(tmp_path: Path) -> None:
    gov = _make_temp_gov_root(tmp_path)

    l2_meta = _base_draft_metadata(
        task_id="DEMO-ANC2",
        task_mode="code",
        task_class="standard",
        lane={"paths": ["tools/aipos_cli/risk_tier.py"]},
    )
    anchor_l2 = build_forensic_anchor_section("DEMO-ANC2", repo_root=gov, source_metadata=l2_meta)
    assert "effective_tier=L2_STANDARD" in anchor_l2
    assert "floor_tier=L2_STANDARD" in anchor_l2
    assert "lybra evidence query" in anchor_l2

    l3_meta = _base_draft_metadata(
        task_id="DEMO-ANC3",
        task_mode="code",
        task_class="standard",
        lane={"paths": ["schema/", "tools/"]},
    )
    anchor_l3 = build_forensic_anchor_section("DEMO-ANC3", repo_root=gov, source_metadata=l3_meta)
    assert "effective_tier=L3_HIGH" in anchor_l3
    assert "floor_tier=L3_HIGH" in anchor_l3
    assert "lybra evidence query" not in anchor_l3

    # English rendering of anchor line has zero CJK
    en_line = render_risk_tier_anchor_line(gov, l2_meta, lang="en")
    assert "effective_tier=L2_STANDARD" in en_line
    assert "lybra evidence query" in en_line
    assert not _CJK_RE.search(en_line)


def test_triage_defect_parallel_substantive_and_unknown_fail_closed() -> None:
    # Non-blocking parallel formal defects
    for code in ("MISSING_RECOMMENDED_FIELD", "HEADER_AUTOBIND_MISSING", "ROADMAP_UNLINKED", "RETURN_HEADER_FORMAT_WARNING"):
        res = triage_defect(code, detail="minor metadata warning", lang="en")
        assert res["disposition"] == "non_blocking_parallel"
        assert res["blocking"] is False
        assert res["parallel_fix_allowed"] is True
        assert res["known"] is True
        assert res["suggested_command"]
        assert not _CJK_RE.search(res["description"])

    # Blocking substantive defects
    for code in (
        "SELF_AUDIT_FORBIDDEN",
        "OUT_OF_LANE_WRITE",
        "FORBIDDEN_ZONE_TOUCHED",
        "CREDENTIAL_LEAK_DETECTED",
        "TEST_FAILURE",
        "COMMIT_TREE_MISMATCH",
        "DELIVERY_MISSING",
    ):
        res = triage_defect(code, lang="en")
        assert res["disposition"] == "blocking_substantive"
        assert res["blocking"] is True
        assert res["parallel_fix_allowed"] is False
        assert res["known"] is True
        assert not _CJK_RE.search(res["description"])

    # Unknown unregistered defect codes MUST fail-closed into blocking_substantive
    for unknown_code in ("COMPLETELY_UNKNOWN_DEFECT", "UNREGISTERED_MINOR_WARN", "TYPO_CODE_999"):
        res = triage_defect(unknown_code, lang="en")
        assert res["disposition"] == "blocking_substantive"
        assert res["blocking"] is True
        assert res["parallel_fix_allowed"] is False
        assert res["known"] is False
        assert not _CJK_RE.search(res["description"])


def test_cli_audit_classify_and_triage_defect_json_and_en_zero_cjk(tmp_path: Path) -> None:
    gov = _make_temp_gov_root(tmp_path)
    _write_card(
        gov,
        "claimed",
        "DEMO-CLI-L2",
        [
            "task_id: DEMO-CLI-L2",
            "title: Standard code card",
            "project: demo-f302",
            "task_mode: code",
            "task_class: standard",
            "status: claimed",
            "lane:",
            "  paths:",
            "    - tools/",
        ],
    )
    _write_card(
        gov,
        "claimed",
        "DEMO-CLI-DOWN",
        [
            "task_id: DEMO-CLI-DOWN",
            "title: Illegal downgrade",
            "project: demo-f302",
            "task_mode: code",
            "risk_tier: L1_LOW",
            "status: claimed",
            "lane:",
            "  paths:",
            "    - schema/",
        ],
    )

    # classify --json --lang en (success)
    rc, out, err = _run_cli(
        ["audit", "classify", "--task-id", "DEMO-CLI-L2", "--workspace-root", str(gov), "--lang", "en", "--json"]
    )
    assert rc == 0, err
    assert not _CJK_RE.search(out)
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["effective_tier"] == "L2_STANDARD"
    assert payload["incremental_evidence_reuse"] is True

    # classify text mode --lang en (zero CJK)
    rc_txt, out_txt, err_txt = _run_cli(
        ["audit", "classify", "--task-id", "DEMO-CLI-L2", "--workspace-root", str(gov), "--lang", "en"]
    )
    assert rc_txt == 0, err_txt
    assert "L2_STANDARD" in out_txt
    assert not _CJK_RE.search(out_txt)

    # classify downgrade rejected with exit code 4 and zero CJK in en
    rc_down, out_down, _err_down = _run_cli(
        ["audit", "classify", "--task-id", "DEMO-CLI-DOWN", "--workspace-root", str(gov), "--lang", "en", "--json"]
    )
    assert rc_down == 4
    assert not _CJK_RE.search(out_down)
    payload_down = json.loads(out_down)
    assert payload_down["ok"] is False
    assert payload_down["error_code"] == "RISK_TIER_DOWNGRADE_FORBIDDEN"

    # classify missing task -> exit code 1 and TASK_NOT_FOUND
    rc_nf, out_nf, _err_nf = _run_cli(
        ["audit", "classify", "--task-id", "DEMO-MISSING", "--workspace-root", str(gov), "--lang", "en", "--json"]
    )
    assert rc_nf == 1
    assert not _CJK_RE.search(out_nf)
    payload_nf = json.loads(out_nf)
    assert payload_nf["error_code"] == "TASK_NOT_FOUND"

    # triage-defect --json --lang en (non-blocking parallel)
    rc_t1, out_t1, err_t1 = _run_cli(
        ["audit", "triage-defect", "--defect-code", "HEADER_AUTOBIND_MISSING", "--lang", "en", "--json"]
    )
    assert rc_t1 == 0, err_t1
    assert not _CJK_RE.search(out_t1)
    p_t1 = json.loads(out_t1)
    assert p_t1["ok"] is True
    assert p_t1["disposition"] == "non_blocking_parallel"
    assert p_t1["blocking"] is False
    assert p_t1["parallel_fix_allowed"] is True

    # triage-defect text mode --lang en (unknown code -> fail-closed blocking_substantive, zero CJK)
    rc_t2, out_t2, err_t2 = _run_cli(
        ["audit", "triage-defect", "--defect-code", "MYSTERY_DEFECT_CODE", "--lang", "en"]
    )
    assert rc_t2 == 0, err_t2
    assert "blocking_substantive" in out_t2
    assert not _CJK_RE.search(out_t2)
