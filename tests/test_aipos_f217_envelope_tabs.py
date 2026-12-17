"""AIPOS-F217 — 看板信封页「待签 / 在用 / 历史」三个标签页(声明 fail-closed 单测)。

验收(卡面): ② 分类判定唯一函数单测; ③④⑤ 页面级用例(跳转 URL / 非 Owner / 缺省标签); 声明 fail-closed。
靶场 = 临时目录 / 进程内; 全程不读真实凭据、不碰真实治理根。

AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除 —— ③④⑤ 页面级用例随之移除。
AIPOS-F314 返工 1: ② 的分类函数 envelope_board.envelope_placement / envelope_tabs(看板页专用, 产品零引用)随之删除, 其数据层单测与
states_root 靶场随删; 本文件只剩标签声明(board_envelopes_declaration().tabs)的 fail-closed 单测。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f172_board_envelopes import _show  # noqa: E402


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

