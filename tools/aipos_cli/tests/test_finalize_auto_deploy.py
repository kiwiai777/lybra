"""Finalize deploy behaviour (AIPOS-FND-9 origin; AIPOS-F310 item 2: implicit auto-deploy retired).

AIPOS-F310: deployment happens only with an explicit ``--deploy`` (and the single-source publish authorization
``finalize.finalize_publish_policy`` saying deploy_allowed). Without ``--deploy`` a gate-side drift is observed, never deployed,
and the result / record carry ``deploy_status=not_attempted`` with the exit spelled out
(the not_attempted path itself is covered by tests/test_aipos_f310_finalize_identity_and_local_publish_policy.py;
this file's git-whole-substitute fixture has been stale since F135's repo merge lock: product_root is not a git repo).
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

from tools.aipos_cli.finalize import finalize_task


# AIPOS-R6M FIX-1: finalize_task now gates on stage_archive (大项A③). The auto-deploy
# tests exercise git/deploy behavior, not the stage gate — mock it out so they stay focused.
_STAGE_GATE_OK = {
    "passed": True,
    "message": "Stage gate OK (mocked)",
    "stage_archive_dir": None,
    "snapshot_count": 1,
    "path_key": "stage_archive",
}


@pytest.fixture
def mock_git_setup(tmp_path):
    """Setup mock product-repo + governance-root structures (two-root, matches real layout)."""
    # AIPOS-R6A 靶子⑦: finalize 硬拒 workspace_root == governance_root。单根测试已失效,
    # 改为分离双根: product=产品仓(git/deploy 操作), gov=治理仓(审计裁决 + stage_archive)。
    product_root = tmp_path / "product"
    gov_root = tmp_path / "gov"
    product_root.mkdir()
    gov_root.mkdir()

    # Create task_cards structure (display-only report; NOT judged by finalize anymore)
    task_dir = product_root / "task_cards" / "TEST-TASK"
    task_dir.mkdir(parents=True)
    audit_report = task_dir / "AUDIT-REPORT-001.md"
    audit_report.write_text("# Audit Report\n(no frontmatter, as real reports ship today)\n")

    # AIPOS-FND-14: finalize eligibility now reads the AUTHORITATIVE gate audit_verdict_record
    # under governance_root/5_tasks/records/audit_verdicts/<task_id>/*.md, not the report above.
    verdicts_dir = gov_root / "5_tasks" / "records" / "audit_verdicts" / "TEST-TASK"
    verdicts_dir.mkdir(parents=True)
    verdict_record = verdicts_dir / "verdict_TEST-TASK_20260101_000000_audit-test.md"
    # AIPOS-F310: 夹具补齐门生裁决记录形(event_type / verdict_id 命名约定 / auditor_instance; 原缺 = 「无门生 PASS 裁决」BLOCK, 用例自 FND-14 起即未真跑)
    verdict_record.write_text(
        "---\n"
        "record_type: audit_verdict_record\n"
        "event_type: mcp_audit_verdict\n"
        f"verdict_id: verdict_TEST-TASK_20260101_000000_audit-test\n"
        "verdict: PASS\n"
        "reviewed_task_id: TEST-TASK\n"
        "verdict_at: '2026-01-01T00:00:00Z'\n"
        "auditor_instance: audit-test\n"
        "---\n"
        "# MCP Audit Verdict Record\n"
    )

    # AIPOS-R6M FIX-1: stage_archive 门票 — 治理仓需含阶段快照 (check_stage_archive_gate
    # 在测试中被 mock, 此目录仅用于真实双根语义, 不影响断言)。
    stage_archive = gov_root / "stage_archive"
    stage_archive.mkdir()
    (stage_archive / "2026-06-03_mcp-claim-and-bounded-delegation.md").write_text(
        "# Stage snapshot\n", encoding="utf-8"
    )

    # Create .deploy structure
    deploy_dir = product_root / ".deploy"
    current_dir = deploy_dir / "releases" / "20260808_120000-abc1234"
    current_dir.mkdir(parents=True)

    version_file = current_dir / "VERSION"
    version_file.write_text(
        "git_commit: abc1234567890abcdef1234567890abcdef1234\n"
    )

    current_link = deploy_dir / "current"
    current_link.symlink_to(current_dir)

    # Create lybra-deploy script
    deploy_script = product_root / "tools" / "lybra-deploy"
    deploy_script.parent.mkdir(parents=True)
    deploy_script.write_text("#!/bin/bash\necho 'Deployed successfully'\n")
    deploy_script.chmod(0o755)

    return product_root, gov_root


@patch("tools.aipos_cli.finalize.subprocess.run")
@patch("tools.aipos_cli.finalize.check_stage_archive_gate", return_value=_STAGE_GATE_OK)
def test_finalize_auto_deploy_gate_side_changes(mock_stage_gate, mock_subprocess, mock_git_setup):
    """Explicit --deploy deploys when gate-side changes are detected (AIPOS-F310: the implicit auto-deploy is retired)."""
    workspace_root, governance_root = mock_git_setup
    
    # Mock git commands
    def subprocess_side_effect(*args, **kwargs):
        cmd = args[0]
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        
        if cmd == ["git", "rev-parse", "HEAD"]:
            # Before commit: HEAD matches deployed (integrity OK)
            # After commit: HEAD advances (drift detected)
            if mock_subprocess.call_count <= 3:  # First few calls (integrity check)
                result.stdout = "abc1234567890abcdef1234567890abcdef1234"
            else:  # After commit
                result.stdout = "new1234567890abcdef1234567890abcdef1234"
        elif cmd == ["git", "status", "--porcelain"]:
            # Has changes to commit
            result.stdout = "M tools/mcp_server/tools.py\n"
        elif cmd[0:2] == ["git", "add"]:
            pass  # Success
        elif cmd[0:2] == ["git", "commit"] or (len(cmd) > 2 and cmd[2] == "commit"):
            result.stdout = "Committed\n"
        elif cmd == ["git", "rev-list", "--count", "abc1234567890abcdef1234567890abcdef1234..new1234567890abcdef1234567890abcdef1234"]:
            result.stdout = "1"
        elif cmd[0:2] == ["git", "log"]:
            result.stdout = "new1234 feat: gate change\n"
        elif cmd[0:2] == ["git", "diff"]:
            result.stdout = "tools/mcp_server/tools.py\n"
        elif str(workspace_root / "tools" / "lybra-deploy") in str(cmd):
            # Mock deployment
            result.stdout = "[lybra-deploy] Deployed successfully\n"
        
        return result
    
    mock_subprocess.side_effect = subprocess_side_effect
    
    # Run finalize (explicit --deploy: AIPOS-F310 item 2 — deploy only on the explicit flag)
    result = finalize_task(
        task_id="TEST-TASK",
        actor="test-actor",
        workspace_root=workspace_root,
        governance_root=governance_root,
        dry_run=False,
        push=False,
        deploy=True,
    )
    
    # Verify finalize succeeded
    assert result["verdict"] == "PASS"
    assert result["committed"] is True
    
    # Verify the explicit deploy ran
    assert result["deployed"] is True
    assert result["deployment_skipped"] is False
    assert result["deployment_error"] is None
    assert result["deploy_status"] == "deployed"
    
    # Verify operations include deployment
    operations = result["operations"]
    assert any("--deploy was given" in op for op in operations)
    assert any("deployed successfully" in op.lower() for op in operations)


@patch("tools.aipos_cli.finalize.subprocess.run")
@patch("tools.aipos_cli.finalize.check_stage_archive_gate", return_value=_STAGE_GATE_OK)
def test_finalize_skip_deploy_cli_side_only(mock_stage_gate, mock_subprocess, mock_git_setup):
    """Test that finalize skips deployment for CLI-side only changes."""
    workspace_root, governance_root = mock_git_setup
    
    # Mock git commands - CLI-side changes only
    def subprocess_side_effect(*args, **kwargs):
        cmd = args[0]
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        
        if cmd == ["git", "rev-parse", "HEAD"]:
            # Before commit: matches deployed; after: advanced
            if mock_subprocess.call_count <= 3:
                result.stdout = "abc1234567890abcdef1234567890abcdef1234"
            else:
                result.stdout = "new1234567890abcdef1234567890abcdef1234"
        elif cmd == ["git", "status", "--porcelain"]:
            result.stdout = "M tools/aipos_cli/finalize.py\n"
        elif cmd[0:2] == ["git", "add"]:
            pass
        elif cmd[0:2] == ["git", "commit"] or (len(cmd) > 2 and cmd[2] == "commit"):
            result.stdout = "Committed\n"
        elif cmd == ["git", "rev-list", "--count", "abc1234567890abcdef1234567890abcdef1234..new1234567890abcdef1234567890abcdef1234"]:
            result.stdout = "1"
        elif cmd[0:2] == ["git", "log"]:
            result.stdout = "new1234 feat: CLI change\n"
        elif cmd[0:2] == ["git", "diff"]:
            result.stdout = "tools/aipos_cli/finalize.py\n"
        
        return result
    
    mock_subprocess.side_effect = subprocess_side_effect
    
    # Run finalize
    result = finalize_task(
        task_id="TEST-TASK",
        actor="test-actor",
        workspace_root=workspace_root,
        governance_root=governance_root,
        dry_run=False,
        push=False,
    )
    
    # Verify finalize succeeded
    assert result["verdict"] == "PASS"
    assert result["committed"] is True
    
    # Verify deployment was skipped (CLI-side only)
    assert result["deployed"] is False
    assert result["deployment_skipped"] is True
    assert result["deployment_error"] is None
    
    # Verify operations show deployment skipped
    operations = result["operations"]
    assert any("CLI-side" in op for op in operations)


@patch("tools.aipos_cli.finalize.subprocess.run")
@patch("tools.aipos_cli.finalize.check_stage_archive_gate", return_value=_STAGE_GATE_OK)
def test_finalize_deploy_failure_does_not_block_finalize(mock_stage_gate, mock_subprocess, mock_git_setup):
    """AIPOS-FINALIZE-FIX-1: (explicit --deploy) deploy 失败 → finalize 整体 FAIL, 但 commit 已发生 (不粉饰为 PASS)。

    验证部署失败被如实记录: verdict=FAIL, committed=True, deployment_error 非空。
    AIPOS-F310: the flag is explicit — without it nothing is deployed (see the not_attempted test above).
    """
    workspace_root, governance_root = mock_git_setup
    
    # Mock git commands with deployment failure
    def subprocess_side_effect(*args, **kwargs):
        cmd = args[0]
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        
        if cmd == ["git", "rev-parse", "HEAD"]:
            if mock_subprocess.call_count <= 3:
                result.stdout = "abc1234567890abcdef1234567890abcdef1234"
            else:
                result.stdout = "new1234567890abcdef1234567890abcdef1234"
        elif cmd == ["git", "status", "--porcelain"]:
            result.stdout = "M tools/mcp_server/tools.py\n"
        elif cmd[0:2] == ["git", "add"]:
            pass
        elif cmd[0:2] == ["git", "commit"] or (len(cmd) > 2 and cmd[2] == "commit"):
            result.stdout = "Committed\n"
        elif cmd == ["git", "rev-list", "--count", "abc1234567890abcdef1234567890abcdef1234..new1234567890abcdef1234567890abcdef1234"]:
            result.stdout = "1"
        elif cmd[0:2] == ["git", "log"]:
            result.stdout = "new1234 feat: gate change\n"
        elif cmd[0:2] == ["git", "diff"]:
            result.stdout = "tools/mcp_server/tools.py\n"
        elif str(workspace_root / "tools" / "lybra-deploy") in str(cmd):
            # Mock deployment failure
            result.returncode = 1
            result.stderr = "Deployment validation failed"
            raise subprocess.CalledProcessError(1, cmd, stderr="Deployment validation failed")
        
        return result
    
    mock_subprocess.side_effect = subprocess_side_effect
    
    # Run finalize (explicit --deploy)
    result = finalize_task(
        task_id="TEST-TASK",
        actor="test-actor",
        workspace_root=workspace_root,
        governance_root=governance_root,
        dry_run=False,
        push=False,
        deploy=True,
    )
    
    # AIPOS-FINALIZE-FIX-1: deploy 失败 → finalize 整体 FAIL (commit 已发生, 但不报成功)。
    assert result["verdict"] == "FAIL"
    assert result["committed"] is True
    
    # Verify deployment failed but was recorded
    assert result["deployed"] is False
    assert result["deployment_skipped"] is False
    assert result["deployment_error"] is not None
    # F-R4B2-3: Updated error message format (invoke_lybra_deploy wraps subprocess error)
    assert ("Deployment validation failed" in result["deployment_error"] or 
            "Failed to invoke lybra-deploy" in result["deployment_error"])
    
    # Verify operations show deployment failure (explicit-deploy / verify 路径)
    operations = result["operations"]
    assert any("FAILED" in op and "deploy" in op.lower() for op in operations)


@patch("tools.aipos_cli.finalize.subprocess.run")
@patch("tools.aipos_cli.finalize.check_stage_archive_gate", return_value=_STAGE_GATE_OK)
def test_finalize_no_drift_no_deploy(mock_stage_gate, mock_subprocess, mock_git_setup):
    """Test that finalize doesn't deploy when there's no drift."""
    workspace_root, governance_root = mock_git_setup
    
    # Mock git commands - no drift (HEAD == deployed)
    def subprocess_side_effect(*args, **kwargs):
        cmd = args[0]
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        
        if cmd == ["git", "rev-parse", "HEAD"]:
            # Same as deployed
            result.stdout = "abc1234567890abcdef1234567890abcdef1234"
        elif cmd == ["git", "status", "--porcelain"]:
            result.stdout = "M tools/mcp_server/tools.py\n"
        elif cmd[0:2] == ["git", "add"]:
            pass
        elif cmd[0:2] == ["git", "commit"] or (len(cmd) > 2 and cmd[2] == "commit"):
            result.stdout = "Committed\n"
        
        return result
    
    mock_subprocess.side_effect = subprocess_side_effect
    
    # Run finalize
    result = finalize_task(
        task_id="TEST-TASK",
        actor="test-actor",
        workspace_root=workspace_root,
        governance_root=governance_root,
        dry_run=False,
        push=False,
    )
    
    # Verify finalize succeeded
    assert result["verdict"] == "PASS"
    assert result["committed"] is True
    
    # Verify deployment was skipped (no drift)
    assert result["deployed"] is False
    assert result["deployment_skipped"] is True
    
    # Verify operations show no drift
    operations = result["operations"]
    assert any("up-to-date" in op.lower() for op in operations)
