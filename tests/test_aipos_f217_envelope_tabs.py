"""AIPOS-F217 — 看板信封页「待签 / 在用 / 历史」三个标签页 + 刷新 + 签发后整页按服务端真相刷新(Owner 10-23)。

验收(卡面):
② 分类判定唯一函数 envelope_board.envelope_placement 单测: 生效 / 将尽 / 将到期 / 额度用尽有接替 / 额度用尽无接替 / 过期 / 被接替 / 停用
   (另: 未到生效时间、一次性信封用尽而同驱动方仍有在用信封);每行恰在一个归属页(在用 / 历史), 待签计数与切分同源。
③ 签发成功后跳转 URL(页面 data-gr-texts.after_sign, 真实 static/envelopes.js 在 node 下跑)→ 服务端横幅 + 高亮行: 续签 / 新签落在用页
   (授权请求落待签页 + 「已定待转达」见 F201 / F180 测试; 收件箱页签后整页刷新见 F180 测试)。
④ 非 Owner 会话三个标签都有标签与刷新, 但无表单无按钮。
⑤ 缺省标签两种情形(待签有内容 = 待签; 否则在用)+ 显式 tab 参数 / 不认识的参数。
另: 刷新链接保留标签 / 测试项目开关 / 语言; 声明 fail-closed。

靶场 = F172 同一靶场(临时 home 根 + 进程内门替身 + 测试进程内看板; 构件从 F172 测试导入, 不另写)。全程不读真实凭据、不碰真实治理根。

AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除 —— ③④⑤ 页面级用例随之移除, 保留 ② 数据层单测与声明 fail-closed。
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f172_board_envelopes import _claims, _iso, _policy, _show  # noqa: E402  — 信封构件(禁第二份)
from test_aipos_f73d_loop_driver import _write  # noqa: E402


# ===========================================================================
# ② 分类判定(唯一函数, 真实推导 envelope_overview)
# ===========================================================================

@pytest.fixture
def states_root(tmp_path: Path) -> Path:
    """一个治理根, 每种展示状态各一封(驱动方各自独立, 除接替 / 一次性信封两组)。"""
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown
    from tools.aipos_cli.clock import utc_now

    root = tmp_path / "gov"
    now, d = utc_now(), timedelta(days=1)
    _policy(root, "pol_t_act_1", who="exec.act", max_tasks=10, active_from=now - 5 * d, expires_at=now + 20 * d)
    _claims(root, "pol_t_act_1", 1)
    # 一次性信封(1/1)用尽, 比同驱动方的在用信封新(不被接替) = 历史, 不待签(驱动方仍有在用信封)
    _policy(root, "pol_t_act_2", who="exec.act", max_tasks=1, active_from=now - d, expires_at=now + 20 * d)
    _claims(root, "pol_t_act_2", 1)
    _policy(root, "pol_t_low_1", who="exec.low", max_tasks=3, active_from=now - 2 * d, expires_at=now + 20 * d)  # 将尽: 剩 2/3
    _claims(root, "pol_t_low_1", 1)
    _policy(root, "pol_t_due_1", who="exec.due", max_tasks=40, active_from=now - 2 * d, expires_at=now + timedelta(hours=5))  # 将到期
    _claims(root, "pol_t_due_1", 1)
    # 接替组: sup_0(生效)与 sup_1(1/1 用尽)都被同驱动方更新的 sup_2 接替
    _policy(root, "pol_t_sup_0", who="exec.sup", max_tasks=20, active_from=now - 6 * d, expires_at=now + 20 * d)
    _policy(root, "pol_t_sup_1", who="exec.sup", max_tasks=1, active_from=now - 4 * d, expires_at=now + 20 * d)
    _claims(root, "pol_t_sup_1", 1)
    _policy(root, "pol_t_sup_2", who="exec.sup", max_tasks=20, active_from=now - d, expires_at=now + 20 * d)
    _policy(root, "pol_t_alone_1", who="exec.alone", max_tasks=2, active_from=now - 3 * d, expires_at=now + 20 * d)  # 用尽无接替
    _claims(root, "pol_t_alone_1", 2)
    _policy(root, "pol_t_old_1", who="exec.old", max_tasks=20, active_from=now - 30 * d, expires_at=now - d)  # 过期
    _policy(root, "pol_t_soon_1", who="exec.soon", max_tasks=20, active_from=now + d, expires_at=now + 20 * d)  # 已签待生效
    _write(root / "5_tasks" / "policies" / "pol_t_off_1.md", build_autonomy_policy_markdown(  # 停用
        policy_id="pol_t_off_1", agent_or_role="exec.off", active_from=_iso(now - 2 * d), expires_at=_iso(now + 20 * d), max_tasks=20,
        owner_approval_ref="fixture-pol_t_off_1", task_selector_task_mode="code", approved_by_owner=False))
    return root


#: policy_id → (展示状态, 归属页, 是否待签)
EXPECTED = {
    "pol_t_act_1": ("active", "current", False),       # 生效
    "pol_t_low_1": ("warn", "current", True),          # 将尽
    "pol_t_due_1": ("warn", "current", True),          # 将到期
    "pol_t_soon_1": ("not_yet_active", "current", False),
    "pol_t_sup_1": ("exhausted", "history", False),    # 额度用尽有接替
    "pol_t_alone_1": ("exhausted", "history", True),   # 额度用尽无接替
    "pol_t_act_2": ("exhausted", "history", False),    # 一次性信封用尽, 同驱动方仍有在用信封
    "pol_t_old_1": ("expired", "history", False),      # 过期
    "pol_t_sup_0": ("superseded", "history", False),   # 被接替
    "pol_t_sup_2": ("active", "current", False),
    "pol_t_off_1": ("inactive", "history", False),     # 停用
}


def test_item2_placement_each_state(states_root: Path):
    from tools.aipos_cli.autonomy_policy import envelope_overview
    from tools.aipos_cli.envelope_board import envelope_placement

    rows = envelope_overview(states_root)["envelopes"]
    got = {}
    for row in rows:
        place = envelope_placement(row, rows)
        got[row["policy_id"]] = (row["status"], place["tab"], place["pending"])
        _show(f"[②·判定] {row['policy_id']}: who={row['agent_or_role']} status={row['status']} used={row['used']}/{row['max_tasks']} "
              f"superseded_by={row['superseded_by']} why={row['why']} → tab={place['tab']} pending={place['pending']}")
    assert got == EXPECTED
    whys = {r["policy_id"]: r["why"] for r in rows}
    assert "剩余 2/3" in whys["pol_t_low_1"] and "到期" in whys["pol_t_due_1"], "将尽 / 将到期是同一展示状态 warn 的两种原因"


def test_item2_tabs_split_each_row_exactly_one_home_and_counts(states_root: Path):
    from tools.aipos_cli.autonomy_policy import envelope_overview
    from tools.aipos_cli.envelope_board import envelope_tabs

    ov = envelope_overview(states_root)
    view = {"projects": [{"project": "t", "envelopes": ov["envelopes"], "drivers": ov["drivers"]}]}
    split = envelope_tabs(view)
    parts = split["projects"]["t"]
    ids = lambda tab: sorted(r["policy_id"] for r in parts[tab])  # noqa: E731
    _show(f"[②·切分] pending={ids('pending')} current={ids('current')} history={ids('history')} counts={split['counts']}")
    assert sorted(ids("current") + ids("history")) == sorted(EXPECTED) and not set(ids("current")) & set(ids("history"))
    assert ids("pending") == sorted(pid for pid, (_s, _t, p) in EXPECTED.items() if p)
    assert split["counts"] == {"pending": 3, "current": 5, "history": 6}


def test_tabs_declaration_fail_closed(monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli import envelope_board
    from tools.schema_loader import SchemaLoadError

    good = envelope_board.board_envelopes_declaration()["tabs"]
    statuses = set(good["in_use_statuses"]) | {"exhausted", "expired", "superseded", "inactive", "invalid", "missing"}
    envelope_board._check_tabs(good, statuses)
    assert set(good["texts"]["zh"]) == set(good["texts"]["en"])
    bad_cases = {"缺键": {k: v for k, v in good.items() if k != "after_sign"},
                 "未知状态": {**good, "in_use_statuses": ["active", "nonsense"]},
                 "续签状态不在在用": {**good, "renew_statuses": ["expired"]},
                 "after_sign 指向未知标签": {**good, "after_sign": {**good["after_sign"], "renew": "elsewhere"}},
                 "缺一种语言": {**good, "texts": {"zh": good["texts"]["zh"]}},
                 "缺文案键": {**good, "texts": {**good["texts"], "en": {k: v for k, v in good["texts"]["en"].items() if k != "refresh"}}}}
    for name, bad in bad_cases.items():
        with pytest.raises(SchemaLoadError):
            envelope_board._check_tabs(bad, statuses)
        _show(f"[声明·fail-closed] {name} → SchemaLoadError")


# ===========================================================================
# ③④⑤ 看板信封页(标签 / 刷新 / 非 Owner / 签发后整页刷新 / 真实页脚本)—— AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除,
# 页面级用例随之移除; 保留 ② 分类判定唯一函数 envelope_board.envelope_placement / envelope_tabs 与声明 fail-closed 的数据层单测
# (`lybra overview` 的信封区读同一推导)。
# ===========================================================================
