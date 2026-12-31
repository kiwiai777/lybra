"""AIPOS-F349 — 更新直接启动的服务: 参数默认一项不变, 未写明的变化在停旧进程之前拦下(靶场见 service_release_rig)。"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import service_release_rig as sr  # noqa: E402
from test_aipos_f251_release_surface import _show, rig  # noqa: E402,F401


@pytest.fixture()
def svc(rig):  # noqa: F811
    service = sr.Rig(rig)
    yield service
    service.close()


def _recipe(svc: sr.Rig, argv: list[str], env: dict[str, str] | None = None) -> list[str]:
    path = svc.tmp / "recipe.json"
    path.write_text(json.dumps({"argv": argv, **({"env": env} if env else {})}), encoding="utf-8")
    return ["cat", str(path)]


@pytest.mark.parametrize("case", ["off", "gone"])
def test_script_default_turning_a_switch_off_is_refused_before_stopping(svc, case):
    """事故重现: 运行中两个开关都开, 项目启动配方的默认值关掉一个 / 少了一个 → 预演拒绝, 旧进程不动。"""
    recipe = [t for t in svc.argv() if case != "gone" or not t.startswith("--plan.execute")]
    recipe = [t.replace("--plan.execute=true", "--plan.execute=false") for t in recipe]
    pid = svc.start()
    assert svc.declare(start_recipe=_recipe(svc, recipe))[0] == 0
    rc, out = svc.plan("--package", svc.package("2"))
    _show(f"[事故重现·{case}] exit {rc}\n{out}")
    assert rc == 1 and "RELEASE_PARAMS_CHANGED" in out and "--plan.execute" in out
    assert ("true → false" in out) if case == "off" else ("少了（true → -）" in out)
    assert "把配方改成与运行中一致" in out
    assert svc.pid() == pid and svc.started() == ["1"]
    assert not list(svc.gov.glob("5_tasks/records/events/**/release_plan_*"))


def test_recipe_that_agrees_and_recipe_env(svc):
    svc.start()
    env = {**svc.env(), "ONLY_IN_RECIPE": "x"}
    assert svc.declare(start_recipe=_recipe(svc, svc.argv()))[0] == 0
    assert svc.plan("--package", svc.package("2"))[0] == 0
    _recipe(svc, svc.argv(), {**env, "SCAN_MODE": "off"})
    rc, out = svc.plan("--package", svc.package("2"))
    assert rc == 1 and "环境变量 SCAN_MODE" in out and "on → off" in out and "ONLY_IN_RECIPE" in out


def test_update_keeps_every_parameter_and_rollback_restores_them(svc):
    pid, other = svc.start(), svc.bystander()
    before = {name: sr.raw(pid, name) for name in ("cmdline", "environ")}
    cwd = os.readlink(f"/proc/{pid}/cwd")
    rc, out, err = svc.declare(keep_running=[{"id": "neighbour", "manager": "process", "args": [f"--bystander={svc.tmp}"]}])
    _show(f"[声明]\n{out}{err}")
    assert rc == 0
    package = svc.package("2")
    rc, out = svc.plan("--package", package)
    _show(f"[预演]\n{out}")
    assert rc == 0 and "除包路径外全部照旧" in out and svc.pid() == pid
    digest = out.split("plan_hash=")[1].strip()
    rc, out = svc.apply(digest)
    _show(f"[执行]\n{out}")
    assert rc == 0, out
    new, record = svc.pid(), svc.record()
    assert new != pid and not sr.alive(pid) and sr.alive(other)
    assert sr.raw(new, "cmdline") == before["cmdline"].replace(str(svc.old_package).encode(), record["package_path"].encode())
    assert sr.raw(new, "environ") == before["environ"] and os.readlink(f"/proc/{new}/cwd") == cwd
    assert "version=2" in svc.wait_up()
    wanted = {"release_kind": "service", "service": sr.TARGET, "host": "sim-prod", "outcome": "active", "running": "new", "service_changed": True,
              "production_changed": False, "previous_release_dir": str(svc.old_dir), "previous_package_path": str(svc.old_package), "exit_code": 0}
    assert {k: record[k] for k in wanted} == wanted
    assert Path(record["package_path"]).parent == Path(record["release_dir"]) and Path(record["release_dir"]).parent == svc.root
    assert not list(Path(record["release_dir"]).glob("*bak*")) and len(list(svc.root.glob("*/app-1.py"))) == 1  # 旧包不另拷
    rc, out = svc.verify()
    _show(f"[核对]\n{out}")
    assert rc == 0 and "VERIFY_OK" in out
    rc, out = svc.apply(digest)  # 重跑不再切
    assert rc == 0 and "没有再切一次" in out and svc.pid() == new and svc.started() == ["1", "2"]
    assert len(list(svc.gov.glob("5_tasks/records/deployments/**/deployment_*.md"))) == 1
    rc, out = svc.rollback()
    _show(f"[退回]\n{out}")
    back = svc.pid()
    assert rc == 0 and back != new
    assert {name: sr.raw(back, name) for name in before} == before
    assert svc.verify()[0] == 0 and svc.started() == ["1", "2", "1"]
    assert svc.rollback()[0] == 0 and svc.pid() == back  # 重复退回不再动
    rc, out = svc.apply(digest)
    assert rc == 1 and "已退回更新前的版本" in out and svc.pid() == back
    _rc, out, _err = svc.keep(sr.f251._rt(svc.r, "list"))
    _show(f"[清单]\n{out}")
    assert f"当前运行：{svc.old_dir}" in out


def test_only_named_changes_happen(svc):
    pid = svc.start()
    before = sr.raw(pid, "cmdline").split(b"\0")
    env = sr.raw(pid, "environ").split(b"\0")
    assert svc.declare()[0] == 0
    secret = svc.tmp / "token.txt"
    secret.write_text("New-S3cret-Value-94\n", encoding="utf-8")
    argv = ["--set", "arg:--plan.execute=false", "--set-from", f"env:DB_TOKEN={secret}", "--unset", "env:SCAN_MODE", "--set", "arg:--mode=quick"]
    rc, out = svc.plan(*argv)
    assert rc == 1 and "--reason" in out
    rc, out = svc.plan(*argv, "--reason", "暂停计划执行")
    _show(f"[只改写明的]\n{out}")
    assert rc == 0 and "true → false" in out and "包不变" in out and "New-S3cret" not in out
    assert svc.apply(out.split("plan_hash=")[1].strip())[0] == 0
    now = svc.pid()
    assert [(a, b) for a, b in zip(before, sr.raw(now, "cmdline").split(b"\0")) if a != b] == [
        (b"--plan.execute=true", b"--plan.execute=false"), (b"steady value", b"quick")]
    assert set(env) ^ set(sr.raw(now, "environ").split(b"\0")) == {b"DB_TOKEN=" + sr.SECRETS["env"].encode(), b"DB_TOKEN=New-S3cret-Value-94", b"SCAN_MODE=on"}
    assert svc.record()["change_reason"] == "暂停计划执行" and len(svc.record()["param_changes"]) == 4
    assert "New-S3cret" not in "".join(svc.output)
    for bad, needle in ((["--set", "arg:--plan.execute=false"], "现在就是这个值"), (["--unset", "env:NOPE"], "现在就没有"), (["--set", "oops"], "改动写成"),
                        ([], "不需要更新"), (["--set", "arg:--plan.execute=true", "--package", "/no/such.py"], "没有这个包")):
        rc, out = svc.plan(*bad, *(["--reason", "x"] if bad else []))
        assert rc == 1 and needle in out, (bad, out)


CHANGES = {
    "extra": (lambda a: a + ["--extra.flag=1"], "多出 参数 --extra.flag"),
    "missing": (lambda a: [t for t in a if not t.startswith("--scan")], "参数 --scan.enabled 少了"),
    "repeated": (lambda a: a + ["--plan.execute=true"], "参数 --plan.execute 重复了"),
    "order": (lambda a: a[:2] + [a[3], a[2]] + a[4:], "顺序变了"),
    "value": (lambda a: [t.replace("steady value", "other") for t in a], "没有名字的参数"),
}


@pytest.mark.parametrize("case", [*CHANGES, "env", "config", "restarted"])
def test_drift_between_plan_and_apply_is_refused(svc, case):
    svc.start()
    assert svc.declare()[0] == 0
    digest = svc.planned("--package", svc.package("2"))
    if case in CHANGES:
        change, needle = CHANGES[case]
        svc.restart(change(svc.argv()))
    elif case == "env":
        svc.restart(svc.argv(), {**svc.env(), "DB_TOKEN": "rotated"})
        needle = "环境变量 DB_TOKEN"
    elif case == "config":
        svc.config.write_text("db: {}\n", encoding="utf-8")
        needle = "--config.location"
    else:
        svc.restart_same()
        needle = "被重启过"
    pid, starts = svc.pid(), svc.started()
    rc, out = svc.apply(digest)
    _show(f"[预演后变化·{case}] exit {rc}\n{out}")
    assert rc == 1 and "服务照常运行" in out and needle in out and "重新预演" in out
    assert ("RELEASE_STATE_CHANGED" if case == "restarted" else "RELEASE_PARAMS_CHANGED") in out and svc.pid() == pid and svc.started() == starts


def test_config_changed_since_start_needs_an_explicit_yes(svc):
    pid = svc.start()
    assert svc.declare()[0] == 0
    svc.config.write_text("db:\n  password: another\n", encoding="utf-8")
    os.utime(svc.config, (4102444800,) * 2)
    rc, out = svc.plan("--package", svc.package("2"))
    assert rc == 1 and "--accept=--config.location" in out and svc.pid() == pid
    rc, out = svc.plan("--package", svc.package("2"), "--accept=--config.location", "--reason", "换数据库口令")
    assert rc == 0 and "沿用现在磁盘上的配置文件内容" in out


@pytest.mark.parametrize("case", ["package_gone", "package_altered", "saved_gone", "saved_altered", "salt_gone"])
def test_unreliable_rollback_basis_is_refused_before_switching(svc, case):
    def damage() -> None:
        saved = svc.state_dir() / "before.json"
        if case == "package_gone":
            svc.old_package.unlink()
        elif case == "package_altered":
            svc.old_package.write_text(svc.old_package.read_text() + "# x\n")
        elif case == "saved_gone":
            saved.unlink()
        elif case == "salt_gone":
            (svc.state_dir() / "salt").unlink()
        else:
            saved.write_text(saved.read_text().replace("plan.execute=true", "plan.execute=false"))

    original = svc.old_package.read_bytes()
    pid = svc.start()
    assert svc.declare()[0] == 0
    digest = svc.planned("--package", svc.package("2"))
    damage()
    rc, out = svc.apply(digest)
    _show(f"[退回依据·{case}·更新前] exit {rc}\n{out}")
    assert rc == 1 and "RELEASE_ROLLBACK_UNRELIABLE" in out and svc.pid() == pid and svc.started() == ["1"]
    svc.old_package.write_bytes(original)
    svc.long_ago(svc.old_package)
    assert svc.apply(svc.planned("--package", svc.package("2")))[0] == 0
    now = svc.pid()
    damage()
    rc, out = svc.rollback()
    assert rc == 1 and "RELEASE_ROLLBACK_UNRELIABLE" in out and svc.pid() == now and svc.started() == ["1", "2"]


def test_config_edited_after_update_stops_rollback_until_accepted(svc):
    svc.start()
    assert svc.declare()[0] == 0
    assert svc.apply(svc.planned("--package", svc.package("2")))[0] == 0
    now, old = svc.pid(), svc.config.read_text()
    svc.config.write_text("changed: true\n", encoding="utf-8")
    assert svc.verify()[0] == 3
    rc, out = svc.rollback()
    assert rc == 1 and "更新前的内容存在" in out and svc.pid() == now
    assert (svc.state_dir() / "configs" / "0").read_text() == old
    assert svc.rollback("--accept=--config.location")[0] == 0


def test_declaration_that_would_lose_sight_of_the_new_process(svc):
    pid = svc.start()
    assert svc.declare(run={"manager": "process", "args": ["app-1.py", f"--starts={svc.starts}"]})[0] == 0
    rc, out = svc.plan("--package", svc.package("2"))
    assert rc == 1 and "更新后就认不出" in out and svc.pid() == pid


def test_rollback_still_works_after_the_declaration_was_corrected(svc):
    svc.start()
    svc.bystander()
    assert svc.declare(keep_running=[{"id": "neighbour", "manager": "process", "args": [f"--bystander={svc.tmp}"]}])[0] == 0
    digest = svc.planned("--package", svc.package("2"))
    assert svc.declare(stop_seconds=21)[0] == 0
    rc, out = svc.apply(digest)
    assert rc == 1 and "声明在预演之后改过" in out and svc.started() == ["1"]
    assert svc.apply(svc.planned("--package", svc.package("2")))[0] == 0
    assert svc.declare(ready_seconds=41, keep_running=[])[0] == 0
    assert svc.verify()[0] == 0 and svc.rollback()[0] == 0 and svc.started() == ["1", "2", "1"]


def test_unreachable_host_is_said_plainly(svc):
    svc.start()
    assert svc.declare()[0] == 0
    ssh = svc.tmp / "fakebin" / "ssh"
    ssh.write_text("#!/bin/sh\nexit 255\n", encoding="utf-8")
    rc, out = svc.plan("--package", svc.package("2"))
    _show(f"[连不上] exit {rc}\n{out}")
    assert rc == 1 and "Traceback" not in out and "255" in out


def test_secrets_never_leave_the_host(svc):
    svc.start()
    assert svc.declare()[0] == 0
    package = svc.package("2")
    for argv in (["--package", package], ["--package", package, "--json"]):
        assert svc.plan(*argv)[0] == 0
    digest = json.loads(svc.output[-1])["plan_hash"]
    assert svc.apply(digest)[0] == 0 and svc.verify()[0] == 0 and svc.rollback()[0] == 0
    needles = [v for v in sr.SECRETS.values()] + [hashlib.sha256(v.encode()).hexdigest() for v in sr.SECRETS.values()]
    needles.append(hashlib.sha256(svc.config.read_bytes()).hexdigest())
    seen = "".join(svc.output) + "".join(p.read_text(encoding="utf-8", errors="replace") for p in svc.gov.rglob("*") if p.is_file())
    assert [n for n in needles if n in seen] == []
    state = svc.root / ".lybra-service"
    for path in [state, *state.rglob("*")]:
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), (path, oct(mode))
    assert sr.SECRETS["arg"] in (svc.state_dir() / "before.json").read_text()


def test_declaration_problems_and_other_targets_unchanged(svc):
    for over, needle in (({"run": {"manager": "docker"}}, "认出服务"), ({"environment": "staging"}, "test / production"), ({"oops": 1}, "oops"),
                         ({"checks": [{"id": "a"}]}, "checks[0]"), ({"package": "a/b.jar"}, "package"), ({"stop_seconds": 0}, "stop_seconds"),
                         ({"run": None}, "缺少 run"), ({"release_root": "/etc"}, "禁区")):
        rc, out, err = svc.declare(**over)
        assert rc == 1 and needle in err, (over, err)
    rc, _out, err = svc.declare("--allow", "index.html")
    assert rc == 2 and "--service" in err
    rc, _out, err = svc.keep(sr.f251._rt(svc.r, "declare", "--id", "x", "--host", "sim-prod", "--confirm"))
    assert rc == 2 and "--entry" in err
    svc.start()
    assert svc.declare()[0] == 0
    rc, out = svc.plan("--upgrade")
    assert rc == 1 and "选项与发布目标的类别不符" in out


def test_authorization_and_audit_by_environment(svc):
    """测试环境: 不要求 production 禁区, 未审提交只提示; 生产环境照旧。"""
    card = svc.gov / "5_tasks" / "queue" / "claimed" / "web-3.md"
    card.write_text(card.read_text().replace('authorization_zones: ["production"]', "authorization_zones: []"), encoding="utf-8")
    svc.start()
    assert svc.declare()[0] == 0
    rc, out = svc.plan("--package", svc.package("2"), commit=svc.r["unaudited"])
    assert rc == 0 and "没有独立审计结论；测试环境可以继续" in out
    sr.f251._auth_revision(svc.r, action="grant", hosts=["devbox"], zones=[])
    rc, out = svc.apply(out.split("plan_hash=")[1].strip())
    assert rc == 1 and "RELEASE_NOT_AUTHORIZED" in out  # 本卡所用授权不含这台主机
    sr.f251._auth_revision(svc.r, action="extend", hosts=["sim-prod"], zones=[])
    assert svc.declare(environment="production")[0] == 0
    rc, out = svc.plan("--package", svc.package("2"), commit=svc.r["unaudited"])
    assert rc == 1 and "RELEASE_COMMIT_NOT_AUDITED" in out
    digest = svc.planned("--package", svc.package("2"))
    rc, out = svc.apply(digest)
    assert rc == 1 and "RELEASE_ZONE_UNDECLARED" in out and svc.started() == ["1"]


def test_package_must_be_the_artifact_the_audit_checked(svc, monkeypatch):
    """AIPOS-F355: 产品登记过这次构建的制品 = 计划只收同一份, 而且要早于审计裁决; 没有登记过 = 照旧, 附一句说明。"""
    from tools.aipos_cli import service_release
    from tools.aipos_cli.evidence_ledger import archive_product_run

    svc.start()
    assert svc.declare()[0] == 0
    package = svc.package("2")
    rc, out = svc.plan("--package", package)
    assert rc == 0 and "没有登记过制品" in out, out
    log = svc.tmp / "build.log"
    log.write_text("built\n", encoding="utf-8")
    sha = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (package, log)}
    done = archive_product_run(svc.gov, task_id=sr.f251.CARD, repo=str(svc.r["web"]), commit_sha=svc.r["audited"], tree_hash=svc.r["tree"],
                               env_fingerprint="env1:x", command_signature="bash build.sh", outcome="PASS", log_path=str(log), log_sha256=sha[log],
                               artifacts=[{"path": str(package), "sha256": sha[package]}], scope_paths=[], run_dir=str(svc.tmp / "run"), extra={})
    assert done["ok"], done
    monkeypatch.setattr(service_release, "_verdict_at", lambda *a: "2999-01-01T00:00:00Z")
    rc, out = svc.plan("--package", package)
    assert rc == 0 and done["evidence_id"] in out, out
    rc, out = svc.plan("--package", svc.package("3"))
    assert rc != 0 and "RELEASE_PLAN_REFUSED" in out and sha[package] in out, out
    monkeypatch.setattr(service_release, "_verdict_at", lambda *a: "2000-01-01T00:00:00Z")
    rc, out = svc.plan("--package", package)
    assert rc != 0 and "晚于审计裁决" in out, out
