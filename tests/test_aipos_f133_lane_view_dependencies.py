"""AIPOS-F133 — lane 单源与按 lane 视图 + 依赖满足判据单源并用于「取下一张」。

靶场 = 临时治理根(自造人肉期样本: 项目 hcdfx, 两仓 web/api 各一 lane; 另单仓根)。禁真门/真治理根/真工位/真 pi。
复用 F78C 靶场骨架(_gov_skeleton / _product_repo)与 F78 卡片构造(_card), 禁第二份靶场。

件① lane 键唯一派生 machine_zone.card_lane_key(解析走 workspace_config.resolve_card_repo → repos.items 仓名; 单仓 = 仓路径)
件② 四命令(lybra next 项目扫描 / brief / loop status / needs-owner)同一 --lane 参数(verbs.schema lane_view)与同一过滤函数
    machine_zone.filter_rows_by_lane; 不带 --lane 时 brief 与 needs-owner 按 lane 分组(group_rows_by_lane)
件③ 依赖满足单源 task_complexity.unmet_dependencies(返回空 = 全部依赖满足, 只读门生记录; AIPOS-F216 删零调用包装 dependencies_satisfied): 门 claim(queue_mutation)、
    validator(dependency_gate 级别)、推导核 pending→claim、scan_project_view「下一张可推进卡」共用
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import _fm, _write  # noqa: E402  — 靶场/替身唯一来源
from test_aipos_f78_engine_agnostic import DRIVER, EXEC, _card  # noqa: E402
from test_aipos_f78c_card_repo import _gov_skeleton, _product_repo  # noqa: E402
from tools.aipos_cli import machine_zone as mz  # noqa: E402
from tools.aipos_cli.task_complexity import unmet_dependencies  # noqa: E402

PROJECT = "hcdfx"  # 人肉期样本项目(非 lybra; 禁写死项目 ID 的反证)


def _show(line: str) -> None:
    sys.__stdout__.write(line + "\n")
    sys.__stdout__.flush()


def _cli(argv: list[str]) -> tuple[int, str, str]:
    from tools.aipos_cli.aipos_cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return int(rc or 0), out.getvalue(), err.getvalue()


def _hcard(gov: Path, task_id: str, queue: str, *, lane_repo: str | None = None, **extra) -> Path:
    meta = {"project": PROJECT, **extra}
    if lane_repo is not None:
        meta["lane"] = json.dumps({"repo": lane_repo, "paths": ["src/"], "roles": ["executor"]})
    return _card(gov, task_id, queue, extra=meta)


def _closure(gov: Path, task_id: str) -> Path:
    """被依赖卡的门生结案记录(文件名前缀 = 声明 record_file_prefix("closures"))。"""
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix

    path = record_dir(gov, "closures", task_id) / f"{record_file_prefix('closures')}_{task_id}_20261008_000000_{DRIVER}.md"
    _write(path, _fm({"record_type": "closure_record", "task_id": task_id, "closed_at": "2026-10-08T00:00:00Z"}))
    return path


def _verdict(gov: Path, task_id: str, verdict: str, *, gate_born: bool = True) -> Path:
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix

    meta = {"task_id": task_id, "reviewed_task_id": task_id, "verdict": verdict}
    if gate_born:
        meta.update({"record_type": "audit_verdict", "verdict_id": f"verdict_{task_id}_{verdict}", "verdict_at": "2026-10-08T00:00:00Z"})
    path = record_dir(gov, "audit_verdicts", task_id) / f"{record_file_prefix('audit_verdicts')}_{task_id}_{verdict}_{len(verdict)}.md"
    _write(path, _fm(meta))
    return path


@pytest.fixture
def dual(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Path]]:
    """两 lane(两仓)人肉期样本: repos={web, api}, default=web; 卡分布 web×2 / api×2 / 缺 lane.repo(=default web)/ 未声明仓。"""
    gov = _gov_skeleton(tmp_path / "gov-hcdfx", monkeypatch)
    for sub in ("stage_archive", "governance/decision_log"):  # lybra brief 的最小治理档骨架(F67 夹具同形)
        (gov / sub).mkdir(parents=True)
    repos = {"web": _product_repo(tmp_path / "repo-web"), "api": _product_repo(tmp_path / "repo-api")}
    _write(gov / "project.json", json.dumps({"project": PROJECT, "config_version": 1,
                                             "repos": {"default": "web", "items": {k: str(v) for k, v in repos.items()}}}))
    _hcard(gov, "HCD-W1", "pending", lane_repo="web", priority="medium")
    _hcard(gov, "HCD-W2", "pending", lane_repo="web", priority="critical", needs_owner=True)
    _hcard(gov, "HCD-A1", "pending", lane_repo="api", priority="high")
    _hcard(gov, "HCD-A2", "blocked", lane_repo="api", priority="low", needs_owner=True,
           blocked_by=DRIVER, blocked_at="2026-10-08T00:00:00Z", block_reason="fx")
    _hcard(gov, "HCD-D1", "pending", priority="low")  # 缺 lane.repo → repos.default(web)
    _hcard(gov, "HCD-X1", "pending", lane_repo="ghost", priority="high", needs_owner=True)  # 未声明仓 → lane 不可解析
    return gov, repos


# ===========================================================================
# 件① lane 键唯一派生
# ===========================================================================

def test_item1_card_lane_key_single_derivation(dual, tmp_path, monkeypatch):
    from tools.aipos_cli.frontmatter import require_frontmatter
    from tools.aipos_cli.task_loader import find_task_card

    gov, repos = dual
    keys = {}
    for tid in ("HCD-W1", "HCD-A1", "HCD-D1", "HCD-X1"):
        fm, _ = require_frontmatter(find_task_card(gov, tid)[0])
        keys[tid] = mz.lane_of_card(fm, gov)
    _show("件① lane_of_card: " + json.dumps(keys, ensure_ascii=False))
    assert keys["HCD-W1"] == {"lane": "web", "lane_error": None}
    assert keys["HCD-A1"] == {"lane": "api", "lane_error": None}
    assert keys["HCD-D1"] == {"lane": "web", "lane_error": None}  # 缺 lane.repo = repos.default
    unresolved = mz.lane_view_declaration()["unresolved_lane"]
    assert keys["HCD-X1"]["lane"] == unresolved and keys["HCD-X1"]["lane_error"].startswith("LANE_REPO_UNDECLARED")
    # 仓名与绝对路径两种 --lane 写法归一到同一 lane 键; 未声明 lane = 拒(点名可选值)
    assert mz.resolve_lane_filter(gov, "api") == ["api"] == mz.resolve_lane_filter(gov, str(repos["api"]))  # F139: 规范键列表
    with pytest.raises(mz.LaneFilterInvalid) as exc:
        mz.resolve_lane_filter(gov, "ghost")
    _show(f"件① --lane ghost: {exc.value}")
    assert "['web', 'api']" in str(exc.value)

    # 单仓项目(无 repos 段): 唯一 lane = code_repo 路径
    single = _gov_skeleton(tmp_path / "gov-single", monkeypatch)
    repo = _product_repo(tmp_path / "repo-single")
    _write(single / "project.json", json.dumps({"project": PROJECT, "code_repo": str(repo), "config_version": 1}))
    assert mz.card_lane_key({"task_id": "S-1"}, single) == str(repo) == mz.resolve_lane_filter(single, str(repo))[0]


# ===========================================================================
# 件② 四命令 --lane 过滤 + 分组(原文)
# ===========================================================================

def test_item2_next_scan_lane_filter(dual):
    gov, _ = dual
    rc, out, err = _cli(["next", "--workspace-root", str(gov), "--lane", "api"])
    _show("件② lybra next --lane api:\n" + out)
    assert rc == 0, err
    listed, aside = out.split("未归 lane", 1)  # AIPOS-F141 件②: 不可解析 lane 不混入, 末尾单独一组(计数 + 卡号)
    assert "HCD-A1" in listed and "HCD-A2" in listed and "HCD-X1" not in listed and aside.startswith(" 1 张") and "HCD-X1" in aside
    assert "HCD-W1" not in out and "HCD-W2" not in out and "HCD-D1" not in out
    rc, out_all, _ = _cli(["next", "--workspace-root", str(gov), "--json"])
    rows = json.loads(out_all)
    assert {r["task_id"]: r["lane"] for r in rows} == {
        "HCD-W2": "web", "HCD-A1": "api", "HCD-W1": "web", "HCD-D1": "web",
        "HCD-X1": mz.lane_view_declaration()["unresolved_lane"], "HCD-A2": "api"}
    rc, _, err = _cli(["next", "--workspace-root", str(gov), "--lane", "ghost"])
    assert rc == mz.lane_view_declaration()["invalid_lane_exit_code"] and "可选" in err


def test_item2_brief_groups_by_lane_and_filters(dual):
    gov, _ = dual
    rc, out, err = _cli(["brief", "--workspace-root", str(gov)])
    assert "【3. 当前在跑什么】" in out, (rc, out, err)
    section = out.split("【3. 当前在跑什么】", 1)[1].split("【4.", 1)[0]
    _show("件② lybra brief(无 --lane, 按 lane 分组)【3】:" + section)
    assert rc == 0, err
    assert "- web: pending=3 claimed=0 completed=0 blocked=0 withdrawn=0" in section
    assert "- api: pending=1 claimed=0 completed=0 blocked=1 withdrawn=0" in section
    assert f"- {mz.lane_view_declaration()['unresolved_lane']}: pending=1" in section
    assert "lane 不可解析: HCD-X1: LANE_REPO_UNDECLARED" in section
    rc, out, err = _cli(["brief", "--workspace-root", str(gov), "--lane", "api", "--json"])
    queue = json.loads(out)["queue"]
    _show("件② lybra brief --lane api --json queue: " + json.dumps({k: queue[k] for k in ("pending", "blocked", "lane_filter")}
                                                                   | {"lanes": list(queue["lanes"])}, ensure_ascii=False))
    assert rc == 0, err
    # AIPOS-F141 件②: 只计 api; 不可解析 lane 的卡不混入, 单独成「未归 lane」组
    assert queue["lane_filter"] == ["api"] and queue["pending"] == 1 and queue["blocked"] == 1
    assert list(queue["lanes"]) == ["api"] and [u["task_id"] for u in queue["unresolved_lane"]] == ["HCD-X1"]


def test_item2_needs_owner_groups_by_lane_and_filters(dual):
    gov, _ = dual
    rc, out, err = _cli(["--workspace-root", str(gov), "needs-owner"])
    _show("件② lybra needs-owner(无 --lane, 按 lane 分组):\n" + out)
    assert rc == 0, err
    unresolved = mz.lane_view_declaration()["unresolved_lane"]
    assert out.index("== lane web") < out.index("HCD-W2") < out.index("== lane api") < out.index("HCD-A2") \
        < out.index(f"== lane {unresolved}") < out.index("HCD-X1")
    rc, out, err = _cli(["--workspace-root", str(gov), "needs-owner", "--lane", "web"])
    _show("件② lybra needs-owner --lane web:\n" + out)
    listed = out.split("未归 lane", 1)[0]  # AIPOS-F141 件②: 不可解析 lane 不混入, 末尾单独计数
    assert rc == 0 and "HCD-W2" in listed and "HCD-X1" not in listed and "HCD-A2" not in out and "== lane" not in out
    assert "未归 lane 1 张" in out and "HCD-X1" in out.split("未归 lane", 1)[1]
    rc, out, err = _cli(["--workspace-root", str(gov), "needs-owner", "--json"])
    payload = json.loads(out)
    assert {k: sorted(v) for k, v in payload["lanes"].items()} == {"web": ["HCD-W2"], "api": ["HCD-A2"], unresolved: ["HCD-X1"]}


def test_item2_loop_status_lane_filter(dual):
    from tools.aipos_cli.loop_driver import load_loop_contract
    from tools.aipos_cli.loop_run_record import LoopRunRecorder

    gov, _ = dual
    recorders = [LoopRunRecorder(gov, tid, driver=DRIVER, contract=load_loop_contract(), warn=lambda _m: None)
                 for tid in ("HCD-W1", "HCD-A1")]
    try:
        rc, out, err = _cli(["loop", "status", "--workspace-root", str(gov), "--lane", "api"])
        _show("件② lybra loop status --lane api:\n" + out)
        assert rc == 0, err
        assert "卡 HCD-A1  lane api" in out and "HCD-W1" not in out
        rc, out, err = _cli(["loop", "status", "--workspace-root", str(gov), "--json"])
        runs = json.loads(out)["runs"]
        assert sorted((r["task_id"], r["lane"]) for r in runs) == [("HCD-A1", "api"), ("HCD-W1", "web")]
        rc, _, err = _cli(["loop", "status", "--workspace-root", str(gov), "--lane", "ghost"])
        assert rc == mz.lane_view_declaration()["invalid_lane_exit_code"] and "可选" in err
    finally:
        for rec in recorders:
            rec.close_log()


def test_item2_lane_flag_declared_once_in_verbs_schema():
    from tools.schema_loader import load_schema

    decl = load_schema("verbs")["lane_view"]
    assert decl["commands"] == ["lybra next", "lybra brief", "lybra loop status", "lybra needs-owner"]
    assert load_schema("verbs")["verbs"]["lybra_loop_status"]["parameters"]["properties"]["lane"]["type"] == "array"  # F139: --lane 可重复(仓集合)
    src = (REPO_ROOT / "tools/aipos_cli/aipos_cli.py").read_text(encoding="utf-8")
    assert src.count("add_lane_argument(") == 4 and '"--lane"' not in src  # 四处同一声明投影, 不手写旗标


# ===========================================================================
# 件③ 依赖满足单源: A 依赖 B, B 未结案 → A 不可认领且不在「下一张」; B 结案 → A 成为下一张(原文)
# ===========================================================================

def test_item3_dependency_blocks_claim_and_next_until_closure(dual):
    from tools.aipos_cli.agent_profiles import load_agent_profiles
    from tools.aipos_cli.next_resolver import derive_next_step, pick_next_card, scan_project_view
    from tools.aipos_cli.queue_mutation import mutate_queue_task

    gov, _ = dual
    # A(critical, 依赖 B) 优先级高于 lane api 里其余 pending 卡; B 已在 claimed(在途, 未结案)
    _hcard(gov, "HCD-A9", "pending", lane_repo="api", priority="critical", depends_on=["HCD-B9"], task_mode="docs")
    _hcard(gov, "HCD-B9", "claimed", lane_repo="api", priority="medium", task_mode="docs",
           claim_id="claim_HCD-B9_20261008_000000_x", claimed_by=EXEC, claimed_at="2026-10-08T00:00:00Z",
           active_session_id="session_HCD-B9_20261008_000000_x")
    fm_a = {"task_id": "HCD-A9", "depends_on": ["HCD-B9"]}
    assert unmet_dependencies(fm_a, gov)

    step = derive_next_step("HCD-A9", gov)
    _show("件③ B 未结案 next --task-id A: " + json.dumps({k: step.get(k) for k in ("derivable", "current_state", "missing_records",
                                                                                   "action")}, ensure_ascii=False))
    assert step["derivable"] is False and step["action"]["type"] == "dependencies_unmet"
    claim = mutate_queue_task(gov, "claim", task_id="HCD-A9", actor=EXEC, dry_run=False,
                              profiles=load_agent_profiles(gov), with_records=True)
    _show("件③ B 未结案 门 claim A: " + json.dumps({k: claim.get(k) for k in ("verdict", "wrote", "error_code", "blocking_reasons")},
                                                 ensure_ascii=False))
    assert claim.get("wrote") is not True and claim["error_code"] == "DEPENDENCY_UNMET"
    assert any(r.startswith("DEPENDENCY_UNMET: 依赖 HCD-B9 未满足 closure") for r in claim["blocking_reasons"])
    assert (gov / "5_tasks" / "queue" / "pending" / "hcd-a9.md").is_file()
    rows = scan_project_view(gov, lane="api")["rows"]
    nxt = pick_next_card(rows)
    _show(f"件③ B 未结案 下一张(lane api): {nxt and nxt['task_id']}")
    assert nxt is not None and nxt["task_id"] == "HCD-A1"  # A 依赖未满足不入选, 取 lane 内可推导最高优先级
    rc, out, _ = _cli(["next", "--workspace-root", str(gov), "--lane", "api"])
    _show("件③ B 未结案 lybra next --lane api(首行):\n" + "\n".join(out.splitlines()[:5]))
    head = next(line for line in out.splitlines() if line.startswith("下一张可推进卡"))  # AIPOS-F353: 扫描之前先列未处理交接
    assert head.startswith("下一张可推进卡: HCD-A1 lane=api priority=high")

    # B 结案(门生结案记录落盘)→ A 依赖满足: 可认领 + 成为下一张(critical 高于 A1 high)
    _closure(gov, "HCD-B9")
    assert not unmet_dependencies(fm_a, gov)
    rows = scan_project_view(gov, lane="api")["rows"]
    assert rows[0]["task_id"] == "HCD-A9" and rows[0]["next_card"] is True
    rc, out, _ = _cli(["next", "--workspace-root", str(gov), "--lane", "api"])
    _show("件③ B 结案后 lybra next --lane api(首行):\n" + "\n".join(out.splitlines()[:5]))
    head = next(line for line in out.splitlines() if line.startswith("下一张可推进卡"))  # AIPOS-F353: 扫描之前先列未处理交接
    assert head.startswith("下一张可推进卡: HCD-A9 lane=api priority=critical")
    claim = mutate_queue_task(gov, "claim", task_id="HCD-A9", actor=EXEC, dry_run=False,
                              profiles=load_agent_profiles(gov), with_records=True)
    _show("件③ B 结案后 门 claim A: " + json.dumps({k: claim.get(k) for k in ("verdict", "wrote", "blocking_reasons")}, ensure_ascii=False))
    assert claim.get("wrote") is True and (gov / "5_tasks" / "queue" / "claimed" / "hcd-a9.md").is_file()


def test_item3_all_vs_any_semantics_and_records_only(dual):
    """全部/任一对照: 两依赖只一个 PASS = 不满足(原 audit_pass 任一 PASS 即放行); 卡面自报 PASS 不算(原无记录退回自报)。"""
    from tools.aipos_cli.task_complexity import validate_task_complexity

    gov, _ = dual
    fm = {"task_id": "HCD-C1", "task_class": "complex", "planner_agent": DRIVER, "reviewer": "r.x.y", "audit_by": "a.x.y",
          "assigned_to": EXEC, "depends_on": ["HCD-P1", "HCD-P2"], "dependency_condition": "audit_pass",
          "dependency_audit_status": "PASS"}  # 卡面自报 PASS: 不再采信
    _verdict(gov, "HCD-P1", "PASS")
    one_pass = validate_task_complexity(fm, enforce_dependency_gate=True, governance_root=gov)["blocking_reasons"]
    _show("件③ 两依赖一个 PASS(新=全部): " + json.dumps(one_pass, ensure_ascii=False))
    assert len(one_pass) == 1 and one_pass[0].startswith("DEPENDENCY_UNMET: 依赖 HCD-P2 未满足 audit_pass")
    _verdict(gov, "HCD-P2", "PASS", gate_born=False)  # 手写裁决不算门生
    assert validate_task_complexity(fm, enforce_dependency_gate=True, governance_root=gov)["blocking_reasons"] == one_pass
    _verdict(gov, "HCD-P2", "FAIL")
    assert unmet_dependencies(fm, gov)
    _verdict(gov, "HCD-P2", "PASS")
    assert validate_task_complexity(fm, enforce_dependency_gate=True, governance_root=gov)["blocking_reasons"] == []
    # 无治理根 = 读不到记录 = 拒(fail-closed), 不退回卡面自报
    no_root = validate_task_complexity(fm, enforce_dependency_gate=True)["blocking_reasons"]
    assert no_root and no_root[0].startswith("DEPENDENCY_UNVERIFIABLE")
    # 条件值域读声明; 缺 dependency_condition = 声明缺省(closure)
    assert unmet_dependencies({"depends_on": ["HCD-P1"]}, gov)[0].startswith("DEPENDENCY_UNMET: 依赖 HCD-P1 未满足 closure")
    bad = unmet_dependencies({"depends_on": ["HCD-P1"], "dependency_condition": "owner_approved"}, gov)
    assert bad[0].startswith("DEPENDENCY_CONDITION_INVALID")
    # 无依赖 = 满足
    assert not unmet_dependencies({"task_id": "Z"}, gov) and not unmet_dependencies({"task_id": "Z"}, None)


def test_item3_withdraw_not_gated_by_dependencies(dual):
    from tools.aipos_cli.agent_profiles import load_agent_profiles
    from tools.aipos_cli.queue_mutation import mutate_queue_task

    gov, _ = dual
    _hcard(gov, "HCD-A8", "pending", lane_repo="api", depends_on=["HCD-NOPE"], task_mode="docs")
    res = mutate_queue_task(gov, "withdraw", task_id="HCD-A8", actor=DRIVER, reason="fx", dry_run=True,
                            profiles=load_agent_profiles(gov))
    assert not [r for r in res["blocking_reasons"] if "DEPENDENCY" in r], res["blocking_reasons"]
