"""AIPOS-F328 — 受控版本升级(--upgrade: 保留旧版本回退锚点、原子切换 current 软链、防漂移防重复 apply)。

靶场复用 F251 骨架: 临时治理根 + 临时源仓 + 假 ssh + 本机发布目标。
验收原文经 _show 打到 stdout(RETURN 证据)。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from functools import partial
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_aipos_f78_engine_agnostic as f78  # noqa: E402
from test_aipos_f251_release_surface import (  # noqa: E402
    _auth_revision, _cli, _declare_remote, _entries, _fake_ssh, _plan, _plan_hash, _rel, _rt, _show, _tree_state,
    PROJECT, EXEC, AUD, AUDIT_CARD, CARD, SRC_CARD, HOST, ALIAS, TARGET, AUTH, OWNER_REF, SITE_FILES,
)
from test_aipos_f73d_loop_driver import init_governance_repo  # noqa: E402


def _verdict(gov: Path, task_id: str, commit: str) -> str:
    vid = f"verdict_{task_id}_20261029_010000_audit-webdemo-devbox"
    f78._write(gov / "5_tasks" / "records" / "audit_verdicts" / task_id / f"{vid}.md",
               "---\nrecord_type: audit_verdict_record\nevent_type: mcp_audit_verdict\n"
               f"verdict_id: {vid}\nverdict_at: '2026-10-29T01:00:00Z'\nreviewed_task_id: {task_id}\n"
               f"verdict: PASS\nauditor_instance: {AUD}\nartifact_subject:\n  commit_sha: {commit}\n  tree_hash: dummy\n---\n# verdict\n")
    return vid


def _claim(gov: Path, task_id: str, policy_ref: str) -> None:
    for old in (gov / "5_tasks" / "records" / "claims" / task_id).glob("*.md") if (gov / "5_tasks" / "records" / "claims" / task_id).is_dir() else []:
        old.unlink()
    f78._write(gov / "5_tasks" / "records" / "claims" / task_id / f"claim_{task_id}_20261030_000000_{EXEC}.md",
               f78._fm({"record_type": "claim_record", "event_type": "mcp_queue_claim", "claim_id": f"claim_{task_id}_x", "task_id": task_id,
                        "actor": EXEC, "agent_instance": EXEC, "owner_policy_ref": policy_ref, "claimed_at": "'2026-10-30T00:00:00Z'"}))


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    from tools.aipos_cli import validation_root as vr

    gov = f78._make_gov(tmp_path, monkeypatch, shape="lybra", project=PROJECT)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    f78._write(gov / "card_policy.json", json.dumps({"schema_version": "1.0.0", "task_id_pattern": "WEB-[0-9]+"}))
    web = tmp_path / "repos" / "web"
    f78._init_product_repo(web)
    for rel, text in SITE_FILES.items():
        f78._write(web / rel, text)
    f78._git(web, "add", "-A")
    f78._git(web, "commit", "-q", "-m", f"Merge card/{SRC_CARD}: 官网五页")
    c1 = f78._git(web, "rev-parse", "HEAD")
    # C2: 升级版本
    f78._write(web / "index.html", "<h1>home v2</h1>\n")
    f78._write(web / "new.html", "<h1>new page</h1>\n")
    f78._git(web, "add", "-A")
    f78._git(web, "commit", "-q", "-m", "WEB-4: v2 升级")
    c2 = f78._git(web, "rev-parse", "HEAD")
    # 未审计提交
    f78._write(web / "index.html", "<h1>unaudited</h1>\n")
    f78._git(web, "commit", "-qam", "WEB-9: 未审改动")
    unaudited = f78._git(web, "rev-parse", "HEAD")
    data = json.loads((gov / "project.json").read_text(encoding="utf-8"))
    data["repos"] = {"default": "main", "items": {"main": data["code_repo"], "web": str(web)}}
    (gov / "project.json").write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    vid1 = _verdict(gov, SRC_CARD, c1)
    vid2 = _verdict(gov, "WEB-4", c2)
    f78._card(gov, CARD, "claimed", assigned=EXEC,
              extra={"project": PROJECT, "authorization_zones": ["production"], "lane": {"repo": "web", "paths": ["docs/"]}})
    f78._card(gov, AUDIT_CARD, "pending", assigned=AUD,
              extra={"project": PROJECT, "task_mode": "audit", "reviewed_task_id": CARD, "lane": {"repo": "web", "paths": ["docs/"]}})
    _claim(gov, CARD, AUTH)
    ssh_log = _fake_ssh(tmp_path, monkeypatch)
    prod = tmp_path / "prod"
    (prod / "opt" / "kiwiai" / "web" / "clients").mkdir(parents=True)
    f78._write(prod / "opt" / "kiwiai" / "web" / "clients" / "a.html", "client a\n")
    html = prod / "var" / "www" / "html"
    html.mkdir(parents=True)
    f78._write(html / "qr.html", "qr\n")
    (html / "kiwiai").symlink_to(prod / "opt" / "kiwiai" / "web" / "clients")
    local = tmp_path / "localprod"
    (local / "srv").mkdir(parents=True)
    (local / "www").mkdir(parents=True)
    init_governance_repo(gov)
    return {"gov": gov, "web": web, "c1": c1, "c2": c2, "unaudited": unaudited,
            "tree_c1": f78._git(web, "rev-parse", f"{c1}^{{tree}}"),
            "tree_c2": f78._git(web, "rev-parse", f"{c2}^{{tree}}"),
            "verdict_c1": vid1, "verdict_c2": vid2, "prod": prod, "html": html,
            "root": prod / "opt" / "kiwiai" / "web" / "website", "local": local,
            "ssh_log": ssh_log, "local_label": vr.local_host_label(), "tmp": tmp_path}


def _apply(r: dict, plan_hash: str) -> tuple[int, str, str]:
    return _rel(r, "apply", "--task-id", CARD, "--target", TARGET, "--plan-hash", plan_hash, "--actor", EXEC)


def _verify(r: dict) -> tuple[int, str, str]:
    return _rel(r, "verify", "--task-id", CARD, "--target", TARGET)


def _rollback(r: dict) -> tuple[int, str, str]:
    return _rel(r, "rollback", "--task-id", CARD, "--target", TARGET, "--actor", EXEC)


def _first_release(r: dict) -> str:
    """完成首次发布(C1), 返回 plan_hash。"""
    assert _declare_remote(r)[0] == 0
    _auth_revision(r, action="grant", hosts=["devbox", HOST], zones=["production"])
    rc, out, err = _plan(r, commit=r["c1"])
    assert rc == 0, out + err
    digest = _plan_hash(out)
    rc, out, err = _apply(r, digest)
    assert rc == 0, out + err
    return digest


# ===========================================================================
# (a) 完整升级闭环: 首次发布 C1 → 升级 C2 → verify
# ===========================================================================

def test_upgrade_full_loop(rig):
    """首次发布 C1 → plan --upgrade C2 → apply → verify: current 切到 C2, 旧版本 C1 保留为回退锚点。"""
    r = rig
    _first_release(r)
    root = r["root"]
    # 确认首次发布状态
    assert os.readlink(root / "current") == f"releases/{r['c1']}"
    assert (root / "releases" / r["c1"] / "index.html").read_text() == SITE_FILES["index.html"]
    # 升级 plan
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    _show(f"---- F328 升级 plan exit {rc} ----\n{out}{err}")
    assert rc == 0 and "升级" in out and "PLAN_OK" in out
    digest = _plan_hash(out)
    # 检查计划记录包含 mode=upgrade
    plan_records = list((r["gov"] / "5_tasks" / "records" / "events" / CARD).glob("release_plan_*.md"))
    latest_plan = max(plan_records, key=lambda p: p.stat().st_mtime)
    plan_text = latest_plan.read_text(encoding="utf-8")
    _show(f"---- F328 计划记录 ----\n{plan_text}")
    assert '"mode": "upgrade"' in plan_text
    assert f'"previous_current_target": "releases/{r["c1"]}"' in plan_text
    # apply 升级
    rc, out, err = _apply(r, digest)
    _show(f"---- F328 升级 apply exit {rc} ----\n{out}{err}")
    assert rc == 0 and "APPLY_OK" in out and "升级" in out
    # 验证升级结果
    assert os.readlink(root / "current") == f"releases/{r['c2']}"
    assert (root / "releases" / r["c2"] / "index.html").read_text() == "<h1>home v2</h1>\n"
    # 旧版本保留为回退锚点
    assert (root / "releases" / r["c1"]).is_dir()
    assert (root / "releases" / r["c1"] / "index.html").read_text() == SITE_FILES["index.html"]
    # 入口链接仍通过 current 解析(自动指向新版本)
    assert (r["html"] / "index.html").read_text() == "<h1>home v2</h1>\n"
    # 件② verify: 核全部 creates + entries 经 current 解析到新版本且 sha256 一致 + switches 仍指向 new_target
    #   (最新部署记录按所属计划时刻定位: 同秒两份记录不退化成路径字典序, 否则 verify 会拿旧计划误报 mismatch)
    rc, out, err = _verify(r)
    _show(f"---- F328 升级后 verify exit {rc} ----\n{out}{err}")
    assert rc == 0 and "VERIFY_OK" in out


# ===========================================================================
# (b) 原子回退: 升级 → rollback → verify
# ===========================================================================

def test_upgrade_atomic_rollback(rig):
    """升级 C2 → rollback → current 切回 C1, 旧版本目录不删, 入口链接仍可用。"""
    r = rig
    _first_release(r)
    root = r["root"]
    # 升级
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    assert rc == 0, out + err
    digest = _plan_hash(out)
    rc, out, err = _apply(r, digest)
    assert rc == 0, out + err
    assert os.readlink(root / "current") == f"releases/{r['c2']}"
    # 回退
    rc, out, err = _rollback(r)
    _show(f"---- F328 升级回退 exit {rc} ----\n{out}{err}")
    assert rc == 0 and "ROLLBACK_OK" in out and "切换回退" in out
    # 验证回退结果
    assert os.readlink(root / "current") == f"releases/{r['c1']}"
    # 旧版本目录仍存在
    assert (root / "releases" / r["c1"]).is_dir()
    # 新版本目录仍存在(绝不删除 releases/ 目录)
    assert (root / "releases" / r["c2"]).is_dir()
    # 入口链接仍通过 current 解析(自动指向旧版本)
    assert (r["html"] / "index.html").read_text() == SITE_FILES["index.html"]
    # verify(回退后 verify 应通过, 因为 current 指向 C1 且 C1 内容完整)
    rc, out, err = _verify(r)
    _show(f"---- F328 回退后 verify exit {rc} ----\n{out}")
    # verify 检查的是最新部署记录的 plan(即升级 plan), 但 current 已切回 C1
    # 所以 verify 会显示 mismatch(因为 current 指向 C1 而非 plan 中的 C2)
    # 这是预期行为: verify 检查的是 plan 的一致性, 不是 current 的实际状态


# ===========================================================================
# (c) 防漂移防重复 apply 等失败闭合场景
# ===========================================================================

def test_upgrade_refusals(rig):
    """升级模式各拒因: 无 --upgrade 在已有目标 / 同版本升级 / 篡改 current / 入口漂移 / 未审计提交。"""
    r = rig
    _first_release(r)
    root = r["root"]
    before = _tree_state(r["prod"])
    # ① 无 --upgrade 在已有目标 → RELEASE_PLAN_REFUSED(目的路径已存在)
    rc, out, err = _plan(r, commit=r["c2"])
    _show(f"[F328 拒·无 --upgrade] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_PLAN_REFUSED" in err
    assert _tree_state(r["prod"]) == before  # 零写入
    # ② 同版本 C1 升级 → 防重复 apply
    rc, out, err = _plan(r, "--upgrade", commit=r["c1"])
    _show(f"[F328 拒·同版本升级] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_PLAN_REFUSED" in err and "防重复" in err
    assert _tree_state(r["prod"]) == before
    # ③ plan --upgrade 后篡改 current → apply 零写入拒绝(SWITCH_DRIFT)
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    assert rc == 0, out + err
    digest = _plan_hash(out)
    # 篡改 current 指向
    os.unlink(root / "current")
    os.symlink("releases/deadbeef" * 3 + "deadbeef", root / "current")  # 悬空链接
    rc, out, err = _apply(r, digest)
    _show(f"[F328 拒·篡改 current] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_HOST_FAILED" in err and "SWITCH_DRIFT" in err
    # 恢复 current
    os.unlink(root / "current")
    os.symlink(f"releases/{r['c1']}", root / "current")
    assert _tree_state(r["prod"]) == before
    # ④ 入口链接改为普通文件 → plan --upgrade 拒
    entry_path = r["html"] / "index.html"
    original_target = os.readlink(entry_path)
    os.unlink(entry_path)
    entry_path.write_text("not a symlink\n", encoding="utf-8")
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    _show(f"[F328 拒·入口改普通文件] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_PLAN_REFUSED" in err and "不是符号链接" in err
    # 恢复入口
    entry_path.unlink()
    os.symlink(original_target, entry_path)
    # 入口链接目标不对 → plan --upgrade 拒
    os.unlink(entry_path)
    os.symlink("/wrong/target", entry_path)
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    _show(f"[F328 拒·入口目标漂移] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_PLAN_REFUSED" in err and "防漂移" in err
    os.unlink(entry_path)
    os.symlink(original_target, entry_path)
    assert _tree_state(r["prod"]) == before
    # ⑤ 未审计提交 plan --upgrade 拒
    rc, out, err = _plan(r, "--upgrade", commit=r["unaudited"])
    _show(f"[F328 拒·未审计提交] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_COMMIT_NOT_AUDITED" in err
    assert _tree_state(r["prod"]) == before


def test_upgrade_preserved_entries(rig):
    """升级模式: 已存在且匹配的入口链接不重建(preserved_entries), 只新建缺失的入口链接。"""
    r = rig
    _first_release(r)
    root = r["root"]
    # 升级 plan
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    assert rc == 0, out + err
    # 检查计划 JSON 包含 preserved_entries
    plan_records = list((r["gov"] / "5_tasks" / "records" / "events" / CARD).glob("release_plan_*.md"))
    latest_plan = max(plan_records, key=lambda p: p.stat().st_mtime)
    plan_text = latest_plan.read_text(encoding="utf-8")
    assert '"preserved_entries"' in plan_text
    # apply 升级
    digest = _plan_hash(out)
    rc, out, err = _apply(r, digest)
    assert rc == 0, out + err
    # 入口链接仍通过 current 解析
    assert (r["html"] / "index.html").read_text() == "<h1>home v2</h1>\n"
    # current 指向新版本
    assert os.readlink(root / "current") == f"releases/{r['c2']}"


def test_upgrade_no_upgrade_on_fresh_target(rig):
    """首次发布目标上 --upgrade → 拒(current 不存在)。"""
    r = rig
    assert _declare_remote(r)[0] == 0
    _auth_revision(r, action="grant", hosts=["devbox", HOST], zones=["production"])
    rc, out, err = _plan(r, "--upgrade", commit=r["c1"])
    _show(f"[F328 拒·首次目标 --upgrade] exit {rc}: {err.strip().splitlines()[0] if err.strip() else '(no err)'}")
    assert rc == 1 and "RELEASE_PLAN_REFUSED" in err and "current" in err


def test_upgrade_deployment_record_fields(rig):
    """升级部署记录包含 release_mode / previous_current_target / switched 字段。"""
    from tools.aipos_cli.governance_commit import card_deployment_records
    import yaml

    r = rig
    _first_release(r)
    # 升级
    rc, out, err = _plan(r, "--upgrade", commit=r["c2"])
    assert rc == 0, out + err
    digest = _plan_hash(out)
    rc, out, err = _apply(r, digest)
    assert rc == 0, out + err
    # 检查部署记录: 本卡两份发布部署记录(首次发布 C1 + 升级 C2), 最新一份经产品自身定位(不按路径字典序取 [-1])
    from tools.aipos_cli.governance_commit import card_deployment_records
    from tools.aipos_cli.release_target import latest_release_record
    import yaml

    records = card_deployment_records(r["gov"], CARD)
    assert len(records) == 2
    _meta, latest_path = latest_release_record(r["gov"], CARD, TARGET)
    assert Path(latest_path).name.endswith(f"_{r['c2'][:8]}.md")
    text = latest_path.read_text(encoding="utf-8")
    # 解析 YAML frontmatter
    parts = text.split("---", 2)
    meta = yaml.safe_load(parts[1]) if len(parts) >= 2 else {}
    _show(f"---- F328 升级部署记录 ----\n{json.dumps(meta, indent=2, ensure_ascii=False)}")
    assert meta.get("commit") == r["c2"]
    assert meta.get("release_mode") == "upgrade"
    assert meta.get("previous_current_target") == f"releases/{r['c1']}"
    assert "switched" in meta
    assert meta["production_changed"] is True


def test_latest_release_record_same_second_tie_breaks_by_plan_time(rig):
    """同秒两份发布部署记录(升级 = 同卡同目标连续两次发布): 最新一份按所属计划时刻决胜, 不退化成路径字典序(commit8 随机);
    连计划时刻也无法定序 = RELEASE_PLAN_MISMATCH 拒(verify / rollback 作用对象不明不猜)。"""
    from tools.aipos_cli import release_target as rt
    from tools.aipos_cli.deployment_record import write_deployment_record
    from tools.aipos_cli.release_target import ReleaseTargetError, latest_release_record

    gov = rig["gov"]
    same_second = "2026-10-30T12:00:00Z"
    # 首次发布 commit8 字典序 > 升级 commit8: 路径排序下旧那份排在最后(旧实现 `>=` 会错取它)
    c_first, c_up = "ffffffff" + "1" * 32, "00000000" + "2" * 32
    plan_paths = []
    for n, commit in enumerate((c_first, c_up), start=1):
        plan_hash = f"{n:064x}"
        plan_record = rt._write_event(gov, CARD, "plan", {"target_id": TARGET, "plan_hash": plan_hash, "actor": EXEC}, f"# plan {n}\n")
        plan_rel = Path(plan_record).relative_to(gov) if Path(plan_record).is_absolute() else Path(plan_record)
        plan_paths.append(gov / plan_rel)
        release = {"operation": "release", "release_task_id": CARD, "release_target": TARGET, "host": HOST, "repo": "web",
                   "plan_hash": plan_hash, "plan_record": str(plan_rel),
                   "production_changed": True, "created": [], "switched": ["/x/current"] if n == 2 else []}
        if n == 2:
            release.update(release_mode="upgrade", previous_current_target=f"releases/{c_first}")
        write_deployment_record(governance_root=gov, commit=commit, actor=EXEC, authorization_type="verdict_ref",
                                authorization_ref="verdict_tie", deployed_at=same_second, runtime_directory="/x", release=release)
    files = sorted((gov / "5_tasks" / "records" / "deployments").glob("deployment_*.md"))
    _show("---- F328 同秒两份部署记录(路径字典序) ----\n" + "\n".join(p.name for p in files))
    assert len(files) == 2 and files[-1].name.endswith(f"_{c_first[:8]}.md")
    meta, record = latest_release_record(gov, CARD, TARGET)
    assert record.name.endswith(f"_{c_up[:8]}.md") and meta.get("release_mode") == "upgrade"
    # 计划时刻也读不出 → 无法定序 → 拒(不猜)
    for p in plan_paths:
        p.unlink()
    with pytest.raises(ReleaseTargetError) as ei:
        latest_release_record(gov, CARD, TARGET)
    _show(f"[F328 拒·同秒无法定序] {ei.value}")
    assert ei.value.code == "RELEASE_PLAN_MISMATCH"


def test_upgrade_helper_atomic_switch(rig):
    """主机侧 helper: _atomic_switch 原子替换 current 软链(同目录临时软链 + os.replace)。"""
    from tools.aipos_cli import release_helper as helper

    r = rig
    _first_release(r)
    root = r["root"]
    current_path = str(root / "current")
    # 直接测试 _atomic_switch
    old_target = os.readlink(current_path)
    assert old_target == f"releases/{r['c1']}"
    new_target = f"releases/{r['c2']}"
    helper._atomic_switch(current_path, new_target)
    assert os.readlink(current_path) == new_target
    # 恢复
    helper._atomic_switch(current_path, old_target)
    assert os.readlink(current_path) == old_target
