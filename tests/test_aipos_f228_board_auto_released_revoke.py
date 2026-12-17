"""AIPOS-F228 — F225(介入分级)× F226(看板一键裁决)跨卡衔接守卫: 看板收件箱「已自动放行」栏(设计稿
governance/research/2026-10-24-owner-intervention-tiers-design.md §5)。

件② 回归守卫: 第二档事项(自动放行记录 = owner_inbox.revocable_notices, 与 CLI 同读 collect_inbox)出现在看板「已自动放行」栏、不计待定件数;
Owner 会话一键撤回(F226 同一写路由 envelope_board.handle_owner_write + owner_inbox.decide, 不另立)→ 卡停住(推导核 / loop 以
auto_release_revoked 结束, 第一档事由 withdraw); 第一档事项仍在待定区一键裁决(撤回后的停住事项 / 返工上限事项)。

靶场 = F90 进程内门替身 + 临时治理根 / 临时 HOME + 测试进程内线程起的看板(F226 Board 构件, 测试 Owner 会话 / 测试端口);
人肉期样本全部自造(F202 连续 BLOCK → F225 部署变化自动重新派审 / F222 返工上限构件, 禁第二份)。
全程不碰真实治理根 / 生产看板 / 真实凭据 / 真门。验收原文经 _show 打到 stdout(RETURN 证据)。

AIPOS-F314 (Phase 5-3): the board under web/ has been removed entirely, so the case that drove the board inbox (second-tier items shown in
the auto-released column, one-click revoke through the board write route stopping the card, tier 1 still decidable) was removed with it.
Kept: the single-reader guard (owner_inbox.revocable_notices against the declaration) and the run-all discovery check. The revoke effect
itself is covered on the CLI side by `lybra inbox decide` (F168 / F201).
"""
from __future__ import annotations

import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tools.aipos_cli import owner_inbox as oi  # noqa: E402

def test_revocable_notices_single_reader_and_discovery():
    """「已自动放行」栏只读 owner_inbox.revocable_notices(判据 = 声明 tiers.tier2.auto_release.revoke_option), 页面不另判;
    新夹具按 test_file_globs 命名被 run-all 自动发现。AIPOS-F314: 看板 readonly_pages 已随 web/ 删除, 只留声明 / 单一读者与发现断言。"""
    from tools.aipos_cli.workspace_config import default_test_contract, is_test_file

    decl = oi.inbox_declaration()
    revoke = oi.auto_release_declaration(decl)["revoke_option"]
    assert revoke in decl["categories"]["auto_released"]["options"]
    sample = {"notices": [{"item_id": "a", "options": [{"key": revoke}]}, {"item_id": "b", "options": [{"key": "renew"}]}]}
    assert [n["item_id"] for n in oi.revocable_notices(sample, decl)] == ["a"]
    assert is_test_file("tests/test_aipos_f228_board_auto_released_revoke.py", default_test_contract())
