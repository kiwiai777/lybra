"""AIPOS-F180 — 授权交互重做: 顾问的授权请求带结构化建议 → 收件箱与看板显示人话请求卡 →「按建议签发」(人话确认 → 成功卡片 + 返回)。

件① 请求带建议: no_envelope / envelope_renew 类收件箱项自动带建议(驱动方 / 卡面模式 / 卡面仓 / 同驱动方上一信封额度 / 项目缺省到期 / 卡标题),
    顾问 `lybra loop note --grant-*` 逐字段覆盖; CLI `owner inbox` 一行人话。
件② 看板人话请求卡: 收件箱页与信封页顶部「待授权请求」, 每张一句人话 + 按建议签发 / 修改后签发 / 不批准(告诉顾问)。
件③ 签发流程人话化: 复用 F172 唯一写路由(mode=new, 参数 = 建议)与安全框架; 确认只显示人话摘要, 成功卡片带返回链接, 失败给人话原因 +
    下一步, 技术详情默认折叠; 签发成功后对应收件箱项自动消失(信封生效即不再 no_envelope)。

靶场 = 临时 HOME + 临时 home 根(git 仓 + 临时远端裸仓; 项目名带连字符)+ 靶场 Owner 凭据(假 token, 仓外)+ 进程内门替身(F158 InProcessGate,
门侧真实写入实现)+ 测试进程内线程起的看板(测试客户端 urllib)+ node 跑真实 static/envelopes.js(最小 DOM 替身, 喂测试客户端拿到的真实应答)。
全程不读真实凭据、不碰真实治理根、不对真实门写。设 F180_SNAPSHOT_DIR 时把签发各步的静态 HTML 快照写到该目录(给 Owner 预览; 缺省不写)。

AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除 —— 件②③ 看板页面 / 写路由 / 真实前端脚本用例随之移除, 保留件① 收件箱数据层(CLI 原文)。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import _fm, _write, init_governance_repo  # noqa: E402  — single source of rig helpers

# 靶场项目名(带连字符 = 从人肉期接入的项目形; 非真实项目)
P = "f180-lane"
OWNER = "owner"
# LANE-HW1 的驱动顾问: 上一信封是 code 模式, 卡要 docs(10-16 实撞形)
DRIVER = f"advisor.{P}.h1"
# LANE-UI2 的驱动顾问: 信封额度用尽 = envelope_renew
DRIVER2 = f"advisor.{P}.h2"
FIXTURE_TOKEN = "fixture-owner-token-f180-do-not-leak"
HW1_TITLE = "厂商资料准备"


def _show(text: str) -> None:
    print(text, flush=True)


def _git(repo: Path, *argv: str) -> str:
    return subprocess.run(["git", "-c", "core.quotepath=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv],
                          cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def _cli(*argv: str) -> tuple[int, str]:
    from tools.aipos_cli.aipos_cli import main

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            rc = main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc or 0), out.getvalue()


def _tree_digest(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and ".git" not in p.relative_to(root).parts}


def _iso(dt) -> str:
    from tools.aipos_cli.clock import iso_z

    return iso_z(dt)


def _card(gov: Path, task_id: str, *, task_mode: str, title: str, lane: dict | None = None) -> None:
    meta = {"task_id": task_id, "title": title, "project": P, "task_mode": task_mode, "assigned_to": f"exec.{P}.h1",
            "agent_instance": f"exec.{P}.h1", "status": "claimed", "audit": "required", "audit_by": f"audit.{P}.h1",
            "output_target": "docs/", "priority": "high", "created_by": DRIVER, "needs_owner": False, "context_bundle": "t",
            "artifact_policy": "formal_write"}
    if lane:
        meta["lane"] = json.dumps(lane)
    _write(gov / "5_tasks" / "queue" / "claimed" / f"{task_id.lower()}.md", _fm(meta, f"# {task_id}\n\n## Goal\n夹具卡。\n"))


def _policy(gov: Path, pid: str, *, who: str, max_tasks: int, task_mode: str, active_from, expires_at) -> None:
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    _write(gov / "5_tasks" / "policies" / f"{pid}.md", build_autonomy_policy_markdown(
        policy_id=pid, agent_or_role=who, active_from=_iso(active_from), expires_at=_iso(expires_at), max_tasks=max_tasks,
        owner_approval_ref=f"fixture-{pid}", task_selector_task_mode=task_mode))


def _claims(gov: Path, pid: str, n: int) -> None:
    for i in range(n):
        _write(gov / "5_tasks" / "records" / "claims" / f"T-{pid}-{i}" / "claim.md",
               f"---\nrecord_type: claim_record\nautonomy_mode: PreAuthorized\nowner_policy_ref: {pid}\n---\n")


def _ended_run(gov: Path, task_id: str, driver: str, *, reason: str, message: str) -> str:
    """loop 自身的记录器落一份已结束运行(真实运行记录形)。"""
    from tools.aipos_cli.loop_driver import load_loop_contract
    from tools.aipos_cli.loop_run_record import LoopRunRecorder

    rec = LoopRunRecorder(gov, task_id, driver=driver, contract=load_loop_contract(), warn=_show)
    rec.end(outcome="no_envelope", exit_code=5, reason=reason, message=message)
    return rec.run_id


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from tools.aipos_cli.clock import utc_now

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT",
                "LYBRA_WORKSPACE_ROOT", "LYBRA_DRIVER_INSTANCE"):
        monkeypatch.delenv(var, raising=False)
    hroot = home / "lybra-home"
    rc, out = _cli("project", "new", P, "--home-root", str(hroot), "--actor", OWNER)
    assert rc == 0, out
    gov = hroot / P
    repos = {}
    for name in ("web-x", "contracts-x"):
        repos[name] = tmp_path / "repos" / name
        repos[name].mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repos[name]), check=True)
    pj = json.loads((gov / "project.json").read_text(encoding="utf-8"))
    pj.pop("code_repo", None)
    pj["repos"] = {"default": "web-x", "items": {k: str(v) for k, v in repos.items()}}
    (gov / "project.json").write_text(json.dumps(pj, ensure_ascii=False, indent=2), encoding="utf-8")
    now = utc_now()
    d = timedelta(days=1)
    # LANE-HW1: docs 卡, 驱动顾问只有 code 信封(40 次, 仍有效)= 无覆盖本卡的信封 → no_envelope
    _card(gov, "LANE-HW1", task_mode="docs", title=HW1_TITLE, lane={"repo": "contracts-x", "paths": ["docs/"], "roles": ["executor"]})
    _policy(gov, "pol_f180_lane_loop_3", who=DRIVER, max_tasks=40, task_mode="code", active_from=now - d, expires_at=now + 6 * d)
    _ended_run(gov, "LANE-HW1", DRIVER, reason="no_envelope", message="无有效 autonomy 信封, 拒绝裸跑。")
    # LANE-UI2: code 卡(未写 lane.repo = 缺省仓), 驱动顾问信封额度用尽 → envelope_renew
    _card(gov, "LANE-UI2", task_mode="code", title="界面第二轮")
    _policy(gov, "pol_f180_side_1", who=DRIVER2, max_tasks=2, task_mode="code", active_from=now - 2 * d, expires_at=now + 9 * d)
    _claims(gov, "pol_f180_side_1", 2)
    _ended_run(gov, "LANE-UI2", DRIVER2, reason="envelope_exhausted", message="信封 pol_f180_side_1 额度已用尽")
    remote = init_governance_repo(hroot)
    conn = tmp_path / "owner-vault" / "connection.json"
    _write(conn, json.dumps({"mcp": {"rpc_url": "http://127.0.0.1:9/mcp"},
                             "tokens": [{"role": "owner", "token": FIXTURE_TOKEN, "scopes": ["owner_confirm"], "token_ref": "owner-fixture"}]}))
    return {"home": hroot, "gov": gov, "remote": remote, "conn": conn, "tmp": tmp_path, "now": now}


@pytest.fixture
def frozen_clock(rig, monkeypatch: pytest.MonkeyPatch):
    """AIPOS-F189 件①(gap #166): 授权建议到期 = 当前时刻 + 天数(秒精度, suggest_grant 取产品唯一时钟入口 clock.utc_now);
    同一测试里 CLI json / CLI 人话行 / 看板页各自推导再逐字比较, 跨秒(人话行按日: 跨零点)边界会偶发不一致。
    冻结该入口于夹具时刻 rig["now"](同取自该入口), 不另造时间源。只给只读断言的测试用: 写盘测试的记录名同取该入口, 冻结会同秒撞名。"""
    import tools.aipos_cli.clock as clock

    monkeypatch.setattr(clock, "utc_now", lambda: rig["now"])
    return rig["now"]


def _inbox(rig, *extra: str) -> tuple[int, str]:
    return _cli("owner", "inbox", "--home-root", str(rig["home"]), *extra)


def _inbox_json(rig) -> dict:
    rc, out = _inbox(rig, "--json")
    assert rc in (0, 4), out
    return json.loads(out)


def _item(data: dict, task_id: str) -> dict | None:
    return next((i for i in data["items"] if i.get("task_id") == task_id and i["category"] == "loop_owner_needed"), None)




# ===========================================================================
# 件① 请求带建议(临时 home)
# ===========================================================================

def test_item1_inbox_auto_suggestion_cli_line(rig, frozen_clock):
    rc, text = _inbox(rig)
    _show(f"---- 件① lybra owner inbox 原文 exit {rc} ----\n{text}")
    assert rc == 0, text
    data = _inbox_json(rig)
    hw1, ui2 = _item(data, "LANE-HW1"), _item(data, "LANE-UI2")
    assert hw1 and ui2
    g = hw1["grant"]
    _show("[件①·LANE-HW1 自动建议] " + json.dumps(g, ensure_ascii=False, sort_keys=True))
    assert g["agent_or_role"] == DRIVER and g["task_mode"] == "docs" and g["lane_repos"] == ["contracts-x"]
    # AIPOS-F192: 额度 = 业务卡张数(本卡所需 1 张), 不再照抄同驱动方上一信封的 40
    assert g["max_tasks"] == 1 and g["sources"]["max_tasks"] == "card_need" and g["previous_policy_id"] == "pol_f180_lane_loop_3"
    assert g["quota_basis"] == "本卡 LANE-HW1 是一张新业务卡, 需 1 张"
    assert g["policy_id"] == "pol_f180_lane_loop_4", "F166 next_policy_id: 同驱动方同前缀最大序号 +1"
    assert g["reason"] == HW1_TITLE and g["sources"]["reason"] == "card" and g["sources"]["lane_repos"] == "card"
    assert g["expires_at"][:10] == _iso(rig["now"] + timedelta(days=7))[:10] and g["sources"]["expires_at"] == "project_default"
    u = ui2["grant"]
    _show("[件①·LANE-UI2 自动建议(envelope_renew)] " + json.dumps(u, ensure_ascii=False, sort_keys=True))
    assert ui2["facts"]["reason"] == "envelope_renew" and u["agent_or_role"] == DRIVER2 and u["task_mode"] == "code"
    assert u["lane_repos"] == ["web-x"] and u["sources"]["lane_repos"] == "derived", "未写 lane.repo = project.json 里指向卡所在仓的仓名"
    assert u["max_tasks"] == 1 and u["sources"]["max_tasks"] == "card_need" and u["policy_id"] == "pol_f180_side_2"  # AIPOS-F192: 原 2
    line = next(ln for ln in text.splitlines() if "授权请求:" in ln and "LANE-HW1" in ln)
    _show(f"[件①·CLI 人话行原文] {line.strip()}")
    # AIPOS-F211 件③(F208 P1-5): 项目未声明 execution 时卡面无 harness = loop 按 card_harness 缺省(default_by_task_mode)拉 pi, 收件箱同读
    # (原收件箱按「卡面 harness 是否 pi」= 不含 pi, 与 loop 两口径); 本卡 audit: required 的审计阶段亦拉 pi
    assert g["launch_harnesses"] == ["pi"] and g["sources"]["launch_harnesses"] == "card_execution"
    assert line.strip() == (f"授权请求: {DRIVER} 请求为 LANE-HW1({HW1_TITLE})开一个只写文档的授权, 仅 contracts-x, 允许 loop 拉起 pi 工位, 1 张业务卡(每张含其审计与返工), "
                            f"到 {g['expires_at'][:10]}。理由: {HW1_TITLE}")
    decide = next(ln for ln in text.split("LANE-HW1", 1)[1].splitlines() if ln.strip().startswith("裁决:"))
    _show(f"[件①·裁决行原文] {decide.strip()}")
    assert f"/owner/inbox#{hw1['item_id']}" in decide and "deny_grant" in decide
    assert [o["key"] for o in hw1["options"]] == ["renew", "deny_grant", "pause"]


def test_item1_loop_note_grant_overrides_and_validation(rig):
    from tools.aipos_cli.clock import utc_now

    until = _iso(utc_now() + timedelta(days=13))[:10]
    base = ("loop", "note", "--task-id", "LANE-HW1", "--workspace-root", str(rig["gov"]))
    bad = [("--grant-mode", "bogus"), ("--grant-max-tasks", "0"), ("--grant-expires", "2001-01-01"), ("--grant-expires", "2030-01-01T00:00:00")]
    lines = []
    for flag, value in bad:
        rc, out = _cli(*base, flag, value)
        lines.append(f"{flag} {value} → exit {rc}: {out.strip()}")
        assert rc == 2, out
    rc, out = _cli(*base)
    lines.append(f"(无 --ask 也无 --grant-*) → exit {rc}: {out.strip()}")
    assert rc == 2
    _show("[件①·loop note --grant-* 校验拒原文]\n" + "\n".join(lines))
    rc, out = _cli(*base, "--grant-max-tasks", "6", "--grant-expires", until, "--grant-reason", "只补 contracts-x 文档准备, 不改代码",
                   "--actor", DRIVER, "--confirm")
    _show(f"---- 件①·loop note --grant-* --confirm 原文 exit {rc} ----\n{out}")
    assert rc == 0, out
    assert "授权建议(覆盖推导值): max_tasks=6 · expires_at=" + until in out and "请 Owner 按授权建议签发信封" in out
    rc, text = _inbox(rig)
    data = _inbox_json(rig)
    g = _item(data, "LANE-HW1")["grant"]
    _show("[件①·覆盖后建议] " + json.dumps({k: g[k] for k in ("max_tasks", "expires_at", "reason", "task_mode", "lane_repos", "sources")},
                                          ensure_ascii=False, sort_keys=True))
    assert g["max_tasks"] == 6 and g["expires_at"] == f"{until}T23:59:59Z" and g["reason"] == "只补 contracts-x 文档准备, 不改代码"
    assert g["sources"]["max_tasks"] == g["sources"]["expires_at"] == g["sources"]["reason"] == "advisor"
    assert g["sources"]["task_mode"] == "card" and g["lane_repos"] == ["contracts-x"]
    line = next(ln for ln in text.splitlines() if "授权请求:" in ln and "LANE-HW1" in ln)
    _show(f"[件①·覆盖后 CLI 人话行原文] {line.strip()}")
    assert line.strip().endswith(f"仅 contracts-x, 允许 loop 拉起 pi 工位, 6 张业务卡(每张含其审计与返工), 到 {until}。理由: 只补 contracts-x 文档准备, 不改代码")
    msg = _git(rig["home"], "log", "-1", "--format=%s")
    assert _git(rig["home"], "status", "--porcelain", "-uall") == "", f"loop note 写后已落账: {msg}"


def test_item1_project_default_and_unreadable_named(rig):
    """AIPOS-F192: 额度 = project.json grant_request.max_tasks 显式声明者, 未声明 = 本卡所需(1 张业务卡; 原缺省 20); 段形不合 = 收件箱点名, 事项照列(不猜)。"""
    from tools.aipos_cli.owner_inbox import suggest_grant

    pj_path = rig["gov"] / "project.json"
    pj = json.loads(pj_path.read_text(encoding="utf-8"))
    fm = {"task_id": "LANE-X", "task_mode": "docs", "title": "x", "lane": {"repo": "contracts-x"}}
    got = suggest_grant(rig["gov"], P, task_id="LANE-X", card_fm=fm, driver=f"advisor.{P}.fresh")
    assert got["max_tasks"] == 1 and got["sources"]["max_tasks"] == "card_need" and got["policy_id"] == f"pol_{P}_loop_1"
    pj["grant_request"] = {"max_tasks": 9, "days": 3}
    pj_path.write_text(json.dumps(pj), encoding="utf-8")
    got = suggest_grant(rig["gov"], P, task_id="LANE-X", card_fm=fm, driver=f"advisor.{P}.fresh", now=rig["now"])
    assert got["max_tasks"] == 9 and got["sources"]["max_tasks"] == "project_default"
    assert got["expires_at"][:10] == _iso(rig["now"] + timedelta(days=3))[:10]
    pj["grant_request"] = {"max_tasks": 0, "bogus": 1}
    pj_path.write_text(json.dumps(pj), encoding="utf-8")
    rc, text = _inbox(rig)
    _show(f"[件①·grant_request 段不合 → 收件箱原文(节选)]\n" + "\n".join(ln for ln in text.splitlines() if "授权请求" in ln))
    assert rc == 0 and "推不出建议(GrantRequestDefaultsError: GRANT_REQUEST_INVALID" in text and "bogus" in text


# ===========================================================================
# 件②③ 看板(测试客户端)—— AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除, 请求卡页面 / 按建议签发写路由 / 会话令牌拒绝 /
# 真实前端脚本(node 跑 static/envelopes.js)/ 声明单一实现的 8 条用例随之移除; 件① 收件箱数据层建议(CLI 原文)与 `rig` /
# `frozen_clock` 夹具(F181 / F201 / F217 / F246 / F276 / F277 复用)保留; 信封签发仍走 `lybra envelope mint` 命令行。
# ===========================================================================
