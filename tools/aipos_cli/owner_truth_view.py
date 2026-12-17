"""AIPOS-260: Owner truth summary — record summary-field extractor.

AIPOS-F314 返工 1(看板 web/ 已删): 原 Owner 真相视图(真阶段徽章 / 逐轮时间线 / 跨卡动态流, build_owner_truth_view)唯一调用方是
board_adapter.get_owner_truth_view → 看板只读页, 随看板一并删除(F260 声明与测试已在前轮随看板删除)。本模块只留仍被共享的一件:
_extract_summary_field —— 裁决记录原因摘录(next_resolver)与审计记录 findings 摘录同一函数(唯一实现, 不另判)。

Red lines honoured: 只读已记录文本; 零新依赖(stdlib only)。
"""
from __future__ import annotations


def _extract_summary_field(body: str, labels: tuple[str, ...]) -> str | None:
    """Pull a one-line summary labelled like 'Result summary:' / 'Findings summary:'
    out of a record's markdown body. Returns the trimmed text after the label, or
    None when absent. Only already-recorded text is read."""
    if not body:
        return None
    for raw_line in body.splitlines():
        line = raw_line.strip().lstrip("-").strip()
        for label in labels:
            prefix = label
            if line.lower().startswith(prefix.lower()):
                rest = line[len(prefix):].lstrip(": ").strip()
                if rest:
                    return rest
    return None


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
