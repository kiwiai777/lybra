#!/usr/bin/env python3
"""AIPOS-F95 夹具: 假 harness(替身 `pi -p {kickoff} --mode json`; 禁起真实 pi 会话)。

调用: `python3 tests/fake_harness.py <kickoff>`(cwd = 工位目录, 由 lybra loop 按测试声明的 launch 模板拉起)。
行为由环境变量选择(按卡角色分开: 卡号以 R / R<轮次> 结尾 = 审计卡, AIPOS-F112 复审轮 R2/R3… 同):
  FAKE_EXEC_MODE / FAKE_AUDIT_MODE ∈
    work    吐 pi-json 事件 → 按 kickoff 干活(执行卡: 工作树提交 + Return; 审计卡: 审计报告)→ 写 pi 会话记录 → 退出 0
    linger  同 work 但写完产物不退出(验产物就绪后宽限期满终止进程组)
    hang    吐事件后挂起, 另起一个孙进程同挂(验超时/信号杀整组); 忽略 SIGTERM(验 SIGKILL 升级)
    early   往 stderr 写几行后 exit 7(验早退 exit 3 附 stderr 末尾)
    stop    AIPOS-F171B: 只发一条纯文字(「let me poll」)即 exit 0、不写产物(半途停笔; 验同会话续接用尽 → 早退)
    stop_once  AIPOS-F171B: 首次(FAKE_PI_RESUMES=0)同 stop, 同会话续接时(FAKE_PI_RESUMES≥1, 假 pi 设)同 work
    sha_typo_once  AIPOS-F180B (audit card only): first run writes the report with commit_sha missing 3 middle chars (the
                   F180R shape); on a same-session resume it rewrites only the header commit_sha to the tip
    sha_typo   AIPOS-F180B: first run as sha_typo_once; on resume rewrites the header with another wrong value (tip[:38])
    sha_stay   AIPOS-F180B: first run as sha_typo_once; on resume leaves the report untouched and exits 0
    sha_other  AIPOS-F180B: report commit_sha = FAKE_AUDIT_OTHER_SHA (another real commit = audited the wrong product)
    yaml_bad_once  AIPOS-F232 (audit card only): first run writes the report with the AIPOS-F225R header line
                   shape `engine: glm-5.3 (provider: kiwiai)` unquoted (AIPOS-F233: non-free-text key) (PyYAML cannot parse it); on a same-session resume it quotes only
                   that value (header fixed, body / verdict untouched)
    yaml_bad   AIPOS-F232: first run as yaml_bad_once; on resume leaves the report untouched and exits 0
    validate   AIPOS-F196 (executor card only): fixed-candidate validation card (no worktree): run the kickoff's validation-root
               ssh commands (directory-chain init-run, then helper check of the screenshot path), write a fake screenshot into the
               run directory over `ssh <alias>`, copy it to the report slot artifacts/, write RETURN with the product-given values
               (AIPOS-F197: between init-run and the screenshot, deliver the candidate source with the kickoff's command and run the
               kickoff's src-verify; both outputs go to artifacts/commands.txt)
    validate_outputs_once  AIPOS-F204 (executor card only): first run as validate, but the RETURN frontmatter is the LAPIS-VALID1
               shape (outputs list + candidate / tree keys, no commit_sha / tree_hash / branch); on a same-session resume it copies the
               product values out of the resume instruction (FAKE_PI_PROMPT, `key = value(`) and rewrites only the frontmatter
    validate_outputs       AIPOS-F204: first run as validate_outputs_once; on resume rewrites the frontmatter still wrong (adds a key)
    docs       AIPOS-F197 (executor card only): governance-root-only card (no worktree): write a doc into the report slot artifacts/
               named by the kickoff's「产物落点」and a RETURN whose frontmatter `outputs` lists it (no branch keys)
    fixed_release  AIPOS-F317 (executor card only): fixed-release zero-commit card (task_mode config, lane.repo = product repo, card branch
               with zero commits): write the gate-side release records bound to the kickoff's candidate (plan event + production deployment
               record, through the product's real writers imported from FAKE_PRODUCT_REPO), release-evidence.txt in the report slot artifacts/
               and a RETURN with the product-given branch keys; nothing is committed on the card branch. Variants: fixed_release_no_deploy
               (plan only), fixed_release_rolled_back (plan + deployment + rollback event), fixed_release_bad_sha / fixed_release_bad_tree
               (RETURN commit_sha / tree_hash = FAKE_OTHER_SHA, another real commit / its tree)
    docs_program_once  AIPOS-F236 (executor card only): first run as docs plus a 300-line program (shebang, executable bit, no
               extension) in the report slot artifacts/ (config / docs card program guard rejects the return); on a same-session resume
               (FAKE_PI_RESUMES >= 1) it checks the resume instruction names the rejection, moves the program out of the slot and
               rewrites RETURN
    docs_program       AIPOS-F236: first run as docs_program_once; on resume leaves everything untouched and exits 0
    docs_cred_once     AIPOS-F239 (executor card only): first run as docs, but RETURN carries a plaintext password line (an obviously
               fake value built at run time, see fake_secret()); on a same-session resume it checks the resume instruction names
               INGEST_CREDENTIAL_IN_ARTIFACT and does NOT echo the value, then swaps the value for a placeholder and notes where the
               credential lives (git-ignored private dir); the verification conclusion is kept
    docs_cred          AIPOS-F239: first run as docs_cred_once; on resume leaves everything untouched and exits 0
    cred_once          AIPOS-F239 (audit card only): first run as work, but the audit report carries a plaintext Bearer header line; on a
               same-session resume it checks the instruction (category named, value not echoed) and swaps the value for [已打码]
    cred_stay          AIPOS-F239: first run as cred_once; on resume leaves the report untouched and exits 0
    docs_same_round    AIPOS-F238 (executor card only; HCQT-85 shape): first run as docs_program_once, the RETURN body also names the
               wrong verification target (web login) and carries a test credential. Resume with the plain fix-the-artifacts instruction
               (before the advisor's same-round review) = left untouched (exit 0); resume with the same-round instruction (FAKE_PI_PROMPT
               names the rejection and every point in FAKE_SAME_ROUND_EXPECT, `|`-separated) = rewrite RETURN per the points (credential
               redacted, maintenance interface as the verification target) but keep the program (the re-submission is refused again);
               the next fix-the-artifacts resume after that = move the program out of the slot and rewrite RETURN
    evidence_once  AIPOS-F241 (audit card only; LAPIS-CLTOOL4R shape): first run writes the PASS report without the「独立运行证据」
               section (runtime evidence rejected); when the instruction (same-session resume FAKE_PI_PROMPT, or a fresh kickoff carrying the
               supplement-only note) lists the commands to supplement (lines `- <backticked command>`), it runs each one (`cd <W> && X` = X with
               cwd W, recorded run-long style as command X + worktree W) and appends only the evidence section (verdict / body untouched)
    evidence_bad   AIPOS-F241: as evidence_once, but the supplemented entry records X with an extra argument (still unequal = rejected again)
    evidence_stay  AIPOS-F241: as evidence_once, but on the supplement instruction leaves the report untouched and exits 0
    hang_sim   AIPOS-F231: 同 hang, 另起一个脱离本进程组(新会话)的「伪模拟器」进程, cwd = FAKE_SIM_DIR(本卡验证根 run 目录; 验停线按
               run 目录归属清理组外进程)
    provider_401 / provider_429 / length   AIPOS-F231: 写一份 pi 会话记录(文件名 <时刻>_<FAKE_PI_SESSION_ID>.jsonl, 与真实 pi 同形)
               末条助手消息 stopReason=error + errorMessage「401: …」/「429: …」, 或 stopReason=length(本轮输入 = usage.input +
               cacheRead), 不写产物即 exit 0(验早退真实原因 / 退避重试 / 超窗口不续接)
    provider_429_once   AIPOS-F231: 首次同 provider_429, 同会话续接时(FAKE_PI_RESUMES≥1)同 work(验退避重试后完成)
    run_length / run_length_once   AIPOS-F240: 写一份运行中上下文累积超限的 pi 会话记录(首轮输入 9453 词元; 中间整文件读入 read 31500 字 /
               bash 32500 字的工具结果; 末条助手消息 stopReason=length, 输入 3338 + 93568; 其后一条 compaction 记录 = pi 退出前已压缩),
               不写产物即 exit 0; _once = 同会话续接时(FAKE_PI_RESUMES≥1)同 work(验压缩后同会话续接完成)
    run_length_nocompact / run_length_nocompact_once   AIPOS-F240: 同 run_length 但压缩记录在超限之前(中途自动压缩, 摘要含一行凭据字样),
               超限之后无压缩; _once = 新会话开工稿含「上次运行摘要」时同 work(验无压缩 → 新会话附摘要重拉完成)
    wrong_base AIPOS-F275 (executor card only): first launch = another lane lands on the product repo main (FAKE_MAIN_REPO) and then
               work (card branch now behind main = the gate refuses the return BRANCH_WRONG_BASE); a relaunch whose kickoff carries the
               「返工要点」section = follow it: merge main into the card branch in the worktree, rewrite RETURN commit_sha / tree_hash to
               the new tip (written to .tmp then renamed); each relaunch kickoff is kept as <卡号>.kickoff.relaunch<k>
    wrong_base_nofix   AIPOS-F275: first launch as wrong_base; on a relaunch it does NOT merge main (commits another change on the card
               branch only) and rewrites RETURN to that tip (still behind main = refused again)
    merge_conflict     AIPOS-F278 (executor card only): first launch = work (no other lane; the test's finalize double makes main change the
               same file after the audit PASS = finalize MERGE_CONFLICT); a relaunch carrying the「返工要点」section = merge main into the
               card branch in the worktree, resolve the conflict by the card's intent (keep the card side of each conflicted file), commit
               the merge and rewrite RETURN commit_sha / tree_hash to the new tip (.tmp then renamed)
    merge_conflict_nofix   AIPOS-F278: first launch as merge_conflict; on a relaunch as wrong_base_nofix (no merge, touch commit only)
    slow_work / slow_die / slow_stuck   AIPOS-F348: keeps printing events for FAKE_SLOW_SECONDS (a closed pipe ends it, like the real one), then
               slow_work = work and exit 0; slow_die = exit 9 without a report; slow_stuck = starts one command (FAKE_COMMAND, run by sh)
               as a tool call, prints nothing while it runs, and once that command is gone reports the tool error and does the work
  审计卡: 开工提示给出 `- outputs_digest: <值>(` (AIPOS-F197 被审卡只写治理根)= 报告写 verdict + outputs_digest(照抄), 否则写被审 tip
  FAKE_HARNESS_LOG: 目录; 收到的 argv[1](kickoff)按字节原样落 <卡号>.kickoff, cwd 落 <卡号>.cwd(供逐字节比对)
事件里故意含一行凭据字样、一个未知事件类型、一行非 JSON(验汇总隐去/计数不刷屏)。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def git(cwd: str, *argv: str) -> str:
    return subprocess.run(["git", "-c", "user.name=fake", "-c", "user.email=fake@fake", *argv], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def frontmatter(meta: dict, body: str) -> str:
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in meta.items()) + "---\n" + body


def field(kickoff: str, label: str) -> str:
    match = re.search(rf"^{re.escape(label)}: (.+)$", kickoff, re.M)
    if not match:
        raise SystemExit(f"fake_harness: kickoff 缺「{label}」")
    return match.group(1).strip()


GAP_MARK = "没有说明要求 "


def answer_requirements(report: Path) -> None:
    """AIPOS-F335: 照开工提示逐条答编号要求(没有该行 = 旧卡, 不加)。FAKE_SKIP_IDS = 首次漏答的编号; FAKE_SKIP_STAY = 续接补答也不补。"""
    prompt = os.environ.get("FAKE_PI_PROMPT") or ""
    gap = re.search(rf"{GAP_MARK}([^\s。]+)。", prompt)
    asked = gap or re.search(r"要求 (\S+): 报告正文每条以编号起行", sys.argv[1])
    if not asked or (gap and os.environ.get("FAKE_SKIP_STAY")):
        return
    skip = set() if gap else set(filter(None, os.environ.get("FAKE_SKIP_IDS", "").split(",")))
    text = report.read_text(encoding="utf-8").rstrip("\n")
    lines = [f"- {rid}: 已完成(假 harness 逐条说明)" for rid in asked.group(1).split("、") if rid not in skip]
    report.write_text(text + "\n\n## 逐条结果\n" + "\n".join(lines) + "\n", encoding="utf-8")


def pi_session(report: Path, model: str) -> None:
    """模拟 pi 会话记录(产品按 card.schema session_record_locators 取运行时模型)。"""
    answer_requirements(report)
    cwd = os.getcwd()
    path = Path(os.environ["HOME"]) / ".pi" / "agent" / "sessions" / ("--" + cwd.strip("/").replace("/", "-") + "--") / "fake.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "session", "version": 3, "id": "fake", "cwd": cwd},
        {"type": "model_change", "provider": "fake", "modelId": model},
        {"type": "message", "message": {"role": "assistant", "provider": "fake", "model": model, "content": [
            {"type": "toolCall", "id": "c1", "name": "write", "arguments": {"path": str(report), "content": "..."}}]}},
    ]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in lines) + "\n")


def provider_session(mode: str) -> None:
    """AIPOS-F231: 模拟 pi 早退的会话记录(真实形: ~/.pi/agent/sessions/--<cwd>--/<时刻>_<会话 id>.jsonl)。"""
    sid = os.environ.get("FAKE_PI_SESSION_ID") or "no-session"
    cwd = os.getcwd()
    path = Path(os.environ["HOME"]) / ".pi" / "agent" / "sessions" / ("--" + cwd.strip("/").replace("/", "-") + "--") / f"2026-10-25T00-00-00-000Z_{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "length":
        last = {"role": "assistant", "provider": "kiwiai", "model": "qwen3.7-plus", "stopReason": "length", "errorMessage": None,
                "usage": {"input": 4725, "output": 1, "cacheRead": 93568}, "content": [{"type": "thinking", "thinking": ""}]}
    else:
        code = "401" if mode == "provider_401" else "429"
        text = ("invalid access token or token expired" if code == "401" else "usage allocated quota exceeded. please try again later")
        last = {"role": "assistant", "provider": "kiwiai", "model": "qwen3.7-plus", "stopReason": "error",
                "errorMessage": f'{code}: {{"message":"litellm.BadRequestError: OpenAIException - {text}","code":"{code}"}}',
                "usage": {"input": 0, "output": 0, "cacheRead": 0}, "content": []}
    lines = [{"type": "session", "version": 3, "id": sid, "cwd": cwd},
             {"type": "model_change", "provider": "kiwiai", "modelId": "qwen3.7-plus"},
             {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "kickoff"}]}},
             {"type": "message", "message": last}]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x) for x in lines) + "\n")


def run_overflow_session(compaction_after: bool) -> None:
    """AIPOS-F240: 模拟运行中上下文累积超限的 pi 会话记录(真实形同 HCQT-86: 首轮小、整文件读入大材料、末轮 stopReason=length、compaction)。"""
    sid = os.environ.get("FAKE_PI_SESSION_ID") or "no-session"
    cwd = os.getcwd()
    path = Path(os.environ["HOME"]) / ".pi" / "agent" / "sessions" / ("--" + cwd.strip("/").replace("/", "-") + "--") / f"2026-10-26T00-00-00-000Z_{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    def assistant(stop: str, inp: int, cache: int, tool: str) -> dict:
        return {"type": "message", "message": {"role": "assistant", "provider": "kiwiai", "model": "qwen3.7-plus", "stopReason": stop,
                                               "usage": {"input": inp, "output": 1 if stop == "length" else 64, "cacheRead": cache},
                                               "content": [{"type": "toolCall", "id": "c", "name": tool, "arguments": {"path": "big.txt"}}]}}

    def result(tool: str, chars: int) -> dict:
        return {"type": "message", "message": {"role": "toolResult", "toolCallId": "c", "toolName": tool, "isError": False,
                                               "content": [{"type": "text", "text": "协" * chars}]}}

    summary = ("## Goal\n补正 BLE 管理升降结论\n## Progress\n已读 PDF p9-11 / p14 / p32(要点见草稿笔记)\n"
               "api token: fixture-not-a-secret-value\n## Next\n只读 iOS 源码 FEE2 帧段")
    compaction = {"type": "compaction", "id": "cmp1", "summary": summary, "tokensBefore": 96907, "details": {"readFiles": ["big.txt"]}}
    lines = [{"type": "session", "version": 3, "id": sid, "cwd": cwd},
             {"type": "model_change", "provider": "kiwiai", "modelId": "qwen3.7-plus"},
             {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "kickoff"}]}},
             assistant("toolUse", 9453, 0, "read"), result("read", 31500)]
    if not compaction_after:
        lines.append(compaction)
    lines += [assistant("toolUse", 3000, 40000, "bash"), result("bash", 32500), assistant("length", 3338, 93568, "read")]
    if compaction_after:
        lines.append(compaction)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n")


def reviewed_of(task_id: str) -> str | None:
    """审计轮卡号(<被审卡>R / <被审卡>R2 …, 默认声明序列)→ 被审卡号; 非审计卡 = None。"""
    match = re.match(r"^(.+?)R(\d*)$", task_id, re.I)
    return match.group(1) if match and match.group(2) != "1" else None


def do_work(task_id: str, kickoff: str, sha: str | None = None) -> None:
    report = Path(field(kickoff, "报告落点"))
    digest = re.search(r"^- outputs_digest: ([0-9a-f]{64})\(", kickoff, re.M)
    if reviewed_of(task_id) and digest:
        # AIPOS-F197: 被审卡只写治理根 = 报告绑产品给出的产出清单指纹(照抄)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(frontmatter({"task_id": task_id, "reviewed_task_id": reviewed_of(task_id), "verdict": "PASS",
                                       "outputs_digest": digest.group(1)},
                                      "# 审计报告\n\n## 一句话结论\n产出清单逐项复核通过(假 harness)。\n"), encoding="utf-8")
        pi_session(report, "fake-audit-model")
        emit({"type": "tool_execution_end", "toolCallId": "t2", "toolName": "write", "isError": False, "result": {"content": []}})
        return
    if reviewed_of(task_id):
        tip = re.search(r"^- commit_sha: ([0-9a-f]{40})\(", kickoff, re.M)
        if not tip:
            raise SystemExit("fake_harness: 审计 kickoff 缺被审 tip 实值")
        emit({"type": "tool_execution_start", "toolCallId": "t2", "toolName": "read", "args": {"path": field(kickoff, "任务卡路径")}})
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(frontmatter({"task_id": task_id, "reviewed_task_id": reviewed_of(task_id), "verdict": "PASS",
                                       "commit_sha": sha or tip.group(1)},
                                      "# 审计报告\n\n## 一句话结论\n逐条复核通过(假 harness)。\n\n## 证据\n- 夹具绿\n"), encoding="utf-8")
        pi_session(report, "fake-audit-model")
    else:
        worktree = field(kickoff, "工作树路径")
        rel = f"tests/test_{task_id.lower().replace('-', '_')}.py"
        Path(worktree, rel).parent.mkdir(parents=True, exist_ok=True)
        Path(worktree, rel).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        emit({"type": "tool_execution_start", "toolCallId": "t2", "toolName": "bash", "args": {"command": f"git -C {worktree} commit -m work\nsecond line"}})
        code = Path(worktree) / "tools" / "aipos_cli" / f"{task_id.lower().replace('-', '_')}.py"  # AIPOS-F336: a tests-only card is not audited
        code.parent.mkdir(parents=True, exist_ok=True)
        code.write_text("VALUE = 1\n", encoding="utf-8")
        git(worktree, "add", rel, str(code))
        git(worktree, "commit", "-q", "-m", f"{task_id}: work (fake harness)")
        sha, tree = git(worktree, "rev-parse", "HEAD"), git(worktree, "rev-parse", "HEAD^{tree}")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(frontmatter({"commit_sha": sha, "tree_hash": tree, "branch": f"card/{task_id}"},
                                      f"# RETURN — {task_id}\n\n## 一句话结论\n完成(假 harness)。\n\n## 改动清单\n- {rel}\n"), encoding="utf-8")
        pi_session(report, "fake-exec-model")
    emit({"type": "tool_execution_end", "toolCallId": "t2", "toolName": "write", "isError": False, "result": {"content": []}})


def slow_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F348: a session that runs longer than whoever started it waits."""
    end = time.monotonic() + float(os.environ.get("FAKE_SLOW_SECONDS", "3"))
    Path(os.environ["FAKE_HARNESS_LOG"], f"{task_id}.pythonpath").write_text(os.environ.get("PYTHONPATH", "(unset)"), encoding="utf-8")
    while time.monotonic() < end:
        emit({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "delta": "x"}})
        time.sleep(0.1)
    if mode == "slow_die":
        sys.stderr.write("fatal: fake session died before writing its report\n")
        return
    if mode == "slow_stuck":
        emit({"type": "tool_execution_start", "toolCallId": "t9", "toolName": "bash", "args": {"command": "secret-argument-not-for-records"}})
        code = subprocess.run(["sh", "-c", os.environ["FAKE_COMMAND"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        emit({"type": "tool_execution_end", "toolCallId": "t9", "toolName": "bash", "isError": code != 0,
              "result": {"content": [{"type": "text", "text": f"command ended with {code}"}]}})
    do_work(task_id, kickoff)
    emit({"type": "agent_end", "messages": []})


RELAUNCH_MARK = "## 返工要点(loop 例行拒自动重拉"


def wrong_base_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F275: 首次 = 他 lane 先合入产品仓 main 再干活(本卡分支落后 main); 带返工要点的重拉 = 按要点在卡工作树合入 main(wrong_base)
    或只在卡分支再提交一笔不合 main(wrong_base_nofix), 再把 RETURN commit_sha / tree_hash 改为新 tip(先写 .tmp 再改名)。
    AIPOS-F278: merge_conflict / merge_conflict_nofix = 首次只干活(不让他 lane 先合入); 重拉 = 合入 main 并按卡意图解冲突 / 同 wrong_base_nofix。"""
    if RELAUNCH_MARK not in kickoff and mode.startswith("merge_conflict"):
        do_work(task_id, kickoff)  # AIPOS-F278: 首次正常干活; 冲突由测试在审计 PASS 后让 main 改同一文件
        return
    if RELAUNCH_MARK not in kickoff:
        repo = os.environ["FAKE_MAIN_REPO"]
        n = len([p for p in Path(repo).glob("other_lane_*.txt")]) + 1
        Path(repo, f"other_lane_{n}.txt").write_text(f"other lane {n}\n", encoding="utf-8")
        git(repo, "add", f"other_lane_{n}.txt")
        git(repo, "commit", "-q", "-m", f"OTHER-{n}: merged first")
        do_work(task_id, kickoff)
        return
    log = os.environ.get("FAKE_HARNESS_LOG")
    if log:
        k = len(list(Path(log).glob(f"{task_id}.kickoff.relaunch*"))) + 1
        Path(log, f"{task_id}.kickoff.relaunch{k}").write_bytes(kickoff.encode("utf-8"))
    worktree = field(kickoff, "工作树路径")
    if mode == "wrong_base":
        emit({"type": "tool_execution_start", "toolCallId": "t3", "toolName": "bash", "args": {"command": "git merge main"}})
        git(worktree, "merge", "--no-edit", "-q", "main")
    elif mode == "merge_conflict":
        emit({"type": "tool_execution_start", "toolCallId": "t3", "toolName": "bash", "args": {"command": "git merge main"}})
        merged = subprocess.run(["git", "-c", "user.name=fake", "-c", "user.email=fake@fake", "merge", "--no-edit", "-q", "main"],
                                cwd=worktree, capture_output=True, text=True)
        if merged.returncode != 0:  # 冲突按卡意图解: 冲突文件保留卡分支一侧, 再提交合并
            conflicted = git(worktree, "diff", "--name-only", "--diff-filter=U").split()
            if not conflicted:
                raise SystemExit(f"fake_harness: git merge main failed without conflicts: {merged.stderr}")
            git(worktree, "checkout", "--ours", "--", *conflicted)
            git(worktree, "add", "--", *conflicted)
            git(worktree, "commit", "-q", "--no-edit")
    else:
        rel = f"tests/nofix_{task_id.lower().replace('-', '_')}.txt"  # 车道内(卡面 tests/), 只为换 tip
        Path(worktree, rel).write_text(f"{time.time()}\n", encoding="utf-8")
        git(worktree, "add", rel)
        git(worktree, "commit", "-q", "-m", f"{task_id}: touch without merging main (fake harness)")
    sha, tree = git(worktree, "rev-parse", "HEAD"), git(worktree, "rev-parse", "HEAD^{tree}")
    report = Path(field(kickoff, "报告落点"))
    body = report.read_text(encoding="utf-8").split("---\n", 2)[2]
    tmp = report.with_name(report.name + ".tmp")
    tmp.write_text(frontmatter({"commit_sha": sha, "tree_hash": tree, "branch": f"card/{task_id}"},
                               body + f"\n## 合入基线\n- 按返工要点处理({mode}), 新 tip {sha}\n"), encoding="utf-8")
    tmp.replace(report)
    emit({"type": "tool_execution_end", "toolCallId": "t3", "toolName": "write", "isError": False, "result": {"content": []}})


def do_validate(task_id: str, kickoff: str) -> None:
    """AIPOS-F196: validation card (fixed candidate, no worktree) driven only by the product kickoff text."""
    report = Path(field(kickoff, "报告落点"))
    values = dict(re.findall(r"^- (commit_sha|tree_hash|branch): (\S+?)\(", kickoff, re.M))
    alias = re.search(r"ssh 别名 = (\S+?), ", kickoff).group(1)
    run_dir = re.search(r"本次只写 `([^`]+)`", kickoff).group(1)
    init = re.search(r"在治理根所在机运行 `([^`]+)`\(helper 由产品给出", kickoff).group(1)
    check = re.search(r"每次写前在治理根所在机运行 `([^`]+)`", kickoff).group(1)
    log = []
    proc = subprocess.run(["bash", "-c", init], capture_output=True, text=True, timeout=120)
    log.append(f"$ {init}\nexit {proc.returncode}\n{proc.stdout.strip()}{proc.stderr.strip()}")
    if proc.returncode != 0 or not proc.stdout.strip().splitlines()[-1].startswith("INIT_OK"):
        raise SystemExit("fake_harness: init-run failed:\n" + log[-1])
    # AIPOS-F197 件④: 候选源码送达 + 目标主机核树指纹(命令只取自开工提示; 本机形 / ssh 形同一取法)
    src_line = next((ln for ln in kickoff.splitlines() if "② 候选源码送达" in ln), "")
    if src_line:
        deliver = (re.search(r"运行 `([^`]+)`\(只把已提交", src_line) or re.search(r"解到 `[^`]+`: `([^`]+)`; 再核对", src_line)).group(1)
        verify = re.search(r"\): `([^`]+)`; 只认末行 `SRC_OK`", src_line).group(1)
        for label, command in (("deliver", deliver), ("verify", verify)):
            proc = subprocess.run(["bash", "-o", "pipefail", "-c", command], capture_output=True, text=True, timeout=120)
            log.append(f"$ {command}\nexit {proc.returncode}\n{proc.stdout.strip()}{proc.stderr.strip()}")
            if proc.returncode != 0 or (label == "verify" and not proc.stdout.strip().splitlines()[-1].startswith("SRC_OK")):
                raise SystemExit(f"fake_harness: source {label} failed:\n" + log[-1])
    target = f"{run_dir}/screenshot.png"
    command = check.replace("<目标>", target)
    proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=120)
    log.append(f"$ {command}\nexit {proc.returncode}\n{proc.stdout.strip()}{proc.stderr.strip()}")
    if proc.returncode != 0 or "ALLOW" not in proc.stdout:
        raise SystemExit("fake_harness: helper check refused:\n" + log[-1])
    write = f"printf 'fake-png-{task_id}' > {target}"
    proc = subprocess.run(["ssh", alias, write], capture_output=True, text=True, timeout=60)
    log.append(f"$ ssh {alias} {write!r}\nexit {proc.returncode}")
    shot = report.parent / "artifacts" / "screenshot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(Path(target).read_bytes())
    (report.parent / "artifacts" / "commands.txt").write_text("\n\n".join(log) + "\n", encoding="utf-8")
    emit({"type": "tool_execution_start", "toolCallId": "t2", "toolName": "bash", "args": {"command": f"ssh {alias} (validation run)"}})
    report.write_text(frontmatter(values, f"# RETURN — {task_id}\n\n## 一句话结论\n固定候选验证完成(假 harness): 截图见 artifacts/screenshot.png。\n\n"
                                          f"## 证据\n- run 目录 {run_dir}\n- artifacts/commands.txt\n"), encoding="utf-8")
    pi_session(report, "fake-exec-model")
    emit({"type": "tool_execution_end", "toolCallId": "t2", "toolName": "write", "isError": False, "result": {"content": []}})


def validate_outputs_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F204: validation card whose executor writes the governance-root outputs contract instead of the three product keys."""
    report = Path(field(kickoff, "报告落点"))
    if os.environ.get("FAKE_PI_RESUMES", "0") == "0":
        do_validate(task_id, kickoff)
        values = dict(re.findall(r"^- (commit_sha|tree_hash): (\S+?)\(", kickoff, re.M))
        body = report.read_text(encoding="utf-8").split("---\n", 2)[2]
        outputs = sorted(str(p) for p in (report.parent / "artifacts").iterdir())
        report.write_text(f"---\ntask_id: {task_id}\noutputs:\n" + "".join(f"  - {o}\n" for o in outputs)
                          + f"candidate: {values['commit_sha']}\ntree: {values['tree_hash']}\n---\n" + body, encoding="utf-8")
        return
    text = report.read_text(encoding="utf-8")
    body = text.split("---\n", 2)[2]
    if mode == "validate_outputs":
        report.write_text(text.replace("---\n", "---\nretried: yes\n", 1), encoding="utf-8")
    else:
        values = dict(re.findall(r"(commit_sha|tree_hash|branch) = (\S+?)\(", os.environ.get("FAKE_PI_PROMPT", "")))
        if set(values) != {"commit_sha", "tree_hash", "branch"}:
            raise SystemExit(f"fake_harness: resume instruction lacks product values: {os.environ.get('FAKE_PI_PROMPT')!r}")
        report.write_text(frontmatter({"task_id": task_id, **values}, body), encoding="utf-8")
    pi_session(report, "fake-exec-model")


def do_docs(task_id: str, kickoff: str) -> None:
    """AIPOS-F197: governance-root-only card (no worktree) driven only by the product kickoff text (产物落点 + outputs contract)."""
    note = field(kickoff, "产物落点")
    report = Path(field(kickoff, "报告落点"))
    if "- outputs: (" not in kickoff or "commit_sha" in kickoff:
        raise SystemExit("fake_harness: governance-root kickoff 缺 outputs 契约或仍要求分支三键")
    doc = report.parent / "artifacts" / f"{task_id.lower()}-guide.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(f"# {task_id} 文档产物(假 harness)\n\n依据开工提示: {note[:40]}…\n", encoding="utf-8")
    emit({"type": "tool_execution_start", "toolCallId": "t2", "toolName": "write", "args": {"path": str(doc)}})
    header = os.environ.get("FAKE_DOCS_HEADER", "outputs:\n- {doc}").replace("{doc}", str(doc)).replace("{report}", str(report))  # AIPOS-F351
    report.write_text(f"---\n{header}\n---\n# RETURN — {task_id}\n\n## 一句话结论\n文档已写到报告落点 artifacts/(假 harness)。\n",
                      encoding="utf-8")
    pi_session(report, "fake-exec-model")
    emit({"type": "tool_execution_end", "toolCallId": "t2", "toolName": "write", "isError": False, "result": {"content": []}})


def docs_program_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F236: config / docs card delivering a program in the slot; resume = FAKE_PI_RESUMES >= 1 (set by fake pi)."""
    report = Path(field(kickoff, "报告落点"))
    program = report.parent / "artifacts" / "demo-launcher"
    if os.environ.get("FAKE_PI_RESUMES", "0") == "0":
        do_docs(task_id, kickoff)
        program.write_text("#!/usr/bin/env python3\n" + "".join(f"print('step {i}')\n" for i in range(300)), encoding="utf-8")
        program.chmod(0o755)
        return
    if mode == "docs_program":
        return
    prompt = os.environ.get("FAKE_PI_PROMPT", "")
    if "INGEST_PROGRAM_IN_NON_CODE_CARD" not in prompt or str(program) not in prompt:
        raise SystemExit(f"fake_harness: resume instruction lacks the rejection: {prompt!r}")
    moved = Path(os.environ.get("FAKE_HARNESS_LOG") or report.parent.parent) / f"{task_id}.moved-program"
    moved.write_bytes(program.read_bytes())
    program.unlink()
    text = report.read_text(encoding="utf-8")
    report.write_text(text + "\n## 按交回拒因修正\n程序不是本卡交付物, 已移出报告落点。\n", encoding="utf-8")
    pi_session(report, "fake-exec-model")


def docs_same_round_mode(task_id: str, kickoff: str) -> None:
    """AIPOS-F238: HCQT-85 shape (see the module docstring, mode docs_same_round); resume = FAKE_PI_RESUMES >= 1 (set by fake pi)."""
    report = Path(field(kickoff, "报告落点"))
    program = report.parent / "artifacts" / "demo-launcher"
    log = Path(os.environ.get("FAKE_HARNESS_LOG") or report.parent.parent)
    marker = log / f"{task_id}.same-round-applied"
    prompt = os.environ.get("FAKE_PI_PROMPT", "")
    if os.environ.get("FAKE_PI_RESUMES", "0") == "0":
        do_docs(task_id, kickoff)
        program.write_text("#!/usr/bin/env python3\n" + "".join(f"print('step {i}')\n" for i in range(300)), encoding="utf-8")
        program.chmod(0o755)
        report.write_text(report.read_text(encoding="utf-8") + "\n## 验证\n验证对象: 网页登录(浏览器登录后台成功)\n"
                          "测试账号 admin / 密码 fixture-pass-0000\n", encoding="utf-8")
        return
    if "顾问复核" in prompt and "同轮补正" in prompt:
        expect = [x for x in os.environ.get("FAKE_SAME_ROUND_EXPECT", "").split("|") if x]
        missing = [x for x in ["INGEST_PROGRAM_IN_NON_CODE_CARD", str(program), *expect] if x not in prompt]
        if missing:
            raise SystemExit(f"fake_harness: same-round instruction lacks {missing}: {prompt!r}")
        text = report.read_text(encoding="utf-8")
        text = text.replace("验证对象: 网页登录(浏览器登录后台成功)", "验证对象: 维护接口(GET /maint/health 返回 200)")
        text = text.replace("测试账号 admin / 密码 fixture-pass-0000", "测试账号 admin / 密码 ***(已脱敏)")
        report.write_text(text + "\n## 同轮补正\n凭据已脱敏; 验证对象改为维护接口。\n", encoding="utf-8")
        marker.write_text(prompt, encoding="utf-8")
        pi_session(report, "fake-exec-model")
        return
    if marker.exists() and "被产物入口拒收" in prompt and program.exists():
        (log / f"{task_id}.moved-program").write_bytes(program.read_bytes())
        program.unlink()
        report.write_text(report.read_text(encoding="utf-8") + "\n## 按交回拒因修正\n程序不是本卡交付物, 已移出报告落点。\n", encoding="utf-8")
        pi_session(report, "fake-exec-model")


def sha_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F180B: report-header commit_sha fixture modes (audit card only); resume = FAKE_PI_RESUMES >= 1 (set by fake pi)."""
    tip = re.search(r"^- commit_sha: ([0-9a-f]{40})\(", kickoff, re.M).group(1)
    report = Path(field(kickoff, "报告落点"))
    if os.environ.get("FAKE_PI_RESUMES", "0") == "0":
        bad = os.environ["FAKE_AUDIT_OTHER_SHA"] if mode == "sha_other" else tip[:20] + tip[23:]
        do_work(task_id, kickoff, sha=bad)
        return
    if mode == "sha_stay":
        return
    fixed = tip if mode == "sha_typo_once" else tip[:38]
    text = report.read_text(encoding="utf-8")
    report.write_text(re.sub(r"^commit_sha: .*$", f"commit_sha: {fixed}", text, count=1, flags=re.M), encoding="utf-8")
    pi_session(report, "fake-audit-model")


EVIDENCE_MARK = "只补跑下列"  # AIPOS-F241: the supplement-only instruction (verbs.schema lybra_loop.launch.report_fix.runtime_evidence.prompt)


def evidence_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F241: runtime evidence fixture modes (audit card only)."""
    report = Path(field(kickoff, "报告落点"))
    instruction = os.environ.get("FAKE_PI_PROMPT") or kickoff
    if EVIDENCE_MARK not in instruction:
        do_work(task_id, kickoff)  # PASS report, no evidence section
        return
    if mode == "evidence_stay":
        return
    entries = []
    for command in re.findall(r"^- `(.+)`$", instruction, re.M):
        match = re.match(r"^cd (\S+) && (.+)$", command)
        cwd, ran = (match.group(1), match.group(2)) if match else (os.getcwd(), command)
        if mode == "evidence_bad":
            ran += " --extra"
        out = subprocess.run(["bash", "-c", ran], cwd=cwd, capture_output=True, text=True)
        log = report.parent / f"evidence-{len(entries) + 1}.log"
        log.write_text(f"$ {ran}\n{out.stdout}{out.stderr}", encoding="utf-8")
        import hashlib

        entries.append({"command": ran, "worktree": cwd, "exit_code": out.returncode, "log_path": str(log),
                        "log_sha256": hashlib.sha256(log.read_bytes()).hexdigest()})
    text = report.read_text(encoding="utf-8")
    report.write_text(text.rstrip("\n") + "\n\n## 独立运行证据\n\n```json\n" + json.dumps(entries, ensure_ascii=False) + "\n```\n",
                      encoding="utf-8")
    pi_session(report, "fake-audit-model")


def fake_secret() -> str:
    """AIPOS-F239: an obviously fake credential value, assembled at run time (never a real credential; no exempt substring)."""
    return "NotReal" + "7Kq2Lm9Wd4"


def cred_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F239: plaintext credential in the executor return (docs_cred*) or in the audit report (cred_*); resume =
    FAKE_PI_RESUMES >= 1 (set by fake pi): the resume instruction must name the rejection and must not carry the value."""
    report = Path(field(kickoff, "报告落点"))
    audit = bool(reviewed_of(task_id))
    secret = fake_secret()
    line = (f"- 门探活: curl -H 'Authorization: Bearer {secret}{secret}' http://127.0.0.1:1/mcp\n" if audit
            else f"- 登录验证: curl -d \"username=demo&password={secret}\" https://127.0.0.1:8443/login → 302(登录成功)\n")
    if os.environ.get("FAKE_PI_RESUMES", "0") == "0":
        do_work(task_id, kickoff) if audit else do_docs(task_id, kickoff)
        report.write_text(report.read_text(encoding="utf-8") + "\n## 验证\n" + line, encoding="utf-8")
        return
    if mode in ("docs_cred", "cred_stay"):
        return
    prompt = os.environ.get("FAKE_PI_PROMPT", "")
    if "INGEST_CREDENTIAL_IN_ARTIFACT" not in prompt or secret in prompt:
        raise SystemExit("fake_harness: resume instruction lacks the rejection or echoes the credential value")
    text = report.read_text(encoding="utf-8")
    fixed = (text.replace(f"{secret}{secret}", "[已打码]") if audit
             else text.replace(secret, "<口令>") + "\n凭据存放处: runtime/private/login-password(git 忽略的私有运行目录)\n")
    report.write_text(fixed, encoding="utf-8")
    pi_session(report, "fake-audit-model" if audit else "fake-exec-model")


YAML_BAD_LINE = "engine: glm-5.3 (provider: kiwiai)"  # AIPOS-F232: the AIPOS-F225R header line shape (unquoted = PyYAML error); AIPOS-F233:
# a key NOT in transitions artifact_ingest.report_header_yaml.free_text_keys (a declared free-text key such as `model` is now tolerated)


def yaml_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F232: report header unreadable fixture modes (audit card only); resume = FAKE_PI_RESUMES >= 1 (set by fake pi)."""
    report = Path(field(kickoff, "报告落点"))
    if os.environ.get("FAKE_PI_RESUMES", "0") == "0":
        do_work(task_id, kickoff)
        text = report.read_text(encoding="utf-8")
        report.write_text(text.replace("verdict: PASS\n", f"verdict: PASS\n{YAML_BAD_LINE}\n", 1), encoding="utf-8")
        return
    if mode == "yaml_bad":
        return
    text = report.read_text(encoding="utf-8")
    report.write_text(text.replace(f"{YAML_BAD_LINE}\n", "engine: 'glm-5.3 (provider: kiwiai)'\n", 1), encoding="utf-8")
    pi_session(report, "fake-audit-model")


FIXED_RELEASE_MODES = ("fixed_release", "fixed_release_no_deploy", "fixed_release_rolled_back", "fixed_release_bad_sha",
                       "fixed_release_bad_tree")
FIXED_RELEASE_ACTOR = "fake-harness"


def fixed_release_mode(task_id: str, kickoff: str, mode: str) -> None:
    """AIPOS-F317 (executor card only): fixed-release zero-commit card — task_mode config, lane.repo = product repo (card worktree + card
    branch with zero commits; the kickoff's branch keys = the baseline tip / tree). Deliver = gate-side release records bound to that
    candidate, written in-process through the product's real writers (FAKE_PRODUCT_REPO = product code tree to import from: plan event
    release_target._write_event, deployment record deployment_record.write_deployment_record; same shapes as `lybra release plan / apply /
    rollback`), plus release-evidence.txt in the report slot artifacts/ and a RETURN carrying the product-given keys; nothing is committed on
    the card branch.
      fixed_release               plan event + production deployment record (eligible)
      fixed_release_no_deploy     plan event only (DEPLOY_RECORD_MISSING)
      fixed_release_rolled_back   plan + deployment + rollback event (RELEASE_ROLLED_BACK)
      fixed_release_bad_sha       as fixed_release, but RETURN commit_sha = FAKE_OTHER_SHA (another real commit ≠ the branch tip)
      fixed_release_bad_tree      as fixed_release, but RETURN tree_hash = the tree of FAKE_OTHER_SHA"""
    sys.path.insert(0, os.environ["FAKE_PRODUCT_REPO"])
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.deployment_record import write_deployment_record
    from tools.aipos_cli.release_target import _write_event

    report = Path(field(kickoff, "报告落点"))
    gov = Path(field(kickoff, "任务卡路径")).parents[3]
    worktree = field(kickoff, "工作树路径")
    # Product-given keys when the kickoff carries them (relaunch / rework), else exactly what the kickoff tells the executor to
    # run: `git rev-parse card/<ID>` (the worktree HEAD) and its tree -- a fresh card branch's tip is main's tip (zero commits).
    given_sha = re.search(r"^- commit_sha: ([0-9a-f]{40})\(", kickoff, re.M)
    sha = given_sha.group(1) if given_sha else git(worktree, "rev-parse", f"card/{task_id}")
    tree = git(worktree, "rev-parse", f"{sha}^{{tree}}")
    if git(worktree, "rev-parse", "HEAD") != sha or git(worktree, "status", "--porcelain") != "":
        raise SystemExit(f"fake_harness: 固定发布卡的卡工作树 {worktree} tip 不等于开工提示 commit_sha 或不干净")
    other = os.environ.get("FAKE_OTHER_SHA", "")
    plan_hash = hashlib.sha256(f"{task_id}|{sha}|{tree}".encode()).hexdigest()
    target_id, host = "fixture-target", "fixture-host"
    emit({"type": "tool_execution_start", "toolCallId": "t2", "toolName": "bash",
          "args": {"command": f"lybra release plan {target_id} --commit {sha}"}})
    plan = _write_event(gov, task_id, "plan", {"actor": FIXED_RELEASE_ACTOR, "target_id": target_id, "host": host, "commit": sha,
                                                 "tree": tree, "plan_hash": plan_hash, "creates": 1,
                                                 "covering_verdict": f"verdict_{task_id}_fixture", "production_changed": False},
                        f"# Release Plan: {task_id} → {target_id}\n\n夹具(AIPOS-F317): 固定候选 {sha}, 不写产品仓。\n")
    plan_path = Path(plan) if Path(plan).is_absolute() else gov / plan  # _write_event returns a governance-root-relative path
    deployment = None
    if mode != "fixed_release_no_deploy":
        emit({"type": "tool_execution_start", "toolCallId": "t3", "toolName": "bash",
              "args": {"command": f"lybra release apply {target_id} --plan-hash {plan_hash}"}})
        created = [f"/srv/fixture/releases/{sha}/index.html"]
        release = {"operation": "release", "release_task_id": task_id, "release_target": target_id, "host": host,
                   "repo": Path(worktree).name, "source_tree": tree, "plan_hash": plan_hash,
                   "plan_record": str(plan_path.relative_to(gov)), "production_changed": True, "created": created, "exit_code": 0,
                   "host_result": "OK", "host_reason": "", "failed": [], "started_at": iso_z(), "finished_at": iso_z(),
                   "authorization": f"auth_{task_id}_fixture@r1", "helper_sha256": "0" * 64, "baseline_added": created,
                   "baseline_unexpected": []}
        deployment = write_deployment_record(governance_root=gov, commit=sha, actor=FIXED_RELEASE_ACTOR, authorization_type="verdict_ref",
                                             authorization_ref=f"verdict_{task_id}_fixture",
                                             runtime_directory=f"/srv/fixture/releases/{sha}", release=release)["path"]
    if mode == "fixed_release_rolled_back":
        emit({"type": "tool_execution_start", "toolCallId": "t4", "toolName": "bash",
              "args": {"command": f"lybra release rollback {target_id}"}})
        _write_event(gov, task_id, "rollback", {"actor": FIXED_RELEASE_ACTOR, "target_id": target_id, "host": host,
                                                  "deployment_record": Path(deployment).name,
                                                  "removed": [f"/srv/fixture/current -> releases/{sha}"], "stopped": None,
                                                  "exit_code": 0, "production_changed": True},
                     f"# Release Rollback: {task_id} → {target_id}\n\n夹具(AIPOS-F317): 回退夹具入口链接。\n")
    emit({"type": "tool_execution_end", "toolCallId": "t2", "toolName": "bash", "isError": False, "result": {"content": []}})
    evidence = report.parent / "artifacts" / "release-evidence.txt"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(f"AIPOS-F317 fake harness release evidence\n- commit: {sha}\n- tree: {tree}\n- plan_hash: {plan_hash}\n"
                        f"- plan_record: {plan_path}\n- deployment_record: {deployment or '(none)'}\n- mode: {mode}\n", encoding="utf-8")
    emit({"type": "tool_execution_start", "toolCallId": "t5", "toolName": "write", "args": {"path": str(evidence)}})
    return_sha = other if (mode == "fixed_release_bad_sha" and other) else sha
    return_tree = git(worktree, "rev-parse", f"{other}^{{tree}}") if (mode == "fixed_release_bad_tree" and other) else tree
    report.write_text(frontmatter({"commit_sha": return_sha, "tree_hash": return_tree, "branch": f"card/{task_id}"},
                                  f"# RETURN — {task_id}\n\n## 一句话结论\n固定版本已发布(假 harness, AIPOS-F317; 卡分支零提交)。\n\n"
                                  f"## 发布证据\n- artifacts/release-evidence.txt\n"), encoding="utf-8")
    emit({"type": "tool_execution_end", "toolCallId": "t5", "toolName": "write", "isError": False, "result": {"content": []}})
    pi_session(report, "fake-exec-model")


def main() -> int:
    if sys.argv[1:2] == ["--grandchild"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(600)
        return 0
    kickoff = sys.argv[1]
    task_id = re.search(r"已认领任务卡 (\S+?)。", kickoff).group(1)
    log = os.environ.get("FAKE_HARNESS_LOG")
    if log:
        Path(log).mkdir(parents=True, exist_ok=True)
        Path(log, f"{task_id}.kickoff").write_bytes(sys.argv[1].encode("utf-8"))
        Path(log, f"{task_id}.cwd").write_text(os.getcwd(), encoding="utf-8")
        Path(log, f"{task_id}.pgid").write_text(str(os.getpgid(0)), encoding="utf-8")
    mode = os.environ.get("FAKE_AUDIT_MODE" if reviewed_of(task_id) else "FAKE_EXEC_MODE", "work")

    emit({"type": "session", "version": 3, "id": "fake", "timestamp": "2026-10-04T00:00:00Z", "cwd": os.getcwd()})
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    emit({"type": "tool_execution_start", "toolCallId": "t1", "toolName": "read", "args": {"path": "AGENTS.md", "offset": 1}})
    emit({"type": "message_update", "usage": {}, "assistantMessageEvent": {"type": "text_delta", "delta": "x"}})
    emit({"type": "message_end", "message": {"role": "assistant", "content": [
        {"type": "text", "text": f"开工 {task_id}: 先读卡面\n第二行不应上屏"}]}})
    emit({"type": "message_end", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "the api token is fixture-not-a-secret-value"}]}})
    emit({"type": "weird_future_event", "payload": 1})
    sys.stdout.write("this line is not json\n")
    sys.stdout.flush()
    emit({"type": "tool_execution_end", "toolCallId": "t1", "toolName": "read", "isError": True,
          "result": {"content": [{"type": "text", "text": "ENOENT: no such file\nstack"}]}})

    if mode == "early":
        for i in range(1, 26):
            sys.stderr.write(f"fake stderr line {i}\n")
        sys.stderr.write("fatal: fake harness crashed early\n")
        sys.stderr.flush()
        return 7
    if mode == "stop" or (mode == "stop_once" and os.environ.get("FAKE_PI_RESUMES", "0") == "0"):
        emit({"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "UI tests still running… let me poll"}]}})
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in ("slow_work", "slow_die", "slow_stuck"):
        slow_mode(task_id, kickoff, mode)
        return 9 if mode == "slow_die" else 0
    if mode in ("hang", "hang_sim"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--grandchild"])
        if mode == "hang_sim":  # AIPOS-F231: 「伪模拟器」脱离本进程组(新会话), 只能按验证根 run 目录(cwd)归属清理
            sim_dir = os.environ["FAKE_SIM_DIR"]
            os.makedirs(sim_dir, exist_ok=True)
            sim = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--grandchild"], cwd=sim_dir, start_new_session=True)
            if log:
                Path(log, f"{task_id}.sim_pid").write_text(str(sim.pid), encoding="utf-8")
        time.sleep(600)
        return 0
    if mode in ("yaml_bad_once", "yaml_bad") and reviewed_of(task_id):
        yaml_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in ("provider_401", "provider_429", "length") or (mode == "provider_429_once" and os.environ.get("FAKE_PI_RESUMES", "0") == "0"):
        provider_session("provider_429" if mode == "provider_429_once" else mode)  # AIPOS-F231: 早退真实原因在会话记录里
        emit({"type": "agent_end", "messages": []})
        return 0
    if GAP_MARK in (os.environ.get("FAKE_PI_PROMPT") or ""):  # AIPOS-F335: 续接只补编号, 其余产物不动
        pi_session(Path(field(kickoff, "报告落点")), "fake-audit-model" if reviewed_of(task_id) else "fake-exec-model")
        emit({"type": "agent_end", "messages": []})
        return 0
    resumed = os.environ.get("FAKE_PI_RESUMES", "0") != "0"
    if mode in ("run_length", "run_length_nocompact") or (mode == "run_length_once" and not resumed) or (
            mode == "run_length_nocompact_once" and "上次运行摘要" not in kickoff):
        run_overflow_session(compaction_after=mode.startswith("run_length_once") or mode == "run_length")  # AIPOS-F240
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in ("evidence_once", "evidence_bad", "evidence_stay") and reviewed_of(task_id):
        evidence_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode.startswith("sha_") and reviewed_of(task_id):
        sha_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in ("validate_outputs_once", "validate_outputs") and not reviewed_of(task_id):
        validate_outputs_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode == "validate" and not reviewed_of(task_id):
        do_validate(task_id, kickoff)
        emit({"type": "agent_end", "messages": []})
        return 0
    if (mode in ("docs_cred_once", "docs_cred") and not reviewed_of(task_id)) or (mode in ("cred_once", "cred_stay") and reviewed_of(task_id)):
        cred_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in ("docs_program_once", "docs_program") and not reviewed_of(task_id):
        docs_program_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode == "docs_same_round" and not reviewed_of(task_id):
        docs_same_round_mode(task_id, kickoff)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in ("wrong_base", "wrong_base_nofix", "merge_conflict", "merge_conflict_nofix") and not reviewed_of(task_id):
        wrong_base_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode == "docs" and not reviewed_of(task_id):
        do_docs(task_id, kickoff)
        emit({"type": "agent_end", "messages": []})
        return 0
    if mode in FIXED_RELEASE_MODES and not reviewed_of(task_id):
        fixed_release_mode(task_id, kickoff, mode)
        emit({"type": "agent_end", "messages": []})
        return 0
    do_work(task_id, kickoff)
    emit({"type": "agent_end", "messages": []})
    if mode == "linger":
        time.sleep(600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
