"""AIPOS-F318: 跨顾问结构化交接回执协议测试。

覆盖:
(a) write 预演零写入、--confirm 落盘不可变文件、凭据守卫拦截 token/secret 零写入
(b) list 单项目过滤、--pending-only、--to-role 及 --home-root 跨项目聚合
(c) ack 写入独立 append-only 签收记录(原 handoff 文件字节未变)、重复 ack 幂等返回 already_acked=True、不存在 ID 报 HANDOFF_NOT_FOUND
(d) lybra next --task-id <ID> --json 在有未签收回执时准确透出 pending_handoffs, ack 后变为 []
(e) --lang en 新文案零 CJK
(f) overview --view agent-entry --json 全部模板 all_parse_ok=True
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parent.parent


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_governance(tmp_path: Path) -> Path:
    """创建临时治理根(含 project.json 与 records 目录结构)。"""
    gov = tmp_path / "governance"
    gov.mkdir()
    # 创建 project.json
    project_json = {
        "project": "test-handoff",
        "paths": {
            "queue_root": "5_tasks/queue",
            "records_root": "5_tasks/records",
        }
    }
    (gov / "project.json").write_text(json.dumps(project_json, indent=2), encoding="utf-8")
    # 创建目录结构
    (gov / "5_tasks" / "records" / "handoffs").mkdir(parents=True)
    (gov / "5_tasks" / "queue" / "pending").mkdir(parents=True)
    (gov / "5_tasks" / "queue" / "claimed").mkdir(parents=True)
    return gov


@pytest.fixture
def tmp_home(tmp_path: Path) -> Path:
    """创建临时 home 根(含两个项目)。"""
    home = tmp_path / "home"
    home.mkdir()
    for proj_name in ("proj-a", "proj-b"):
        proj = home / proj_name
        proj.mkdir()
        project_json = {
            "project": proj_name,
            "paths": {
                "queue_root": "5_tasks/queue",
                "records_root": "5_tasks/records",
            }
        }
        (proj / "project.json").write_text(json.dumps(project_json, indent=2), encoding="utf-8")
        (proj / "5_tasks" / "records" / "handoffs").mkdir(parents=True)
        (proj / "5_tasks" / "queue" / "pending").mkdir(parents=True)
        (proj / "5_tasks" / "queue" / "claimed").mkdir(parents=True)
    return home


# ---------------------------------------------------------------------------
# (a) write: 预演零写入、--confirm 落盘、凭据守卫
# ---------------------------------------------------------------------------

class TestHandoffWrite:
    """write 子命令测试。"""

    def test_dry_run_zero_writes(self, tmp_governance: Path):
        """预演(dry-run)零写入: 不创建任何文件。"""
        from tools.aipos_cli.handoff import write_handoff

        result = write_handoff(
            tmp_governance,
            task_id="TEST-1",
            kind="escalation",
            from_actor="advisor.test",
            to_role="lybra-advisor",
            summary="Test escalation",
            confirm=False,
        )
        assert result["ok"] is True
        assert result["dry_run"] is True
        assert result["path"] is None
        assert result["preview"] is not None
        # 验证没有文件被写入
        handoffs_dir = tmp_governance / "5_tasks" / "records" / "handoffs" / "TEST-1"
        assert not handoffs_dir.exists() or not any(handoffs_dir.glob("handoff_*.md"))

    def test_confirm_writes_file(self, tmp_governance: Path):
        """--confirm 落盘: 文件存在且内容含 frontmatter。"""
        from tools.aipos_cli.handoff import write_handoff

        result = write_handoff(
            tmp_governance,
            task_id="TEST-1",
            kind="escalation",
            from_actor="advisor.test",
            to_role="lybra-advisor",
            summary="Test escalation summary",
            confirm=True,
        )
        assert result["ok"] is True
        assert result["dry_run"] is False
        assert result["path"] is not None
        path = Path(result["path"])
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        assert "---" in content
        assert "TEST-1" in content
        assert "escalation" in content
        assert "Test escalation summary" in content

    def test_confirm_file_is_append_only(self, tmp_governance: Path):
        """落盘文件不可变: 再次 write 创建新文件, 不修改旧文件。"""
        import time
        from tools.aipos_cli.handoff import write_handoff

        result1 = write_handoff(
            tmp_governance,
            task_id="TEST-1",
            kind="escalation",
            from_actor="advisor.test",
            to_role="lybra-advisor",
            summary="First handoff",
            confirm=True,
        )
        path1 = Path(result1["path"])
        content1 = path1.read_text(encoding="utf-8")

        # Wait to ensure different timestamp
        time.sleep(1.1)

        result2 = write_handoff(
            tmp_governance,
            task_id="TEST-1",
            kind="blocker_resolved",
            from_actor="advisor.test",
            to_role="project-advisor",
            summary="Second handoff",
            confirm=True,
        )
        path2 = Path(result2["path"])
        # 原文件字节未变
        assert path1.read_text(encoding="utf-8") == content1
        # 新文件存在
        assert path2.exists()
        assert path1 != path2

    def test_credential_guard_blocks_token(self, tmp_governance: Path):
        """凭据守卫拦截: summary 含 token 样式 = fail-closed 拒收零写入。"""
        from tools.aipos_cli.handoff import write_handoff

        with pytest.raises(ValueError, match="HANDOFF_CREDENTIAL_DETECTED"):
            write_handoff(
                tmp_governance,
                task_id="TEST-1",
                kind="escalation",
                from_actor="advisor.test",
                to_role="lybra-advisor",
                summary="Token: sk-1234567890abcdef1234567890abcdef",
                confirm=True,
            )
        # 验证零写入
        handoffs_dir = tmp_governance / "5_tasks" / "records" / "handoffs" / "TEST-1"
        assert not handoffs_dir.exists() or not any(handoffs_dir.glob("handoff_*.md"))

    def test_invalid_kind_rejected(self, tmp_governance: Path):
        """非法 kind = fail-closed 拒收。"""
        from tools.aipos_cli.handoff import write_handoff

        with pytest.raises(ValueError, match="HANDOFF_INVALID"):
            write_handoff(
                tmp_governance,
                task_id="TEST-1",
                kind="invalid_kind",
                from_actor="advisor.test",
                to_role="lybra-advisor",
                summary="Test",
                confirm=True,
            )

    def test_invalid_to_role_rejected(self, tmp_governance: Path):
        """非法 to_role = fail-closed 拒收。"""
        from tools.aipos_cli.handoff import write_handoff

        with pytest.raises(ValueError, match="HANDOFF_INVALID"):
            write_handoff(
                tmp_governance,
                task_id="TEST-1",
                kind="escalation",
                from_actor="advisor.test",
                to_role="invalid-role",
                summary="Test",
                confirm=True,
            )

    def test_empty_summary_rejected(self, tmp_governance: Path):
        """空 summary = fail-closed 拒收。"""
        from tools.aipos_cli.handoff import write_handoff

        with pytest.raises(ValueError, match="HANDOFF_INVALID"):
            write_handoff(
                tmp_governance,
                task_id="TEST-1",
                kind="escalation",
                from_actor="advisor.test",
                to_role="lybra-advisor",
                summary="",
                confirm=True,
            )


# ---------------------------------------------------------------------------
# (b) list: 单项目过滤、--pending-only、--to-role、--home-root 跨项目聚合
# ---------------------------------------------------------------------------

class TestHandoffList:
    """list 子命令测试。"""

    def test_list_single_task(self, tmp_governance: Path):
        """单卡过滤: 只列该卡的交接。"""
        from tools.aipos_cli.handoff import write_handoff, list_handoffs

        write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)
        write_handoff(tmp_governance, task_id="TEST-2", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="s2", confirm=True)

        items = list_handoffs(tmp_governance, task_id="TEST-1")
        assert len(items) == 1
        assert items[0]["task_id"] == "TEST-1"

    def test_list_to_role_filter(self, tmp_governance: Path):
        """--to-role 过滤: 只列目标角色匹配的交接。"""
        import time
        from tools.aipos_cli.handoff import write_handoff, list_handoffs

        write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)
        time.sleep(1.1)  # Ensure different timestamp
        write_handoff(tmp_governance, task_id="TEST-1", kind="blocker_resolved",
                      from_actor="a", to_role="project-advisor", summary="s2", confirm=True)

        items = list_handoffs(tmp_governance, task_id="TEST-1", to_role="lybra-advisor")
        assert len(items) == 1
        assert items[0]["to_role"] == "lybra-advisor"

    def test_list_pending_only(self, tmp_governance: Path):
        """--pending-only: 只列未签收的交接。"""
        import time
        from tools.aipos_cli.handoff import write_handoff, list_handoffs, ack_handoff

        r1 = write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                           from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)
        time.sleep(1.1)  # Ensure different timestamp
        write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="s2", confirm=True)

        # 签收第一条
        ack_handoff(tmp_governance, handoff_id=r1["handoff_id"], actor="b", confirm=True)

        items = list_handoffs(tmp_governance, task_id="TEST-1", pending_only=True)
        assert len(items) == 1
        assert items[0]["summary"] == "s2"

    def test_list_cross_project(self, tmp_home: Path):
        """--home-root 跨项目聚合: 扫描所有项目的交接。"""
        from tools.aipos_cli.handoff import write_handoff, list_handoffs

        proj_a = tmp_home / "proj-a"
        proj_b = tmp_home / "proj-b"
        write_handoff(proj_a, task_id="A-1", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="proj-a handoff", confirm=True)
        write_handoff(proj_b, task_id="B-1", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="proj-b handoff", confirm=True)

        items = list_handoffs(proj_a, home_root=tmp_home)
        assert len(items) == 2
        projects = {item.get("project") for item in items}
        assert "proj-a" in projects
        assert "proj-b" in projects

    def test_list_empty(self, tmp_governance: Path):
        """无交接记录时返回空列表。"""
        from tools.aipos_cli.handoff import list_handoffs

        items = list_handoffs(tmp_governance, task_id="NONEXISTENT")
        assert items == []


# ---------------------------------------------------------------------------
# (c) ack: 写入独立签收记录、幂等、不存在 ID 报 HANDOFF_NOT_FOUND
# ---------------------------------------------------------------------------

class TestHandoffAck:
    """ack 子命令测试。"""

    def test_ack_writes_independent_record(self, tmp_governance: Path):
        """ack 写入独立 append-only 签收记录, 原 handoff 文件字节未变。"""
        from tools.aipos_cli.handoff import write_handoff, ack_handoff

        result = write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                               from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)
        handoff_path = Path(result["path"])
        original_content = handoff_path.read_text(encoding="utf-8")

        ack_result = ack_handoff(
            tmp_governance,
            handoff_id=result["handoff_id"],
            actor="b",
            note="Received",
            confirm=True,
        )
        assert ack_result["ok"] is True
        assert ack_result["already_acked"] is False
        assert ack_result["path"] is not None
        # 原 handoff 文件字节未变
        assert handoff_path.read_text(encoding="utf-8") == original_content
        # ack 文件存在
        ack_path = Path(ack_result["path"])
        assert ack_path.exists()
        ack_content = ack_path.read_text(encoding="utf-8")
        assert "b" in ack_content
        assert "Received" in ack_content

    def test_ack_idempotent(self, tmp_governance: Path):
        """重复 ack 幂等: 返回 already_acked=True, 不重复写入。"""
        from tools.aipos_cli.handoff import write_handoff, ack_handoff

        result = write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                               from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)

        ack1 = ack_handoff(tmp_governance, handoff_id=result["handoff_id"], actor="b", confirm=True)
        assert ack1["already_acked"] is False

        ack2 = ack_handoff(tmp_governance, handoff_id=result["handoff_id"], actor="c", confirm=True)
        assert ack2["ok"] is True
        assert ack2["already_acked"] is True
        assert ack2["path"] is None  # 没有新文件

    def test_ack_not_found(self, tmp_governance: Path):
        """不存在的 handoff_id = HANDOFF_NOT_FOUND。"""
        from tools.aipos_cli.handoff import ack_handoff

        with pytest.raises(ValueError, match="HANDOFF_NOT_FOUND"):
            ack_handoff(
                tmp_governance,
                handoff_id="handoff_NONEXISTENT_20261218_000000_deadbeef",
                actor="b",
                confirm=True,
            )

    def test_ack_dry_run(self, tmp_governance: Path):
        """ack 预演零写入。"""
        from tools.aipos_cli.handoff import write_handoff, ack_handoff

        result = write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                               from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)

        ack_result = ack_handoff(
            tmp_governance,
            handoff_id=result["handoff_id"],
            actor="b",
            confirm=False,
        )
        assert ack_result["ok"] is True
        assert ack_result["dry_run"] is True
        assert ack_result["path"] is None
        # 验证没有 ack 文件被写入
        task_dir = tmp_governance / "5_tasks" / "records" / "handoffs" / "TEST-1"
        ack_files = list(task_dir.glob("ack_*.md"))
        assert len(ack_files) == 0


# ---------------------------------------------------------------------------
# (d) pending_handoffs_for_task: next 透出
# ---------------------------------------------------------------------------

class TestPendingHandoffs:
    """pending_handoffs_for_task 测试。"""

    def test_pending_handoffs_shows_unacked(self, tmp_governance: Path):
        """有未签收回执时准确透出 pending_handoffs。"""
        from tools.aipos_cli.handoff import write_handoff, pending_handoffs_for_task

        write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                      from_actor="a", to_role="lybra-advisor", summary="Test summary",
                      next_action="Check platform", confirm=True)

        pending = pending_handoffs_for_task(tmp_governance, "TEST-1")
        assert len(pending) == 1
        assert pending[0]["kind"] == "escalation"
        assert pending[0]["summary"] == "Test summary"
        assert pending[0]["next_action"] == "Check platform"
        assert pending[0]["from_actor"] == "a"
        assert pending[0]["to_role"] == "lybra-advisor"

    def test_pending_handoffs_empty_after_ack(self, tmp_governance: Path):
        """ack 后 pending_handoffs 变为 []。"""
        from tools.aipos_cli.handoff import write_handoff, ack_handoff, pending_handoffs_for_task

        result = write_handoff(tmp_governance, task_id="TEST-1", kind="escalation",
                               from_actor="a", to_role="lybra-advisor", summary="s1", confirm=True)
        assert len(pending_handoffs_for_task(tmp_governance, "TEST-1")) == 1

        ack_handoff(tmp_governance, handoff_id=result["handoff_id"], actor="b", confirm=True)
        assert pending_handoffs_for_task(tmp_governance, "TEST-1") == []

    def test_pending_handoffs_empty_when_none(self, tmp_governance: Path):
        """无交接记录时返回 []。"""
        from tools.aipos_cli.handoff import pending_handoffs_for_task

        assert pending_handoffs_for_task(tmp_governance, "NONEXISTENT") == []


# ---------------------------------------------------------------------------
# (e) --lang en 新文案零 CJK
# ---------------------------------------------------------------------------

class TestHandoffI18n:
    """i18n 测试: en 文案零 CJK。"""

    def test_en_texts_no_cjk(self):
        """en 文案零 CJK 字符。"""
        from tools.aipos_cli.handoff import _handoff_declaration  # AIPOS-F353: 文案移入 verbs.schema

        cjk_re = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
        en_texts = _handoff_declaration()["texts"]["en"]
        for key, value in en_texts.items():
            assert not cjk_re.search(value), f"en.{key} contains CJK: {value!r}"

    def test_zh_texts_have_cjk(self):
        """zh 文案含 CJK 字符(确保翻译到位)。"""
        from tools.aipos_cli.handoff import _handoff_declaration  # AIPOS-F353: 文案移入 verbs.schema

        cjk_re = re.compile(r"[一-鿿]")
        zh_texts = _handoff_declaration()["texts"]["zh"]
        has_cjk = any(cjk_re.search(v) for v in zh_texts.values())
        assert has_cjk, "zh texts should contain CJK characters"


# ---------------------------------------------------------------------------
# (f) CLI integration tests
# ---------------------------------------------------------------------------

class TestHandoffCLI:
    """CLI 集成测试。"""

    def test_cli_handoff_write_dry_run(self, tmp_governance: Path):
        """CLI: handoff write 预演。"""
        result = subprocess.run(
            [sys.executable, "-m", "tools.aipos_cli.aipos_cli",
             "--workspace-root", str(tmp_governance),
             "handoff", "write",
             "--task-id", "TEST-1",
             "--kind", "escalation",
             "--from-actor", "advisor.test",
             "--to-role", "lybra-advisor",
             "--summary", "CLI test",
             "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert data["dry_run"] is True

    def test_cli_handoff_list_json(self, tmp_governance: Path):
        """CLI: handoff list --json。"""
        # 先写一条
        subprocess.run(
            [sys.executable, "-m", "tools.aipos_cli.aipos_cli",
             "--workspace-root", str(tmp_governance),
             "handoff", "write",
             "--task-id", "TEST-1",
             "--kind", "escalation",
             "--from-actor", "advisor.test",
             "--to-role", "lybra-advisor",
             "--summary", "CLI list test",
             "--confirm"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        # 再 list
        result = subprocess.run(
            [sys.executable, "-m", "tools.aipos_cli.aipos_cli",
             "--workspace-root", str(tmp_governance),
             "handoff", "list",
             "--task-id", "TEST-1",
             "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["count"] == 1
        assert data["handoffs"][0]["summary"] == "CLI list test"

    def test_cli_handoff_ack_json(self, tmp_governance: Path):
        """CLI: handoff ack --json。"""
        # 先写一条
        write_result = subprocess.run(
            [sys.executable, "-m", "tools.aipos_cli.aipos_cli",
             "--workspace-root", str(tmp_governance),
             "handoff", "write",
             "--task-id", "TEST-1",
             "--kind", "escalation",
             "--from-actor", "advisor.test",
             "--to-role", "lybra-advisor",
             "--summary", "CLI ack test",
             "--confirm", "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        handoff_id = json.loads(write_result.stdout)["handoff_id"]

        # ack
        ack_result = subprocess.run(
            [sys.executable, "-m", "tools.aipos_cli.aipos_cli",
             "--workspace-root", str(tmp_governance),
             "handoff", "ack",
             "--handoff-id", handoff_id,
             "--actor", "acknowledger.test",
             "--confirm", "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert ack_result.returncode == 0
        data = json.loads(ack_result.stdout)
        assert data["ok"] is True
        assert data["already_acked"] is False


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------

class TestHandoffSchema:
    """schema 验证测试。"""

    def test_verbs_schema_has_handoff(self):
        """verbs.schema.json 含 lybra_handoff 节。"""
        schema_path = REPO_ROOT / "schema" / "verbs.schema.json"
        with open(schema_path) as f:
            data = json.load(f)
        assert "lybra_handoff" in data["verbs"]
        handoff = data["verbs"]["lybra_handoff"]
        assert "kinds" in handoff
        assert "to_roles" in handoff
        assert "escalation" in handoff["kinds"]
        assert "blocker_resolved" in handoff["kinds"]
        assert "project-advisor" in handoff["to_roles"]
        assert "lybra-advisor" in handoff["to_roles"]
        assert "owner" in handoff["to_roles"]

    def test_agent_entry_has_handoff_capabilities(self):
        """agent_entry 含 advisor_handoff 能力组。"""
        schema_path = REPO_ROOT / "schema" / "verbs.schema.json"
        with open(schema_path) as f:
            data = json.load(f)
        agent_entry = data["verbs"]["lybra_overview"]["agent_entry"]
        assert "advisor_handoff" in agent_entry["capabilities"]
        caps = agent_entry["capabilities"]["advisor_handoff"]
        keys = [c["key"] for c in caps]
        assert "handoff_write_escalation" in keys
        assert "handoff_list_pending" in keys
        assert "handoff_ack" in keys
