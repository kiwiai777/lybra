"""AIPOS-F309 — `lybra project grant sign` 拉起授权缺省推导(件①)+ loop 因项目授权缺拉起授权拒绝拉起时的精确补授出口(件②)。

件①: 项目声明了 pi 工位(project.json execution auditor / pi_executor)且 sign 既未给 --launch-harness 也未给 --manual-launch-only
     → launch_harnesses 自动推导为 [pi], 预演 / --confirm 输出注明; --manual-launch-only = 显式 [] ; 两者同给 = 用法错(零写入);
     未声明 execution = [](存量行为不变); extend 不推导(保留既有值、显式增量并入)。
件②: plan_launch 因项目授权 launch_harnesses 不含卡 harness 拒绝 → 拒因原文不变(F95), 手工提示附精确补授命令
     `lybra project grant extend --workspace-root <治理根> --launch-harness pi --decision-summary "..." --confirm`。
靶场 = F224 owner 夹具(F134 双顾问双仓 + 进程内 Owner 门), 只用临时根; 不拉 pi、不触真实治理根。
"""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_aipos_f224_project_authorization as f224  # noqa: E402  — 授权靶场(Owner 门 / 签发命令)唯一来源
import test_aipos_f95_harness_launch as f95  # noqa: E402  — 拉起靶场(工位 / land / 等待记录器)唯一来源
from test_aipos_f78_engine_agnostic import AUDITOR, EXEC  # noqa: E402
from test_aipos_f90_loop_one_stage import rig  # noqa: E402,F401  — pytest 夹具
from test_aipos_f134_multi_advisor_lane_envelope import ADV_MAIN, ADV_OTA, two  # noqa: E402,F401  — pytest 夹具
from test_aipos_f131_loop_run_status import _cli  # noqa: E402
from test_aipos_f224_project_authorization import AUTH, HOST, owner  # noqa: E402,F401  — pytest 夹具(F224 靶场唯一来源)
from test_aipos_f224_project_authorization import _auth_cli, _quiet, _sign_two_lanes  # noqa: E402
from tools.aipos_cli import autonomy_policy as ap  # noqa: E402
from tools.aipos_cli.loop_driver import launch_declaration, load_loop_contract, plan_launch, run_loop  # noqa: E402
from tools.aipos_cli.loop_run_record import read_run  # noqa: E402

TASK = "AIPOS-F309-PROBE"
CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")  # F277 同一正则: en 文案零 CJK
NOTE_ZH = "launch_harnesses 自动推导自项目已声明 pi 工位(auditor / pi_executor): pi; 如需仅手工 /go 请传 --manual-launch-only"
NOTE_EN = "launch_harnesses auto-derived from the pi workstations the project declares (auditor / pi_executor): pi; " \
          "pass --manual-launch-only for manual /go only"


def _show(text: str) -> None:
    print(text, flush=True)


def _project(gov: Path) -> dict:
    return json.loads((gov / "project.json").read_text(encoding="utf-8"))


def _declare_execution(gov: Path, **override) -> None:
    """靶场执行方式声明(F169 同形): 审计 = audit.lybra.test(pi 工位), 执行 = exec.lybra.test。override 可制造形不合。"""
    data = _project(gov)
    section = {"default_mode": "subagent", "subagent_executor": EXEC, "pi_executor": EXEC, "pi_allowed_task_modes": ["code"], "auditor": AUDITOR}
    section.update(override)
    data["execution"] = section
    (gov / "project.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _signed_launch(gov: Path) -> list[str] | None:
    policy = ap.load_authorization(gov, AUTH)
    return None if policy is None else list(policy.get("launch_harnesses") or [])


def _sign(o, *extra: str, confirm: bool = True, lang: str | None = None, as_json: bool = False) -> tuple[int, str]:
    args = ["--grant-lane", f"ota:code,validation:{ADV_OTA}", "--grant-lane", f"lantu:code,validation:{ADV_MAIN}",
            "--host", HOST, "--quota-mode", "observe", *extra]
    if as_json:
        args += ["--json"]
    if confirm:
        args += ["--confirm", "--connection-json", o.owner_conn]
    argv = [*(["--lang", lang] if lang else []), "project", "grant", "sign", "--workspace-root", str(o.gov), *args]  # 全局 --lang 在子命令前
    rc, out, err = _cli(argv)
    return rc, _quiet(out + err)


def _preview_json(out: str) -> dict:
    start = out.index("{")
    return json.loads(out[start:])


# ===========================================================================
# ① 件①: sign 的 launch_harnesses 缺省推导
# ===========================================================================

def test_item1_sign_auto_derives_pi_from_declared_pi_workstations(owner):
    o = owner
    _declare_execution(o.gov)
    rc, out = _sign(o, confirm=False)  # 预演: 既未给 --launch-harness 也未给 --manual-launch-only
    _show(f"---- ① 预演(自动推导) rc={rc} ----\n{out}")
    assert rc == 0, out
    assert NOTE_ZH in out and "Harness launch: pi" in out, out
    rc, out = _sign(o, confirm=False, lang="en", as_json=True)
    _show(f"---- ① 预演 --lang en --json rc={rc} ----\n{out}")
    assert rc == 0, out
    view = _preview_json(out)
    assert view["block"]["launch_harnesses"] == ["pi"] and view["notes"] == [NOTE_EN], view["notes"]
    assert not CJK.search(view["notes"][0]), view["notes"][0]
    assert _signed_launch(o.gov) is None, "预演零写入"
    rc, out = _sign(o)  # 确认经门签发并落账: 输出注明, 授权记录 launch_harnesses = [pi]
    _show(f"---- ① --confirm(自动推导) rc={rc} ----\n{out}")
    assert rc == 0 and NOTE_ZH in out and f"wrote 5_tasks/authorizations/{AUTH}/r0001.md" in out, out
    assert _signed_launch(o.gov) == ["pi"]


def test_item1_explicit_flags_win_mutex_is_usage_error_extend_unchanged(owner):
    o = owner
    _declare_execution(o.gov)
    auth_dir = o.gov / "5_tasks" / "authorizations" / AUTH
    rc, out = _sign(o, "--launch-harness", "pi", "--manual-launch-only", confirm=False)
    _show(f"---- ① 互斥(预演) rc={rc} ----\n{out}")
    assert rc == 2 and "--manual-launch-only 与 --launch-harness 互斥" in out and "未写入" in out, out
    rc, out = _sign(o, "--launch-harness", "pi", "--manual-launch-only", confirm=True)
    _show(f"---- ① 互斥(--confirm) rc={rc} ----\n{out}")
    assert rc == 2 and not auth_dir.exists() and f224.OwnerGate.calls == [], (out, f224.OwnerGate.calls)  # 零写入、不触门
    rc, out = _sign(o, "--manual-launch-only", confirm=False, lang="en", as_json=True)
    assert rc == 0, out
    view = _preview_json(out)
    assert view["block"]["launch_harnesses"] == [] and view["notes"] == [], view["notes"]  # 显式只手工: 不推导、无注记
    rc, out = _sign(o, "--manual-launch-only", confirm=False)
    assert rc == 0 and NOTE_ZH not in out and "Harness launch: none (manual /go only)" in out, out
    rc, out = _sign(o, "--manual-launch-only")
    _show(f"---- ① --manual-launch-only --confirm rc={rc} ----\n{out}")
    assert rc == 0 and NOTE_ZH not in out and f"wrote 5_tasks/authorizations/{AUTH}/r0001.md" in out, out
    assert _signed_launch(o.gov) == []
    rc, out = _sign(o, "--launch-harness", "pi", confirm=False)
    assert rc == 0 and NOTE_ZH not in out and "Harness launch: pi" in out, out  # 显式给 = 原样, 不注明推导
    rc, out = _auth_cli(o, "extend", "--launch-harness", "pi")
    assert rc == 0, out
    assert _signed_launch(o.gov) == ["pi"]  # extend 并入显式增量
    rc, out = _auth_cli(o, "extend")
    assert rc == 0, out
    assert _signed_launch(o.gov) == ["pi"]  # extend 不给旗标 = 保留既有值, 不推导
    rc, out = _auth_cli(o, "extend", "--manual-launch-only", confirm=False)
    _show(f"---- ① extend --manual-launch-only rc={rc} ----\n{out}")
    assert rc == 2 and "unrecognized arguments" in out, out  # 旗标只在 sign


def test_item1_no_execution_section_keeps_empty_and_invalid_execution_refuses(owner):
    o = owner
    rc, out = _sign(o, confirm=False, as_json=True)
    _show(f"---- ① 未声明 execution 预演 rc={rc} ----\n{out}")
    assert rc == 0, out
    view = _preview_json(out)
    assert view["block"]["launch_harnesses"] == [] and view["notes"] == [], view["notes"]  # 存量行为: 无声明 = [](F224/F296 同)
    _declare_execution(o.gov, auditor=EXEC)  # 形不合: 审计与执行者同一实例
    rc, out = _sign(o, confirm=False)
    _show(f"---- ① execution 形不合 预演 rc={rc} ----\n{out}")
    assert rc == 1 and "execution 声明不合" in out and "EXECUTION_DECLARATION_INVALID" in out and "未写入" in out, out
    assert _signed_launch(o.gov) is None
    rc, out = _sign(o, "--launch-harness", "pi", confirm=False)
    assert rc == 0, out  # 显式给旗标 = 不经推导
    rc, out = _sign(o, "--manual-launch-only", confirm=False)
    assert rc == 0, out


def test_item1_rule_declared_in_schema_en_zero_cjk():
    verbs = json.loads((REPO_ROOT / "schema" / "verbs.schema.json").read_text(encoding="utf-8"))["verbs"]
    rule = verbs["lybra_project_authorization"]["launch_harnesses_default"]
    assert not CJK.search(rule["description"]) and rule["derived_harness"] == "pi" and rule["opt_out_flag"] == "--manual-launch-only", rule
    assert rule["trigger_keys"] == ["auditor", "pi_executor"] and rule["empty_when_undeclared"] == []
    assert not CJK.search(verbs["lybra_loop"]["launch"]["launch_grant_fix"]["description"])
    texts = json.loads((REPO_ROOT / "schema" / "config.schema.json").read_text(encoding="utf-8"))["owner_texts"]["project_grant_launch"]["texts"]
    assert sorted(texts) == ["en", "zh"] and sorted(texts["zh"]) == sorted(texts["en"])
    ph = lambda s: sorted(set(re.findall(r"\{(\w+)\}", s)))  # noqa: E731
    for key, en in texts["en"].items():
        assert not CJK.search(en), (key, en)
        assert ph(texts["zh"][key]) == ph(en), key
    step3 = json.loads((REPO_ROOT / "schema" / "config.schema.json").read_text(encoding="utf-8"))["owner_texts"]["onboarding_guide"]["texts"]
    assert "--manual-launch-only" in step3["zh"]["step3"]["purpose"] and "--manual-launch-only" in step3["en"]["step3"]["purpose"]
    assert not CJK.search(step3["en"]["step3"]["purpose"])


# ===========================================================================
# ② 件②: loop 因项目授权缺拉起授权拒绝拉起 → 拒因原文不变, 手工提示附精确补授命令
# ===========================================================================

def _repair_command(o) -> str:
    return (f'lybra project grant extend --workspace-root {o.gov} --launch-harness pi '
            f'--decision-summary "add launch_harness pi for lybra" --confirm')


def _manual_grant_rig(o, monkeypatch: pytest.MonkeyPatch) -> Path:
    """签一份 launch_harnesses = [] 的项目授权(--manual-launch-only)+ pi 卡(执行实例 exec.lybra.test)+ 该实例本机 pi 工位(land 事件)。"""
    rc, out = _sign(o, "--manual-launch-only")
    assert rc == 0 and _signed_launch(o.gov) == [], out
    f224._card(o.gov, TASK, "ota", harness="pi")
    ws = f95._workstation(o.home, o.gov, "f309-executor", "executor", EXEC)
    f95._land(o.gov, EXEC, "executor", ws)
    f95.sync_fixture_workstations(monkeypatch, o.gov, ws)  # F164 章程新鲜度核的夹具(本例在授权核即拒, 走不到拉起)
    return ws


def test_item2_plan_launch_refusal_unchanged_hint_carries_repair_command(owner, monkeypatch):
    o = owner
    ws = _manual_grant_rig(o, monkeypatch)
    policy = ap.load_authorization(o.gov, AUTH)
    assert ap.is_authorization(policy) and policy["launch_harnesses"] == [] and policy["project"] == "lybra"
    plan = plan_launch(o.gov, TASK, policy=policy, no_launch=False, decl=launch_declaration(load_loop_contract()), already_launched=set())
    _show(f"---- ② plan_launch ----\nrefusal={plan.refusal!r}\nmanual_hint={plan.manual_hint!r}")
    assert "launch_harnesses 为空" in plan.refusal and _repair_command(o) not in plan.refusal, plan.refusal  # 拒因原文不变(F95 口径)
    assert plan.manual_hint.startswith(f"请在 {ws} 的 pi 会话敲 /go; "), plan.manual_hint
    assert "项目授权缺拉起授权(launch_harnesses 不含 pi): Owner 补授后重跑 lybra loop 即自动拉起 → " + _repair_command(o) in plan.manual_hint
    monkeypatch.setenv("LYBRA_LANG", "en")  # 无 args 出声点按 resolve_language 取(i18n.voice): 英文补授行零 CJK、命令同一条
    en = ap.launch_grant_fix_hint(policy, "pi")
    _show(f"---- ② en 补授行 ----\n{en}")
    assert en.startswith("The project grant does not allow launching (launch_harnesses lacks pi)") and _repair_command(o) in en, en
    assert not CJK.search(en.split(" → ", 1)[0]), en  # 新 en 文案零 CJK(命令尾部的 Owner 凭据占位 = 既有 render_authorization_command 约定)
    monkeypatch.undo()
    zh = ap.launch_grant_fix_hint(policy, "pi")
    assert zh.startswith("项目授权缺拉起授权") and _repair_command(o) in zh, zh


def test_item2_no_fix_line_for_legacy_envelope_or_missing_harness():
    assert ap.launch_grant_fix_hint(None, "pi") == ""
    assert ap.launch_grant_fix_hint({"policy_id": "env_probe", "launch_harnesses": []}, "pi") == ""  # 旧信封(无 grant_kind)= 出口仍是信封续签
    auth = {ap.GRANT_KIND_KEY: "project_authorization", "governance_root": "/tmp/g", "project": "p", "launch_harnesses": []}
    assert ap.launch_grant_fix_hint(auth, "") == "" and ap.launch_grant_fix_hint(auth, "pi")
    assert ap.launch_grant_fix_hint({**auth, "governance_root": ""}, "pi") == ""
    assert ap.launch_grant_fix_hint(auth, "pi").endswith(
        'lybra project grant extend --workspace-root /tmp/g --launch-harness pi --decision-summary "add launch_harness pi for p" --confirm '
        '--connection-json <Owner 凭据 connection.json>')  # 命令渲染唯一 render_authorization_command(含 Owner 凭据占位)


def test_item2_loop_manual_wait_outputs_repair_command_and_status_hint(owner, monkeypatch):
    o = owner
    _manual_grant_rig(o, monkeypatch)
    calls: list[dict] = []
    waiting: list[dict] = []

    def watch(args, expect_ready, **kwargs):  # 等待中被调(F95 _watch_recorder 同形): 此刻读运行记录 = loop status 运行中所见(current_step.hint)
        calls.append(dict(kwargs))
        rec = next((o.gov / "5_tasks" / "records" / "loop_runs" / TASK).glob("looprun_*.md"))
        waiting.append(read_run(rec, load_loop_contract()["run_record"])["current_step"] or {})
        return 2

    out = io.StringIO()
    res = run_loop(TASK, o.gov, actor=ADV_OTA, out=out, watch=watch, interval=0.05, max_wait=1, max_steps=5)  # ota 车道驱动方 = ADV_OTA
    text = _quiet(out.getvalue())
    _show(f"---- ② loop 原文 exit {res.exit_code} ----\n{text}")
    assert res.exit_code == 3 and calls == [{}], (res.exit_code, calls)  # 未拉起(只经 watch 等)
    wait = [s for s in res.steps if s.kind == "wait"][0]
    assert wait.launch and wait.launch["launched"] is False and "launch_harnesses 为空" in wait.launch["refusal"], wait.launch
    assert "manual: " in text and _repair_command(o) in text, text  # loop 输出的手工行带精确补授命令
    _show(f"---- ② 等待中运行记录 current_step.hint ----\n{waiting[0].get('hint')!r}")
    assert _repair_command(o) in (waiting[0].get("hint") or ""), waiting  # loop status 运行中经 current_step.hint 出声(≤600 字截断内)
    rc, status_out, err = _cli(["loop", "status", "--task-id", TASK, "--workspace-root", str(o.gov), "--json"])
    assert rc == 0 and json.loads(status_out[status_out.index("{"):])["next_action"]["action"] == "advisor_fix", status_out  # 结束后的下一动作照旧(F225 判据, 本卡不改)
