"""AIPOS-F172 — 看板信封页 + Owner 在看板授权签发 / 续签信封(看板写例外①); 信封状态单一推导(旧信封被接替不再预警, gap #160)。

件① 信封页(只读): GET /owner/envelopes 按项目列信封(policy_id / 驱动方 / 作用范围 / 用量上限 / 到期 / 状态色), 每个驱动方「当前在用」在上,
    已接替 / 已过期 / 已停用折叠; 状态全部读 autonomy_policy.envelope_overview(唯一推导)。
件② Owner 授权(写例外): POST /api/owner/envelopes/mint stage=preview → 预演全文 + 本会话预演令牌; stage=confirm(同参数 + 令牌)→ envelope mint
    唯一实现经门签发 + F158 落账; actor = 登录会话 Owner, 来源 = 看板(会话指纹 / 登录方式 / 来源 IP); 非 Owner 403; workspace 缺 / 不在 home 根拒;
    无 / 错 / 过期 / 他会话 / 已用 / 改参数令牌拒; 审计日志写不进拒签; 其余写路由仍 405。
件③ 收件箱联动: 被同驱动方更新信封接替的旧信封不再预警(收件箱 / loop status 预警同读); 信封项「裁决」指向看板信封页(保留 CLI 命令)。

靶场 = 临时 home 根(git 仓 + 临时远端裸仓, 两个靶场项目)+ 靶场 Owner 凭据(假 token, 仓外)+ 进程内门替身(门侧真实写入实现,
只替换 HTTP 传输; 复用 F158 InProcessGate)+ 测试进程内线程起的看板(测试客户端 urllib)。全程不读真实凭据、不碰真实治理根、不对真实门写。

AIPOS-F314(Phase 5-3): 看板 web/ 已整体删除 —— 件① 信封页 / 件② 看板授权写路由(预演令牌 / 会话 / 审计日志 / 405)的 11 条用例随之移除;
保留信封状态单一推导(gap #160)与件③ 收件箱预警跳过已接替信封两条数据层用例, 以及 `rig` 靶场夹具(F217 / F224 / F248 复用)。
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

from test_aipos_f73d_loop_driver import _write, init_governance_repo  # noqa: E402  — 靶场构件唯一来源

P1, P2 = "f172-one", "f172-two"     # 靶场项目名(非真实项目)
OWNER = "owner"
FIXTURE_TOKEN = "fixture-owner-token-f172-do-not-leak"
ADV1 = f"advisor.{P1}.h1"
ADV1B = f"advisor.{P1}.h2"
AUD1 = f"audit.{P1}.h1"
ADV2 = f"advisor.{P2}.h1"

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


def _policy(gov: Path, pid: str, *, who: str, max_tasks: int, active_from, expires_at, task_mode: str = "code") -> None:
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    _write(gov / "5_tasks" / "policies" / f"{pid}.md", build_autonomy_policy_markdown(
        policy_id=pid, agent_or_role=who, active_from=_iso(active_from), expires_at=_iso(expires_at), max_tasks=max_tasks,
        owner_approval_ref=f"fixture-{pid}", task_selector_task_mode=task_mode))


def _claims(gov: Path, pid: str, n: int) -> None:
    """已放行 PreAuthorized 认领记录 n 条(门 count_bound 同一计数口径)。"""
    for i in range(n):
        _write(gov / "5_tasks" / "records" / "claims" / f"T-{pid}-{i}" / "claim.md",
               f"---\nrecord_type: claim_record\nautonomy_mode: PreAuthorized\nowner_policy_ref: {pid}\n---\n")


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """home 根 = 治理仓(带 origin 裸仓), 两个靶场项目各若干信封; gap #160 形: P1 旧角色级信封(advisor)将到期, 已被同驱动方更新的实例信封接替。"""
    from tools.aipos_cli.clock import utc_now

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT",
                "LYBRA_WORKSPACE_ROOT", "LYBRA_DRIVER_INSTANCE"):
        monkeypatch.delenv(var, raising=False)
    hroot = home / "lybra-home"
    for name in (P1, P2):
        rc, out = _cli("project", "new", name, "--home-root", str(hroot), "--actor", OWNER)
        assert rc == 0, out
    g1, g2 = hroot / P1, hroot / P2
    now = utc_now()
    d = timedelta(days=1)
    # P1: 旧角色级信封 loop_3(5 小时后到期 = 原本会预警)/ loop_2(已过期)被实例信封 loop_9 接替; 另一实例 h2 的信封不被接替; 审计信封将尽
    _policy(g1, "pol_one_loop_2", who="advisor", max_tasks=20, active_from=now - 9 * d, expires_at=now - d)
    _policy(g1, "pol_one_loop_3", who="advisor", max_tasks=20, active_from=now - 5 * d, expires_at=now + timedelta(hours=5))
    _policy(g1, "pol_one_loop_9", who=ADV1, max_tasks=40, active_from=now - d, expires_at=now + 20 * d)
    _policy(g1, "pol_one_side_1", who=ADV1B, max_tasks=40, active_from=now - 3 * d, expires_at=now + 20 * d)
    _policy(g1, "pol_one_audit_1", who=AUD1, max_tasks=3, active_from=now - 2 * d, expires_at=now + 20 * d, task_mode="audit")
    _claims(g1, "pol_one_loop_9", 2)
    _claims(g1, "pol_one_audit_1", 1)  # AIPOS-F201 件④: 未用过(used=0)的信封不报剩余预警; 用过 1 张、剩余 2/3 = 照报
    # P2: 用尽(无接替者 = 仍是当前, 待续签)+ 生效中的另一驱动方信封
    _policy(g2, "pol_two_loop_1", who=ADV2, max_tasks=2, active_from=now - 2 * d, expires_at=now + 10 * d)
    _claims(g2, "pol_two_loop_1", 2)
    _policy(g2, "pol_two_audit_1", who=f"audit.{P2}.h1", max_tasks=30, active_from=now - 2 * d, expires_at=now + 30 * d, task_mode="audit")
    remote = init_governance_repo(hroot)
    conn = tmp_path / "owner-vault" / "connection.json"  # 靶场 Owner 凭据(假 token, 仓外; 只出指纹)
    _write(conn, json.dumps({"mcp": {"rpc_url": "http://127.0.0.1:9/mcp"},
                             "tokens": [{"role": "owner", "token": FIXTURE_TOKEN, "scopes": ["owner_confirm"], "token_ref": "owner-fixture"}]}))
    return {"home": hroot, "g1": g1, "g2": g2, "remote": remote, "conn": conn, "tmp": tmp_path}


# ===========================================================================
# 单一推导(状态 / 接替)
# ===========================================================================

def test_single_derivation_superseded_and_states(rig):
    from tools.aipos_cli.autonomy_policy import envelope_overview, envelope_warning

    ov = envelope_overview(rig["g1"])
    rows = {r["policy_id"]: r for r in ov["envelopes"]}
    table = "\n".join(f"{pid}: who={r['agent_or_role']} state={r['state']} status={r['status']} current={r['current']} "
                      f"superseded_by={r['superseded_by']} used={r['used']}/{r['max_tasks']} why={r['why']}" for pid, r in rows.items())
    _show(f"[推导·{P1} envelope_overview]\n{table}\n[drivers] {ov['drivers']}")
    assert rows["pol_one_loop_3"]["status"] == "superseded" and rows["pol_one_loop_3"]["superseded_by"] == "pol_one_loop_9"
    assert envelope_warning(rows["pol_one_loop_3"]["usage"]), "未接替判定时它本会预警(5 小时后到期) = gap #160 原形"
    assert rows["pol_one_loop_2"]["status"] == "expired" and not rows["pol_one_loop_2"]["current"]
    assert rows["pol_one_loop_9"]["status"] == "active" and rows["pol_one_loop_9"]["current"] and rows["pol_one_loop_9"]["used"] == 2
    assert rows["pol_one_loop_9"]["next_policy_id"] == "pol_one_loop_10"
    assert rows["pol_one_side_1"]["current"] and rows["pol_one_side_1"]["superseded_by"] is None, "另一具体实例的信封互不接替"
    assert rows["pol_one_audit_1"]["status"] == "warn" and rows["pol_one_audit_1"]["current"]
    two = {r["policy_id"]: r for r in envelope_overview(rig["g2"])["envelopes"]}
    assert two["pol_two_loop_1"]["status"] == "exhausted" and two["pol_two_loop_1"]["current"], "用尽且无接替者 = 仍当前(待续签)"


# ===========================================================================
# 件③ 收件箱联动(AIPOS-F314: 件① 信封页 / 件② 看板授权写路由的用例已随 web/ 删除;
# `lybra overview` 与 loop status 共读同一 envelope_overview 推导, 数据层用例保留)
# ===========================================================================


def test_item3_brief_warnings_skip_superseded(rig):
    from tools.aipos_cli.autonomy_policy import envelope_warnings

    warns = envelope_warnings(rig["g1"])
    _show(f"[件③·brief 预警] {[w['policy_id'] for w in warns]}")
    assert [w["policy_id"] for w in warns] == ["pol_one_audit_1"]
