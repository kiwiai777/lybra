"""AIPOS-F174 — 看板只读页: 路线图与验收(里程碑进度 / 偏差 / 逐条标准与证据)、项目接入(接入步骤完成度)、总览导航;
每个需 Owner 动作处给「告诉 <顾问实例>: …」与顾问命令(不放按钮)。

靶场 = 临时 HOME + 临时 home 根(git 仓 + 临时远端裸仓; `lybra project new` 建三个靶场项目):
  P1 = 有路线图(经产品命令 `lybra roadmap add-* --confirm` 写)+ 挂接卡 + 门裁决记录 + 审计报告(带 / 不带运行证据节)+ loop 运行记录
       (charter_checks)+ 接入日志 land 事件(顾问 / 子 agent 执行者 / 审计工位)+ execution / pi_models 声明 + 生效信封;
  P2 = 无路线图、无接入、信封用尽(人肉期接入样本: 只有治理根与卡);
  P3 = project.json status=paused。
卡 / 记录 / 运行记录按声明落点造(record_writer.record_dir / record_file_prefix、loop_run_record.loop_runs_dir、enrollment._trail_line)。
项目名 / 实例名 / 卡号均为靶场值(产品不写死)。看板 = 测试进程内线程起的 ThreadingHTTPServer(测试客户端 urllib), 用完即 shutdown。
全程不读真实凭据、不碰真实治理根、不对真实门写、不起子进程。

验收(卡面 ★验收): ① 三页 HTML 原文断言(进度条数值、偏差条、逐条标准与证据摘录、「告诉顾问」话术与命令、如何开始引导、
接入清单各项状态、总览卡片与链接)② 新路由仅 GET, 其它方法 405 原文, 非登录 302 原文 ⑤ i18n 单通道键齐 + 防碎片化不变量
(③ 真实只读渲染 / ④ 两边基线 / ⑥ 残留进程 由执行体在 RETURN 附原文)。

AIPOS-F314(Phase 5-3): 看板 web.board.app 已随产品仓 web/ 整体删除 —— 本文件原 11 条用例中依赖看板页 / web 源码的 10 条随之移除,
保留 `rig` 靶场夹具(F177 / F229 / F245 的数据层用例复用)与 1 条数据层用例(roadmap_status 证据结构, 与页无关)。
"""
from __future__ import annotations

import json
import re
import socket
import sys
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_aipos_f73d_loop_driver import _write, init_governance_repo  # noqa: E402  — 靶场构件唯一来源
from test_aipos_f171_roadmap_board_readonly import _cli, _git

P1, P2, P3 = "f174-alpha", "f174-beta", "f174-paused"   # 靶场项目名(非真实项目)
ADV1 = f"advisor.{P1}.h1"
ADV1B = f"advisor.{P1}.h2"
EXEC1 = f"exec.{P1}.h1"
AUD1 = f"audit.{P1}.h1"


def _show(text: str) -> None:
    print(text, flush=True)


def _iso(delta_days: float) -> str:
    from tools.aipos_cli.clock import iso_z, utc_now

    return iso_z(utc_now() + timedelta(days=delta_days))


def _day(delta_days: int) -> str:
    from tools.aipos_cli.clock import utc_now

    return (utc_now() + timedelta(days=delta_days)).date().isoformat()


def _card(gov: Path, project: str, state: str, task_id: str, *, created_days_ago: float, **extra) -> None:
    from tools.aipos_cli.record_writer import render_markdown
    from tools.aipos_cli.task_loader import queue_root_for

    meta = {"task_id": task_id, "title": f"{task_id} probe", "project": project, "status": state, "task_mode": "code",
            "created_by": extra.pop("created_by", ADV1), "created_at": _iso(-created_days_ago), **extra}
    _write(queue_root_for(gov) / state / f"{task_id.lower()}.md", render_markdown(meta, f"# {task_id}\n"))


def _verdict(gov: Path, task_id: str, verdict: str, *, report_text: str, days_ago: float) -> str:
    from tools.aipos_cli.record_writer import record_dir, record_file_prefix, render_markdown

    ref = f"out/audit/{task_id}R/RETURN.md"
    _write(gov / ref, report_text)
    vid = f"{record_file_prefix('audit_verdicts')}_{task_id}_probe"
    _write(record_dir(gov, "audit_verdicts", task_id) / f"{vid}.md", render_markdown(
        {"record_type": "audit_verdict_record", "verdict_id": vid, "verdict": verdict, "reviewed_task_id": task_id,
         "audit_task_id": f"{task_id}R", "verdict_at": _iso(-days_ago), "evidence_refs": [ref]}, "# verdict\n"))
    return vid


def _report(with_evidence: bool) -> str:
    from tools.aipos_cli.artifact_ingest import runtime_evidence_declaration

    decl = runtime_evidence_declaration()
    body = "---\nverdict: PASS\n---\n# audit\n\n## 一句话结论\n通过\n"
    if with_evidence:
        body += (f"\n## {decl['section_heading']}\n\n```{decl['block_language']}\n"
                 '[{"command": "pytest -q tests/test_probe.py", "worktree": "/w/K-1R", "exit_code": 0, '
                 '"log_excerpt": "3 passed in 0.12s"}]\n```\n')
    return body


def _policy(gov: Path, pid: str, *, who: str, max_tasks: int, used: int, days_left: float) -> None:
    from tools.aipos_cli.autonomy_policy import build_autonomy_policy_markdown

    _write(gov / "5_tasks" / "policies" / f"{pid}.md", build_autonomy_policy_markdown(
        policy_id=pid, agent_or_role=who, active_from=_iso(-2), expires_at=_iso(days_left), max_tasks=max_tasks,
        owner_approval_ref=f"fixture-{pid}", task_selector_task_mode="code"))
    for i in range(used):
        _write(gov / "5_tasks" / "records" / "claims" / f"T-{pid}-{i}" / "claim.md",
               f"---\nrecord_type: claim_record\nautonomy_mode: PreAuthorized\nowner_policy_ref: {pid}\n---\n")


def _land(gov: Path, project: str, *, role: str, instance: str, reason: str) -> None:
    from tools.aipos_cli.enrollment import _trail_line, _write_trail_line, enrollment_trail_path

    _write_trail_line(enrollment_trail_path(gov), _trail_line(action="land", code_id=f"enroll_{instance.replace('.', '_')}", role=role,
                                                              instance=instance, project=project, by="(agent-enroll)", reason=reason))


def _set_project_json(gov: Path, **values) -> None:
    from tools.aipos_cli.workspace_config import project_json_path

    path = project_json_path(gov)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(values)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_record(gov: Path, task_id: str, checks: list[dict]) -> None:
    from tools.aipos_cli.loop_driver import load_loop_contract
    from tools.aipos_cli.loop_run_record import loop_runs_dir, run_record_declaration
    from tools.aipos_cli.record_writer import render_markdown

    decl = run_record_declaration(load_loop_contract())
    meta = {"record_type": decl["record_type"], "run_id": f"looprun_{task_id}_probe", "task_id": task_id, "status": "ended",
            "started_at": _iso(-1), "end_reason": "probe", "charter_checks": checks}
    _write(loop_runs_dir(gov, task_id) / f"looprun_{task_id}_20261016T000000Z_1.md", render_markdown(meta, "# run\n"))


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("LYBRA_HOME_ROOT", "LYBRA_ACTIVE_PROJECT", "LYBRA_GATE_URL", "LYBRA_CONNECTION_JSON", "AIPOS_WORKSPACE_ROOT",
                "LYBRA_WORKSPACE_ROOT", "LYBRA_DRIVER_INSTANCE", "USER"):
        monkeypatch.delenv(var, raising=False)
    hroot = home / "lybra-home"
    for name in (P1, P2, P3):
        rc, out, err = _cli("project", "new", name, "--home-root", str(hroot), "--actor", ADV1)
        assert rc == 0, out + err
    init_governance_repo(hroot)
    g1, g2, g3 = hroot / P1, hroot / P2, hroot / P3
    roadmap = [
        ("add-milestone", "--id", "M1", "--lane", "core", "--title", "核心链路可交付", "--status", "active", "--target-date", _day(-3)),
        ("add-criterion", "--milestone", "M1", "--id", "C1", "--statement", "接口单测全绿", "--verify", "auto"),
        ("add-criterion", "--milestone", "M1", "--id", "C2", "--statement", "导出文件可下载", "--verify", "artifact"),
        ("add-criterion", "--milestone", "M1", "--id", "C3", "--statement", "错误码文档齐", "--verify", "auto"),
        ("add-milestone", "--id", "W1", "--lane", "web", "--title", "页面可浏览", "--status", "planned"),
        ("add-criterion", "--milestone", "W1", "--id", "W1C1", "--statement", "首页渲染测试绿", "--verify", "auto"),
    ]
    for argv in roadmap:
        rc, out, err = _cli("roadmap", argv[0], "--workspace-root", str(g1), *argv[1:], "--confirm", "--actor", ADV1)
        assert rc == 0, f"{argv}\n{out}{err}"
    from tools.aipos_cli.artifact_ingest import runtime_evidence_declaration

    evidence = {runtime_evidence_declaration()["card_field"]: {"required": True, "commands": ["pytest -q tests/test_probe.py"]}}
    # K-1: 结案 PASS + 运行证据节 → C1 满足; K-2: 结案 PASS, C2 verify=artifact 未声明产物 → 未验证(AIPOS-F175); C3 无卡 → 无卡覆盖(严重); M1 逾期(严重)
    _card(g1, P1, "completed", "K-1", created_days_ago=6, milestone="M1", criteria=["C1"], completed_at=_iso(-1), **evidence)
    vid1 = _verdict(g1, "K-1", "PASS", report_text=_report(True), days_ago=1)
    _card(g1, P1, "completed", "K-2", created_days_ago=6, milestone="M1", criteria=["C2"], completed_at=_iso(-1))
    _verdict(g1, "K-2", "PASS", report_text=_report(False), days_ago=1)
    _card(g1, P1, "claimed", "K-3", created_days_ago=1, milestone="W1", criteria=["W1C1"], claimed_at=_iso(-1), created_by=ADV1B)
    _card(g1, P1, "pending", "K-4", created_days_ago=0)  # AIPOS-F181: created after the roadmap (counts as unlinked)
    # 接入: 顾问 + 子 agent 执行者 + 审计工位(本机, 无 host = 缺省本机); 执行方式 + pi 模型声明; 审计工位一次章程核对记录(fresh)
    _land(g1, P1, role="advisor", instance=ADV1, reason=f"workstation={tmp_path / 'ws-adv'} files=['connection.json']")
    _land(g1, P1, role="executor", instance=EXEC1, reason="host=h1 mode=subagent harness=claude-code files=['connection.json']")
    _land(g1, P1, role="auditor", instance=AUD1, reason=f"workstation={tmp_path / 'ws-aud'} files=['connection.json']")
    _set_project_json(g1, execution={"default_mode": "subagent", "subagent_executor": EXEC1, "auditor": AUD1, "pi_executor": None,
                                     "pi_allowed_task_modes": [], "pi_models": {"default": "probe/model-x", "owner_ref": "fixture owner ref"}})
    _run_record(g1, "K-1", [{"card": "K-1R", "instance": AUD1, "workstation": str(tmp_path / "ws-aud"), "outcome": "fresh",
                             "repair_command": "lybra sync --dry-run", "detail": "fresh: probe", "at": _iso(-1)}])
    _policy(g1, "pol_alpha_loop_1", who=ADV1, max_tasks=40, used=2, days_left=20)
    # P2: 人肉期样本 —— 无路线图、无接入登记、信封用尽、一张在途卡
    _card(g2, P2, "claimed", "B-1", created_days_ago=3, claimed_at=_iso(-3))
    _policy(g2, "pol_beta_loop_1", who=f"advisor.{P2}.h1", max_tasks=2, used=2, days_left=10)
    _set_project_json(g3, status="paused")
    _git(hroot, "add", "-A")
    _git(hroot, "commit", "-q", "-m", "fixture: cards + gate records + enrollment")
    return {"home": hroot, "g1": g1, "g2": g2, "g3": g3, "tmp": tmp_path, "vid1": vid1}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


def _request(b, path: str, method: str = "GET", *, cookie: bool = True) -> tuple[int, str, dict]:
    data = b"{}" if method != "GET" else None
    req = urllib.request.Request(b["base"] + path, data=data, method=method, headers={"Content-Type": "application/json"})
    if cookie:
        req.add_header("Cookie", b["cookie"])
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers)


def _section(page: str, start_marker: str, end_tag: str) -> str:
    start = page.index(start_marker)
    return page[start:page.index(end_tag, start) + len(end_tag)]


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


# ===========================================================================
# ① 路线图与验收页
# ===========================================================================


# ===========================================================================
# ① 项目接入页
# ===========================================================================

def _items(page: str, project: str) -> dict[str, str]:
    sec = _section(page, f'<section class="rp-ob-project" id="{project}"', "</section>")
    return {m.group(1): m.group(0) for m in re.finditer(r'<li class="rp-ob-item[^"]*" data-item="(\w+)".*?</li>(?=<li class="rp-ob-item|</ol>)',
                                                         sec, re.S)}


# ===========================================================================
# ① 总览页
# ===========================================================================


# ===========================================================================
# ② 仅 GET / 405 / 302 / 零写入
# ===========================================================================


# ===========================================================================
# ⑤ i18n 单通道 + 防碎片化不变量
# ===========================================================================


def test_item5_card_evidence_shared_by_verify_and_page(rig):
    from tools.aipos_cli.roadmap_drift import roadmap_status

    view = roadmap_status(rig["g1"], project=P1)
    crit = {c["id"]: c for m in view["milestones"] for c in m["criteria"]}
    ev = crit["C1"]["evidence"][0]
    _show(f"[⑤·C1 证据(随行带出)] {json.dumps(ev, ensure_ascii=False)}")
    assert crit["C1"]["satisfied"] and ev["verdict"] == "PASS" and ev["evidence"][0]["exit_code"] == 0 and ev["evidence_required"] is True
    assert crit["C2"]["evidence"][0]["evidence"] is None and crit["C3"]["evidence"] == []
