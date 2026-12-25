"""AIPOS-F296 — P1-1 持续可撤销的风险边界项目授权（P0-C）。

验收覆盖:
(a) `grant sign` 不传 `--max-tasks`/`--expires-at` 默认签出 `quota_mode=observe` + 持续有效(`expires_at=""`),
    连续放行多张同范围业务卡（含遥远未来时刻）永不因 `quota` 或 `expiry` 被拒;
(b) `quota_mode=observe` 带软阈值 `--max-tasks 2` 时, 放行第 1/2/3/4 张同范围卡均通过不阻断,
    且 `authorization_notices` / `authorization_overview` / `authorization_warnings` / `grant show` 输出非阻断观测提醒;
(c) 持续模式下越界（未授权车道、未授权 task_mode、未授权驱动方、未授权主机、触碰未放开禁区 production / real_hardware / real_device、
    显式 expires_at 过期、执行 grant revoke 后）全部立即 fail-closed 硬拒;
(d) `--hard-budget 2` 或旧式 `--max-tasks 2 --expires-at ...` 保持 `hard_cap` 硬拦截;
    `--quota-mode observe` 与 `--hard-budget` 冲突即拒;
(e) `grant upgrade --continuous` 预演零写入、`--confirm` 把既有 `hard_cap` 授权平滑升级为 `observe` + 无到期,
    且 `lanes / hosts / launch_harnesses / zones_open` 逐字不变、后续放行不再受旧额度阻塞;
    支持 `extend --quota-mode / --hard-budget / --clear-expiry` 双向切换与回退;
(f) 存量无 `quota_mode` 键的旧修订记录按 `hard_cap` 兼容读取; 非法 `quota_mode` 记录 fail-closed;
(g) `build_authorization_markdown`、`grant show --lang en`、看板只读视图与 CLI help 英文文案零 CJK。

靶场全部复用 F224 临时治理根 + 进程内 Owner 门, 不碰真实治理根、不读真实凭据、不起外部进程。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f134_multi_advisor_lane_envelope as f134  # noqa: E402
import test_aipos_f224_project_authorization as f224  # noqa: E402
from test_aipos_f78_engine_agnostic import _fm, _write  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401  — pytest 夹具
from test_aipos_f131_loop_run_status import _cli  # noqa: E402
from test_aipos_f134_multi_advisor_lane_envelope import ADV_MAIN, ADV_OTA, two  # noqa: E402,F401  — pytest 夹具
from test_aipos_f224_project_authorization import AUTH, HOST, owner  # noqa: E402,F401  — pytest 夹具
from tools.aipos_cli import autonomy_policy as ap  # noqa: E402
from tools.aipos_cli.clock import iso_z, utc_now  # noqa: E402
from tools.aipos_cli.loop_driver import exit_code_for, load_loop_contract  # noqa: E402

CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")


def _sign_continuous(o, *extra: str, confirm: bool = True) -> tuple[int, str]:
    return f224._auth_cli(
        o,
        "sign",
        "--grant-lane", f"ota:code,validation:{ADV_OTA}",
        "--grant-lane", f"lantu:code,validation:{ADV_MAIN}",
        "--host", HOST,
        *extra,
        confirm=confirm,
    )


def _expect_refused(o, card: str, actor: str, *, label: str, error_code: str, now: datetime | None = None) -> None:
    res, text = f224._loop(o, card, actor, now=now)
    assert res.exit_code == exit_code_for(load_loop_contract(), "no_envelope"), text
    assert res.reason == "authorization_out_of_bound", text
    assert f"越界 —— {label}" in res.message, res.message
    assert not (o.gov / "5_tasks" / "records" / "claims" / card).exists(), f"{card} should not be claimed"
    refusal = ap.authorization_refusal(
        o.gov,
        identities=[(actor, actor, "advisor")],
        task={"task_id": card, "task_mode": "code", "project": "lybra"},
        now=now,
    )
    if refusal is not None and refusal.get("error_code") is not None:
        assert refusal["error_code"] == error_code or label in res.message


# ===========================================================================
# (a) grant sign 默认 quota_mode=observe + 持续有效, 连续放行多张同范围卡永不因 quota/expiry 阻断
# ===========================================================================

def test_a_sign_default_observe_continuous_never_blocks_on_quota_or_expiry(owner):
    o = owner
    rc, preview = _sign_continuous(o, confirm=False)
    assert rc == 0 and "verdict=PASS" in preview and "quota_mode: observe" in preview, preview
    assert not (o.gov / "5_tasks" / "authorizations").exists(), "预演必须零写入"

    rc, out = _sign_continuous(o, confirm=True)
    assert rc == 0 and f"wrote 5_tasks/authorizations/{AUTH}/r0001.md" in out, out

    auth = ap.load_authorization(o.gov, AUTH)
    assert auth is not None
    assert auth["quota_mode"] == "observe"
    assert auth["max_tasks"] == 0
    assert auth["expires_at"] == ""

    far_future = datetime(2999, 12, 31, 0, 0, 0, tzinfo=timezone.utc)
    usage = ap.envelope_usage(o.gov, AUTH, now=far_future)
    assert usage["state"] == "active" and usage["quota_mode"] == "observe" and usage["continuous"] is True

    # 连续放行 6 张同范围业务卡（跨双车道/双驱动方，含遥远未来时刻），永不因 quota 或 expiry 阻断
    batch = [
        ("PROBE-CONT-1", "ota", ADV_OTA, None),
        ("PROBE-CONT-2", "ota", ADV_OTA, None),
        ("PROBE-CONT-3", "lantu", ADV_MAIN, None),
        ("PROBE-CONT-4", "lantu", ADV_MAIN, None),
        ("PROBE-CONT-5", "ota", ADV_OTA, far_future),
        ("PROBE-CONT-6", "lantu", ADV_MAIN, far_future),
    ]
    for card, repo, actor, ts in batch:
        f224._card(o.gov, card, repo)
        res, text = f224._loop(o, card, actor, now=ts)
        assert "run claim @" in text and f"envelope={AUTH} driver={actor}" in text, text

    usage_after = ap.envelope_usage(o.gov, AUTH, now=far_future)
    assert usage_after["used"] == 6 and usage_after["state"] == "active"
    assert ap.authorization_notices(o.gov, AUTH, now=far_future) == []


# ===========================================================================
# (b) observe 带软阈值 --max-tasks 2: 第 1/2/3/4 张全通过不阻断 + 输出非阻断观测提醒
# ===========================================================================

def test_b_observe_soft_threshold_allows_all_cards_and_emits_non_blocking_notices(owner):
    o = owner
    rc, out = _sign_continuous(o, "--quota-mode", "observe", "--max-tasks", "2", confirm=True)
    assert rc == 0, out
    auth = ap.load_authorization(o.gov, AUTH)
    assert auth is not None and auth["quota_mode"] == "observe" and auth["max_tasks"] == 2 and auth["expires_at"] == ""

    for idx in range(1, 5):
        card = f"PROBE-SOFT-{idx}"
        f224._card(o.gov, card, "ota")
        res, text = f224._loop(o, card, ADV_OTA)
        assert "run claim @" in text and f"envelope={AUTH}" in text, f"第 {idx} 张不应被软阈值阻断: {text}"
        if idx >= 3:
            # 达到软阈值 2 后，后续 loop 启动行应包含非阻断观测告知
            assert "不阻塞" in text and "不阻断推进" in text, text

    usage = ap.envelope_usage(o.gov, AUTH)
    assert usage["used"] == 4 and usage["state"] == "active"

    notices = ap.authorization_notices(o.gov, AUTH)
    assert len(notices) == 1 and "4" in notices[0] and "2" in notices[0] and "不阻断推进" in notices[0], notices

    overview = ap.authorization_overview(o.gov)
    assert len(overview) == 1
    row = overview[0]
    assert row["quota_mode"] == "observe" and row["continuous"] is True and row["state"] == "active"
    assert row["notices"] == notices

    warnings = ap.authorization_warnings(o.gov)
    assert len(warnings) == 1
    assert warnings[0]["quota_mode"] == "observe" and warnings[0]["continuous"] is True
    assert "不阻断推进" in warnings[0]["why"] and "不阻断推进" in warnings[0]["line"]

    # grant show (zh & en)
    rc_zh, out_zh, err_zh = _cli(["project", "grant", "show", "--workspace-root", str(o.gov)])
    assert rc_zh == 0, err_zh
    assert "模式=observe" in out_zh and "软观测阈值 2" in out_zh and "持续有效" in out_zh and "不阻断推进" in out_zh, out_zh

    rc_en, out_en, err_en = _cli(["--lang", "en", "project", "grant", "show", "--workspace-root", str(o.gov)])
    assert rc_en == 0, err_en
    assert "quota_mode=observe" in out_en and "soft observation threshold 2" in out_en and "non-blocking" in out_en and "continuous" in out_en, out_en
    assert not CJK_RE.search(out_en), f"en grant show must contain zero CJK: {out_en}"

    # 看板只读行兼容读 + 收件箱第二档观测告知（不进待定阻塞项）
    from tools.aipos_cli import envelope_board as eb
    from tools.aipos_cli.owner_inbox import collect_project_inbox

    rows, _mig = eb._authorization_view(o.gov, now=None)
    assert len(rows) == 1 and rows[0]["quota_mode"] == "observe" and rows[0]["continuous"] is True
    # AIPOS-F314 返工 1: 看板授权页 HTML 渲染 _authorization_html(产品零引用)已删 —— 「observe / 软阈值 / 持续有效」人话由上方 CLI grant show 原文覆盖

    inbox = collect_project_inbox(o.gov, home_root=o.gov.parent)
    assert not [i for i in inbox["items"] if i["category"] == "envelope_warning"]
    obs_inbox_notices = [i for i in inbox.get("notices") or [] if i["category"] == "envelope_warning"]
    assert len(obs_inbox_notices) == 1 and "不阻断推进" in obs_inbox_notices[0]["ask"]


# ===========================================================================
# (c) 持续模式下所有真实风险边界零降级: 越界 / 禁区 / 显式过期 / revoke 全部 fail-closed 硬拒
# ===========================================================================

def test_c_observe_mode_preserves_all_real_risk_boundaries_fail_closed(owner):
    o = owner
    soon = utc_now() + timedelta(days=2)
    exp_iso = iso_z(soon.replace(microsecond=0))

    # 先验证显式 expires_at 晚于 active_from 校验（早于 active_from 必拒）
    past = iso_z((utc_now() - timedelta(days=1)).replace(microsecond=0))
    rc_bad, out_bad = _sign_continuous(o, "--quota-mode", "observe", "--expires-at", past, confirm=False)
    assert rc_bad != 0 and "须晚于 active_from" in out_bad, out_bad

    # 签出 observe 模式但显式带 expires_at
    rc, out = _sign_continuous(o, "--quota-mode", "observe", "--expires-at", exp_iso, confirm=True)
    assert rc == 0, out
    auth = ap.load_authorization(o.gov, AUTH)
    assert auth["quota_mode"] == "observe" and auth["expires_at"] == exp_iso

    # 1) 未授权车道
    f224._card(o.gov, "PROBE-OB-LANE", "gamma")
    _expect_refused(o, "PROBE-OB-LANE", ADV_OTA, label="新车道", error_code="ENVELOPE_SELECTOR_LANE_REPO_MISMATCH")

    # 2) 未授权 task_mode
    f224._card(o.gov, "PROBE-OB-MODE", "ota", task_mode="docs", harness="pi")
    _expect_refused(o, "PROBE-OB-MODE", ADV_OTA, label="新任务类型", error_code="ENVELOPE_SELECTOR_TASK_MODE_MISMATCH")

    # 3) 未授权驱动方
    f224._card(o.gov, "PROBE-OB-DRV", "lantu")
    _expect_refused(o, "PROBE-OB-DRV", ADV_OTA, label="驱动方不在本车道授权内", error_code="ENVELOPE_AGENT_NOT_COVERED")

    # 4) 未授权主机
    f224._card(o.gov, "PROBE-OB-HOST", "ota", assigned_to="exec.lybra.otherhost", agent_instance="exec.lybra.otherhost")
    _expect_refused(o, "PROBE-OB-HOST", ADV_OTA, label="授权外主机", error_code="ENVELOPE_HOST_NOT_AUTHORIZED")

    # 5) 触碰未放开禁区: production / real_hardware / real_device
    for suffix, zone in (("PROD", "production"), ("HW", "real_hardware"), ("DEV", "real_device")):
        cid = f"PROBE-OB-ZONE-{suffix}"
        f224._card(o.gov, cid, "ota", authorization_zones=[zone])
        _expect_refused(o, cid, ADV_OTA, label="禁区", error_code="ENVELOPE_ZONE_FORBIDDEN")

    # 6) 显式 expires_at 过期硬拒
    f224._card(o.gov, "PROBE-OB-EXP", "ota")
    _expect_refused(o, "PROBE-OB-EXP", ADV_OTA, label="到期", error_code="ENVELOPE_EXPIRED", now=soon + timedelta(seconds=60))

    # 7) 未过期时同范围卡正常通过, 执行 grant revoke 后立即硬拒
    f224._card(o.gov, "PROBE-OB-OK", "ota")
    res_ok, text_ok = f224._loop(o, "PROBE-OB-OK", ADV_OTA)
    assert "run claim @" in text_ok, text_ok

    rc_rev, out_rev = f224._auth_cli(o, "revoke", "--reason", "owner emergency stop", confirm=True)
    assert rc_rev == 0 and f"wrote 5_tasks/authorizations/{AUTH}/r0002.md" in out_rev, out_rev

    f224._card(o.gov, "PROBE-OB-AFTER-REVOKE", "ota")
    _expect_refused(o, "PROBE-OB-AFTER-REVOKE", ADV_OTA, label="授权已撤销", error_code="ENVELOPE_STATUS_NOT_ACTIVE")


# ===========================================================================
# (d) --hard-budget 2 与旧式 --max-tasks 2 --expires-at 保持 hard_cap 硬拦截; 冲突参数 fail-closed
# ===========================================================================

def test_d_hard_budget_and_legacy_max_tasks_enforce_hard_cap_and_reject_conflicts(owner):
    o = owner
    # 冲突 1: --quota-mode observe + --hard-budget
    rc, out = _sign_continuous(o, "--quota-mode", "observe", "--hard-budget", "2", "--expires-at", "2999-01-01T00:00:00Z", confirm=False)
    assert rc == 2 and "冲突" in out, out

    # 冲突 2: --hard-budget 与不同 --max-tasks
    rc, out = _sign_continuous(o, "--hard-budget", "2", "--max-tasks", "5", "--expires-at", "2999-01-01T00:00:00Z", confirm=False)
    assert rc == 2 and "不一致" in out, out

    # 冲突 3: --hard-budget 缺 --expires-at (hard_cap 必填到期)
    rc, out = _sign_continuous(o, "--hard-budget", "2", confirm=False)
    assert rc == 2 and "expires-at" in out, out

    # 冲突 4: --dry-run 与 --confirm 互斥
    rc, out = _sign_continuous(o, "--dry-run", confirm=True)
    assert rc == 2 and "互斥" in out, out

    # --hard-budget 2 --expires-at ... => quota_mode=hard_cap, 第 3 张硬拒
    rc, out = _sign_continuous(o, "--hard-budget", "2", "--expires-at", "2999-01-01T00:00:00Z", confirm=True)
    assert rc == 0, out
    auth = ap.load_authorization(o.gov, AUTH)
    assert auth["quota_mode"] == "hard_cap" and auth["max_tasks"] == 2

    for card in ("PROBE-HB-1", "PROBE-HB-2", "PROBE-HB-3"):
        f224._card(o.gov, card, "ota")
    for card in ("PROBE-HB-1", "PROBE-HB-2"):
        res, text = f224._loop(o, card, ADV_OTA)
        assert "run claim @" in text, text
    _expect_refused(o, "PROBE-HB-3", ADV_OTA, label="总额用尽", error_code="ENVELOPE_QUOTA_EXHAUSTED")

    # 旧式 --max-tasks N --expires-at ... (不传 --quota-mode) 缺省推导 hard_cap
    rc_leg, out_leg = _sign_continuous(o, "--max-tasks", "3", "--expires-at", "2999-01-01T00:00:00Z", confirm=True)
    assert rc_leg == 0, out_leg
    auth2 = ap.load_authorization(o.gov, AUTH)
    assert auth2["quota_mode"] == "hard_cap" and auth2["max_tasks"] == 3


# ===========================================================================
# (e) grant upgrade --continuous 预演零写入, --confirm 平滑升级且严格保留原范围不扩大, 支持 extend 双向切换
# ===========================================================================

def test_e_grant_upgrade_continuous_preserves_scope_verbatim_and_unblocks_hard_cap(owner):
    o = owner
    # 无既有授权时 upgrade --continuous 必拒（零写入）
    rc_none, out_none = f224._auth_cli(o, "upgrade", "--continuous", "--dry-run", confirm=False)
    assert rc_none != 0 and "无生效修订" in out_none, out_none

    # 先签一张带多车道 / 多主机 / launch_harnesses / zones_open 的 hard_cap 授权（上限 2 张）
    rc, out = f224._auth_cli(
        o,
        "sign",
        "--grant-lane", f"ota:code,validation:{ADV_OTA}",
        "--grant-lane", f"lantu:code:{ADV_MAIN}",
        "--host", HOST,
        "--host", "extra-host",
        "--launch-harness", "pi",
        "--open-zone", "customer_env",
        "--max-tasks", "2",
        "--expires-at", "2999-01-01T00:00:00Z",
        confirm=True,
    )
    assert rc == 0, out
    before = ap.load_authorization(o.gov, AUTH)
    assert before["quota_mode"] == "hard_cap" and before["max_tasks"] == 2

    # 用满 2/2 额度，第 3 张被 hard_cap 硬拒
    for card in ("PROBE-UP-1", "PROBE-UP-2", "PROBE-UP-3", "PROBE-UP-4"):
        f224._card(o.gov, card, "ota")
    for card in ("PROBE-UP-1", "PROBE-UP-2"):
        res, text = f224._loop(o, card, ADV_OTA)
        assert "run claim @" in text, text
    _expect_refused(o, "PROBE-UP-3", ADV_OTA, label="总额用尽", error_code="ENVELOPE_QUOTA_EXHAUSTED")

    # grant upgrade --continuous 预演（缺省 & --dry-run）零写入
    rc_pre, out_pre = f224._auth_cli(o, "upgrade", "--continuous", "--dry-run", confirm=False)
    assert rc_pre == 0 and "verdict=PASS" in out_pre and "quota_mode: observe" in out_pre, out_pre
    assert not (o.gov / "5_tasks" / "authorizations" / AUTH / "r0002.md").exists(), "upgrade 预演必须零写入"

    # --confirm 经门升级为持续模式并自动落账
    rc_up, out_up = f224._auth_cli(o, "upgrade", "--continuous", confirm=True)
    assert rc_up == 0 and f"wrote 5_tasks/authorizations/{AUTH}/r0002.md" in out_up and "落账: verdict=PASS" in out_up, out_up

    after = ap.load_authorization(o.gov, AUTH)
    assert after["revision"] == 2 and after["action"] == "extend"
    assert after["quota_mode"] == "observe" and after["max_tasks"] == 0 and after["expires_at"] == ""
    # 严格逐字保留原范围，绝不扩大
    assert after["lanes"] == before["lanes"]
    assert after["hosts"] == before["hosts"]
    assert after["launch_harnesses"] == before["launch_harnesses"]
    assert after["zones_open"] == before["zones_open"]
    assert after["supersedes_policies"] == before["supersedes_policies"]

    # 升级后，之前被旧额度拦截的第 3/4 张立即放行
    for card in ("PROBE-UP-3", "PROBE-UP-4"):
        res, text = f224._loop(o, card, ADV_OTA)
        assert "run claim @" in text and f"envelope={AUTH}" in text, text

    # 未开放的禁区（production）仍硬拒
    f224._card(o.gov, "PROBE-UP-PROD", "ota", authorization_zones=["production"])
    _expect_refused(o, "PROBE-UP-PROD", ADV_OTA, label="禁区", error_code="ENVELOPE_ZONE_FORBIDDEN")

    # 通过 extend --quota-mode hard_cap --max-tasks 5 --expires-at ... 可随时回退为硬预算模式
    rc_back, out_back = f224._auth_cli(
        o, "extend", "--quota-mode", "hard_cap", "--max-tasks", "5", "--expires-at", "2999-06-01T00:00:00Z", confirm=True
    )
    assert rc_back == 0, out_back
    reverted = ap.load_authorization(o.gov, AUTH)
    assert reverted["revision"] == 3 and reverted["quota_mode"] == "hard_cap" and reverted["max_tasks"] == 5 and reverted["expires_at"] == "2999-06-01T00:00:00Z"

    # 再通过 extend --quota-mode observe --clear-expiry 切回持续有效
    rc_clr_conflict, out_clr_conflict = f224._auth_cli(
        o, "extend", "--clear-expiry", "--expires-at", "2999-06-01T00:00:00Z", confirm=False
    )
    assert rc_clr_conflict == 2 and "互斥" in out_clr_conflict, out_clr_conflict

    rc_obs, out_obs = f224._auth_cli(o, "extend", "--quota-mode", "observe", "--clear-expiry", "--max-tasks", "0", confirm=True)
    assert rc_obs == 0, out_obs
    obs_again = ap.load_authorization(o.gov, AUTH)
    assert obs_again["revision"] == 4 and obs_again["quota_mode"] == "observe" and obs_again["expires_at"] == "" and obs_again["max_tasks"] == 0

    # observe 无到期时仅传 --hard-budget 而不补 --expires-at: fail-closed 拒收
    rc_hb_noexp, out_hb_noexp = f224._auth_cli(o, "extend", "--hard-budget", "5", confirm=False)
    assert rc_hb_noexp != 0 and "expires_at" in out_hb_noexp, out_hb_noexp

    # upgrade --continuous 支持可选 --max-tasks 与 --expires-at（非法负阈值 fail-closed）
    rc_bad_up, out_bad_up = f224._auth_cli(o, "upgrade", "--continuous", "--max-tasks", "-1", confirm=False)
    assert rc_bad_up != 0 and "observe" in out_bad_up, out_bad_up

    rc_up_opt, out_up_opt = f224._auth_cli(
        o, "upgrade", "--continuous", "--max-tasks", "10", "--expires-at", "2999-09-01T00:00:00Z", confirm=True
    )
    assert rc_up_opt == 0, out_up_opt
    opt_rev = ap.load_authorization(o.gov, AUTH)
    assert opt_rev["revision"] == 5 and opt_rev["quota_mode"] == "observe" and opt_rev["max_tasks"] == 10 and opt_rev["expires_at"] == "2999-09-01T00:00:00Z"
    assert opt_rev["lanes"] == before["lanes"] and opt_rev["hosts"] == before["hosts"] and opt_rev["zones_open"] == before["zones_open"]


# ===========================================================================
# (f) 存量无 quota_mode 键的旧修订记录按 hard_cap 兼容读取; 非法 quota_mode 拒载
# ===========================================================================

def test_f_legacy_revision_without_quota_mode_defaults_to_hard_cap(owner):
    o = owner
    legacy_md = _fm(
        {
            "record_type": "project_authorization",
            "authorization_id": AUTH,
            "revision": 1,
            "project": "lybra",
            "status": "active",
            "approved_by_owner": True,
            "owner_approval_ref": "legacy-f224-r1",
            "action": "grant",
            "revised_at": "2026-10-24T00:00:00Z",
            "active_from": "2026-10-24T00:00:00Z",
            "expires_at": "2999-01-01T00:00:00Z",
            "max_tasks": 2,
            "lanes": [{"repo": "ota", "task_modes": ["code"], "drivers": [ADV_OTA]}],
            "hosts": [HOST],
            "launch_harnesses": [],
            "zones_open": [],
            "supersedes_policies": [],
            "previous_revision": None,
            "notes": "legacy F224 revision without quota_mode key",
        },
        "# Legacy revision\n",
    )
    rev_path = o.gov / "5_tasks" / "authorizations" / AUTH / "r0001.md"
    _write(rev_path, legacy_md)

    loaded = ap.load_authorization(o.gov, AUTH)
    assert loaded is not None and loaded["quota_mode"] == "hard_cap" and loaded["max_tasks"] == 2

    for card in ("PROBE-LEG-1", "PROBE-LEG-2", "PROBE-LEG-3"):
        f224._card(o.gov, card, "ota")
    for card in ("PROBE-LEG-1", "PROBE-LEG-2"):
        res, text = f224._loop(o, card, ADV_OTA)
        assert "run claim @" in text, text
    _expect_refused(o, "PROBE-LEG-3", ADV_OTA, label="总额用尽", error_code="ENVELOPE_QUOTA_EXHAUSTED")

    # 非法 quota_mode 值: fail-closed 不授权
    bad_meta = {
        "record_type": "project_authorization",
        "authorization_id": AUTH,
        "revision": 2,
        "project": "lybra",
        "status": "active",
        "approved_by_owner": True,
        "owner_approval_ref": "bad-r2",
        "action": "extend",
        "revised_at": "2026-10-25T00:00:00Z",
        "active_from": "2026-10-24T00:00:00Z",
        "expires_at": "",
        "quota_mode": "unlimited_bogus",
        "max_tasks": 0,
        "lanes": [{"repo": "ota", "task_modes": ["code"], "drivers": [ADV_OTA]}],
        "hosts": [HOST],
        "launch_harnesses": [],
        "zones_open": [],
        "supersedes_policies": [],
        "previous_revision": 1,
        "notes": "",
    }
    assert ap.normalize_authorization(bad_meta, governance_root=o.gov) is None


# ===========================================================================
# (g) build_authorization_markdown 与 CLI help 英文文案零 CJK
# ===========================================================================

def test_g_english_surfaces_have_zero_cjk(owner, monkeypatch):
    o = owner
    rc, out = _sign_continuous(o, confirm=True)
    assert rc == 0, out
    md_text = (o.gov / "5_tasks" / "authorizations" / AUTH / "r0001.md").read_text(encoding="utf-8")
    assert "quota_mode: observe" in md_text and "continuous" in md_text and "usage observation only" in md_text
    assert not CJK_RE.search(md_text), f"authorization markdown must contain zero CJK:\n{md_text}"

    # CLI help for grant / sign / extend / upgrade must be pure English (zero CJK)
    from tools.aipos_cli.aipos_cli import build_parser

    # AIPOS-F335: 帮助末尾的使用说明按用户语言出(zh / en 两份), 英文面 = 选英文时
    monkeypatch.setenv("LYBRA_LANG", "en")
    parser = build_parser()
    for cmd in (["project", "grant", "--help"], ["project", "grant", "sign", "--help"],
                ["project", "grant", "extend", "--help"], ["project", "grant", "upgrade", "--help"]):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(cmd)
        assert exc.value.code == 0

    for sub_name in ("grant",):
        proj_sub = next(a for a in parser._actions if getattr(a, "dest", None) == "command").choices["project"]
        grant_sub = next(a for a in proj_sub._actions if getattr(a, "dest", None) == "project_command").choices[sub_name]
        help_texts = [grant_sub.format_help()]
        auth_sub = next(a for a in grant_sub._actions if getattr(a, "dest", None) == "auth_command")
        for sub_p in auth_sub.choices.values():
            help_texts.append(sub_p.format_help())
        for text in help_texts:
            assert not CJK_RE.search(text), f"CLI help must contain zero CJK:\n{text}"
