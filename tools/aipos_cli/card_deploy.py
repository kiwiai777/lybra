"""AIPOS-F352: 同一张卡里把合入后的代码部署到测试环境(卡面字段 card.schema test_deploy)。

合入之后、结案之前的一步: 用 `lybra release` 现成的 plan → apply 换包(service_release, 切换后的业务检查也在那里)。只收声明为测试环境的
服务目标, 生产一律不走这里。重跑从实际状态续: 部署记录在 = 已做完; 计划在 = 接着执行同一份, 不会再切一次。
"""
from __future__ import annotations

import contextlib
import fnmatch
import shlex
import subprocess
from pathlib import Path
from typing import Any, Iterator

from tools.aipos_cli import release_target as rt
from tools.aipos_cli.workspace_config import lybra_command_prefix

FIELD = "test_deploy"
TEST_ENVIRONMENT = "test"
STOPPED = "TEST_DEPLOY_STOPPED"  # verbs.schema lybra_loop_status.next_action.routine_rejections.codes
_KEYS = {"target", "package"}


def text(key: str, /, **values: Any) -> str:
    from tools.aipos_cli.service_release import text as release_text

    return release_text(f"card_deploy.{key}", **values)


def card_test_deploy(card: dict[str, Any] | None) -> dict[str, str] | None:
    """卡面声明 {target, package?}; 没有 = None。形不合 = ValueError。"""
    value = (card or {}).get(FIELD)
    if value in (None, "", {}):
        return None
    if (not isinstance(value, dict) or set(value) - _KEYS or not value.get("target")
            or any(not isinstance(v, str) or not v.strip() or "\n" in v for v in value.values())):
        raise ValueError(text("form", field=FIELD, value=repr(value)))
    return {k: str(v).strip() for k, v in value.items()}


def _entry(gov: Path, card: dict[str, Any], declared: dict[str, str]) -> dict[str, Any]:
    """声明的发布目标; 不是测试环境的服务 / 与本卡不是同一个仓 = ValueError。"""
    from tools.aipos_cli.workspace_config import CardRepoUnresolved, resolve_card_repo

    target = declared["target"]
    entry = rt.active_target(gov, target)
    if not rt.is_service(entry) or entry["environment"] != TEST_ENVIRONMENT:
        raise ValueError(text("not_test", target=target))
    try:
        same = Path(resolve_card_repo(gov, card)).resolve() == rt._source_repo(gov, entry).resolve()
    except CardRepoUnresolved as exc:
        raise ValueError(str(exc)) from exc
    if not same:
        raise ValueError(text("other_repo", target=target, repo=entry["repo"]))
    return entry


def problems(card: dict[str, Any], gov: Path | None) -> list[str]:
    """起草 / 发卡 / 改卡同一判据。"""
    try:
        declared = card_test_deploy(card)
        if declared is not None and gov is not None:
            _entry(Path(gov), card, declared)
    except ValueError as exc:
        return [str(exc)]
    return []


def target_host(gov: Path, card: dict[str, Any]) -> tuple[str, str] | None:
    """(目标 id, 主机); 没声明 = None。"""
    declared = card_test_deploy(card)
    return (declared["target"], str(_entry(gov, card, declared)["host"])) if declared else None


# ---------------------------------------------------------------------------
# 做过没有
# ---------------------------------------------------------------------------

def merged_commit(gov: Path, task_id: str) -> str:
    from tools.aipos_cli.finalization_record import existing_finalization_records
    from tools.aipos_cli.next_resolver import _read_frontmatter

    found = existing_finalization_records(gov, task_id)
    return str(_read_frontmatter(found[0]).get("merge_commit") or "").strip() if found else ""


def covers(gov: Path, card: dict[str, Any], target: str, commit: str) -> bool:
    """这次发布正是卡面声明的那件事: 目标 = 卡面 test_deploy 的测试环境, 提交 = 本卡已审并合入的提交。
    写主机的是产品而不是写代码的子 agent, 所以不受「该面只认 pi」限制(roles.schema write_boundary.executor_class_surfaces)。"""
    try:
        declared = card_test_deploy(card)
        if declared is None or declared["target"] != target:
            return False
        _entry(gov, card, declared)
    except ValueError:
        return False
    return bool(commit) and commit == merged_commit(gov, str(card["task_id"]))


def _contains(repo: Path, newer: str, older: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer], capture_output=True, timeout=60).returncode == 0


def deployed(gov: Path, target: str, commit: str, repo: Path) -> dict[str, Any] | None:
    """这个提交已在该目标上: 目标最近一次发布成功, 且就是它或包含它的更新提交(并行的另一张卡先部署了)。没有 = None。"""
    from tools.aipos_cli.service_release import _records

    rows = [(meta, path) for meta, path in _records(gov) if meta.get("release_target") == target]
    if not rows or rows[-1][0].get("outcome") != "active":
        return None
    meta, path = rows[-1]
    if meta.get("commit") != commit and not _contains(repo, str(meta.get("commit")), commit):
        return None
    return {**meta, "record_path": str(path)}


def pending(gov: Path, task_id: str, card: dict[str, Any]) -> bool:
    """合入后还差部署这一步没有(推导核用)。声明读不通 = 差(由那一步说明原因并停)。"""
    try:
        declared = card_test_deploy(card)
        if declared is None:
            return False
        return deployed(gov, declared["target"], merged_commit(gov, task_id), rt._source_repo(gov, _entry(gov, card, declared))) is None
    except ValueError:
        return True


def step_command(gov: Path, task_id: str, actor: str) -> str:
    return f"{lybra_command_prefix(gov)} release deploy --task-id {shlex.quote(task_id)} --actor {shlex.quote(actor)}"


# ---------------------------------------------------------------------------
# 部署
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _one_at_a_time(gov: Path, target: str) -> Iterator[None]:
    """同一目标的预演与切换不穿插(并行的卡排队)。"""
    from tools.aipos_cli.loop_run_record import exclude_run_logs, loop_runs_root
    from tools.aipos_cli.workspace_config import exclusive_flock

    directory = loop_runs_root(gov) / f"deploy_{target}"
    directory.mkdir(parents=True, exist_ok=True)
    exclude_run_logs(directory)
    with open(directory / "deploy_lock.log", "a+", encoding="utf-8") as handle, exclusive_flock(handle):
        yield


def _latest_plan(gov: Path, task_id: str, target: str, commit: str) -> str | None:
    """本卡对这个提交最近一份计划(顾问改好后自己预演的也算)。"""
    from tools.aipos_cli.next_resolver import _read_frontmatter

    event = str(rt.declaration()["event_types"]["plan"])
    directory = rt._events_dir(gov, task_id)
    rows = [_read_frontmatter(p) for p in directory.glob(f"{event}_*.md")] if directory.is_dir() else []
    mine = [m for m in rows if m.get("target_id") == target and m.get("commit") == commit and m.get("plan_hash")]
    return str(max(mine, key=lambda m: str(m.get("timestamp")))["plan_hash"]) if mine else None


def _package(gov: Path, repo: Path, tree: str, pattern: str | None) -> str:
    """这份代码登记过的构建产物(evidence_reuse; 文件仍在且摘要未变)。没有 / 说不清是哪个 = ValueError。"""
    from tools.aipos_cli.evidence_reuse import PASS, _still, records

    found = [a for r in records(gov, repo, tree=tree) if r.get("outcome") == PASS for a in r.get("artifacts") or []
             if _still(a.get("path"), a.get("sha256"))]
    if pattern:
        found = [a for a in found if any(fnmatch.fnmatch(str(a.get(k) or ""), g) for k in ("path", "source") for g in (pattern, f"*/{pattern}"))]
    if not found:
        raise ValueError(text("no_package", tree=tree[:12]))
    if len({str(a.get("source") or a["path"]) for a in found}) > 1:
        raise ValueError(text("many_packages", paths=", ".join(sorted({str(a["path"]) for a in found})), field=FIELD))
    return str(found[-1]["path"])  # 最早登记的那份 = 审计核对过的


def deploy_card(governance_root: Path | str, *, task_id: str, actor: str) -> dict[str, Any]:
    """部署本卡合入的提交。停下 = ReleaseTargetError(合入结果不受影响)。"""
    gov = Path(governance_root)
    fm, _queue = rt._card(gov, task_id)
    card = {**fm, "task_id": task_id}
    try:
        declared = card_test_deploy(card)
        if declared is None:
            raise ValueError(text("undeclared", task_id=task_id, field=FIELD))
        entry = _entry(gov, card, declared)
    except rt.ReleaseTargetError:
        raise
    except ValueError as exc:
        raise rt._err("RELEASE_TARGET_INVALID", str(exc)) from exc
    target, commit = declared["target"], merged_commit(gov, task_id)
    if not commit:
        raise rt._err("RELEASE_CARD_INVALID", text("not_merged", task_id=task_id))
    repo = rt._source_repo(gov, entry)
    rt._require_authorized(gov, task_id, fm, entry, target)
    with _one_at_a_time(gov, target):
        done = deployed(gov, target, commit, repo)
        if done is None:
            plan_hash = _latest_plan(gov, task_id, target, commit)
            if plan_hash is None:
                try:
                    package = _package(gov, repo, rt.commit_tree(repo, commit, None), declared.get("package"))
                except rt.ReleaseTargetError:
                    raise
                except ValueError as exc:
                    raise rt._err("RELEASE_PLAN_REFUSED", str(exc)) from exc
                plan_hash = rt.plan_release(gov, task_id=task_id, target_id=target, commit=commit, actor=actor,
                                            service_options={"package": package})["plan_hash"]
            out = rt.apply_release(gov, task_id=task_id, target_id=target, plan_hash=plan_hash, actor=actor)
            return {"ok": True, "message": text("done", target=target, host=entry["host"], commit=commit[:12]), "record": out["record"],
                    "plan_hash": plan_hash, "commit": commit, "replayed": out["replayed"]}
    return {"ok": True, "message": text("already", target=target, host=entry["host"], commit=commit[:12]), "record": done["record_path"],
            "plan_hash": done.get("plan_hash"), "commit": commit, "replayed": True}


def stopped_message(gov: Path, task_id: str, exc: rt.ReleaseTargetError) -> str:
    """停因全文: 首行原因, 其后怎么办。缺授权照授权的错误码出声(由 Owner 处理), 其余归顾问。"""
    reason = "; ".join(str(p).rstrip("。.") for p in exc.problems) or exc.code
    if exc.code == "RELEASE_NOT_AUTHORIZED":
        return "\n".join([f"{exc.code}: {text('stopped', reason=reason)}", *([exc.command] if exc.command else [])])
    return "\n".join([f"{STOPPED}: {text('stopped', reason=reason)}", fix(gov, task_id)])


def fix(gov: Path, task_id: str) -> str:
    """停下后怎么接着做(带本卡实际的目标与提交)。"""
    from tools.aipos_cli.next_resolver import _read_frontmatter
    from tools.aipos_cli.task_loader import find_task_card

    path, _state = find_task_card(gov, task_id)
    declared = _read_frontmatter(path).get(FIELD) if path else None
    target = str(declared.get("target") or "") if isinstance(declared, dict) else ""
    command = (f"{lybra_command_prefix(gov)} release plan --task-id {task_id} --target {target or '<target>'} "
               f"--commit {merged_commit(gov, task_id) or '<commit>'} --package <{text('package_word')}>")
    return text("fix", command=command, field=FIELD)


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
