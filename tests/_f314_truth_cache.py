"""AIPOS-F314 返工 1 — 进程内真值缓存(task_loader.truth_cached 数据层)的**测试侧**开关与计数器。

产品侧 ``enable_truth_cache`` / ``truth_cache_stats`` 唯一调用方是已退役的看板 server(随 web/ 删除), 两个零产品引用的开关已删;
数据层(truth_cached / _TruthTracker / _TRUTH_STATE / _TRUTH_ENTRIES)仍在, 但生产中再无进程开启(``_TRUTH_STATE["enabled"]`` 恒 False =
每次照算)。tests/test_aipos_f245_* 与 tests/test_aipos_f249_* 继续验证该数据层语义时用本模块复刻原开关(只读产品私有名, 不改产品)。
"""
from __future__ import annotations

from tools.aipos_cli import task_loader


def enable_truth_cache(enabled: bool = True) -> None:
    """复刻原产品开关: 开 = 装一次 os.stat / audit / clock 钩子并置 enabled; 关 = 清已存结果与计数(后台刷新器已随 F249 件② 删除)。"""
    if enabled:
        task_loader._install_truth_hooks()
    with task_loader._TRUTH_LOCK:
        task_loader._TRUTH_STATE["enabled"] = bool(enabled)
        if not enabled:
            task_loader._TRUTH_ENTRIES.clear()
            task_loader._reset_truth_stats()


def truth_cache_stats() -> dict:
    """复刻原产品计数器(hits / misses / stored / not stored / last reason / waited / last_minute_cap / entries / enabled)。"""
    with task_loader._TRUTH_LOCK:
        return {**task_loader._TRUTH_STATS, "entries": len(task_loader._TRUTH_ENTRIES),
                "enabled": bool(task_loader._TRUTH_STATE["enabled"])}
