"""AIPOS-F349 — 新版起不来 / 检查不过 / 连接断开 / 旧进程不退出, 以及 systemd 服务(靶场见 service_release_rig)。"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import service_release_rig as sr  # noqa: E402
from test_aipos_f251_release_surface import _show, rig  # noqa: E402,F401
from test_aipos_f349_service_release import svc  # noqa: E402,F401
from tools.aipos_cli.tests import fixture_procs  # noqa: E402

UNIT = "demo-api.service"


@pytest.mark.parametrize("mode, outcome, running, words", [("crash", "start_failed", "none", "启动后进程就退出了"),
                                                           ("sick", "check_failed", "new", "检查 scan 没过：返回状态 503")])
def test_bad_new_version_is_reported_with_the_way_back(svc, mode, outcome, running, words):  # noqa: F811
    svc.start()
    assert svc.declare(ready_seconds=8)[0] == 0
    digest = svc.planned("--package", svc.package("2", mode))
    rc, out = svc.apply(digest)
    _show(f"[新版有问题·{mode}] exit {rc}\n{out}")
    record = svc.record()
    assert rc == 1 and words in out and "release rollback" in out and (record["outcome"], record["running"]) == (outcome, running)
    rc, again = svc.apply(digest)  # 重跑: 同样如实报告, 不再切
    assert rc == 1 and words in again and svc.started() == ["1", "2"]
    assert svc.rollback()[0] == 0 and "version=1 scan=running" in svc.wait_up() and svc.started() == ["1", "2", "1"]


@pytest.mark.parametrize("mode", ["crash", "sick"])
def test_auto_rollback_goes_back_once(svc, mode):  # noqa: F811
    pid = svc.start()
    before = sr.raw(pid, "cmdline"), sr.raw(pid, "environ")
    assert svc.declare(ready_seconds=8)[0] == 0
    rc, out = svc.apply(svc.planned("--package", svc.package("2", mode), "--auto-rollback"))
    _show(f"[自动退回·{mode}] exit {rc}\n{out}")
    now = svc.pid()
    assert rc == 1 and "已退回更新前的版本和参数" in out and (sr.raw(now, "cmdline"), sr.raw(now, "environ")) == before
    assert svc.record()["outcome"] == "rolled_back" and svc.started() == ["1", "2", "1"]
    assert svc.verify()[0] == 0


def test_connection_lost_while_switching(svc):  # noqa: F811
    """切换中断线: 主机自己走完; 先报结果未知, 重跑拿到真实结果, 不切第二次。"""
    svc.start()
    assert svc.declare()[0] == 0
    digest = svc.planned("--package", svc.package("2"))
    svc.flaky_ssh("switch")
    rc, out = svc.apply(digest)
    _show(f"[切换中断线] exit {rc}\n{out}")
    assert rc == 1 and "结果未知" in out and "重跑不会再切一次" in out and svc.record()["outcome"] == "unknown"
    svc.steady_ssh()
    rc, out = svc.apply(digest)
    _show(f"[重跑] exit {rc}\n{out}")
    assert rc == 0 and "没有再切一次" in out and svc.started() == ["1", "2"] and svc.record()["outcome"] == "active"


def test_connection_lost_while_uploading(svc):  # noqa: F811
    pid = svc.start()
    assert svc.declare()[0] == 0
    digest = svc.planned("--package", svc.package("2"))
    svc.flaky_ssh("upload")
    rc, out = svc.apply(digest)
    assert rc == 1 and "没有传完整" in out and svc.pid() == pid and not list(svc.root.glob("*/*.part*"))
    svc.steady_ssh()
    assert svc.apply(digest)[0] == 0 and svc.started() == ["1", "2"]


def test_old_process_that_will_not_stop_is_not_killed(svc):  # noqa: F811
    svc.package("1", "stubborn", folder=svc.old_dir)
    svc.long_ago(svc.old_package)
    pid = svc.start()
    assert svc.declare(stop_seconds=1)[0] == 0
    rc, out = svc.apply(svc.planned("--package", svc.package("2")))
    _show(f"[旧进程不退出] exit {rc}\n{out}")
    assert rc == 1 and "没有强杀" in out and "更新前的版本" in out and svc.pid() == pid and svc.started() == ["1"]
    os.kill(pid, 9)  # 过后它自己退了: 仍能用退回命令把旧版起回来
    assert svc.rollback()[0] == 0 and svc.started() == ["1", "1"]


def test_neighbour_that_changed_is_reported(svc):  # noqa: F811
    svc.start()
    svc.bystander()
    assert svc.declare(keep_running=[{"id": "neighbour", "manager": "process", "args": [f"--bystander={svc.tmp}"]}])[0] == 0
    digest = svc.planned("--package", svc.package("2"))
    fixture_procs.reap(svc.procs.pop())
    rc, out = svc.apply(digest)
    assert rc == 1 and "声明为不动的服务 neighbour 变了" in out and svc.started() == ["1"]


def test_package_already_on_the_host_is_used_in_place(svc):  # noqa: F811
    svc.start()
    assert svc.declare()[0] == 0
    folder = svc.root / "second" / "jar"
    folder.mkdir(parents=True)
    package = svc.package("2", folder=folder)
    rc, out = svc.plan("--host-package", svc.package("3"))
    assert rc == 1 and "不是发布目录" in out
    assert svc.apply(svc.planned("--host-package", package))[0] == 0
    assert svc.record()["release_dir"] == str(svc.root / "second") and svc.record()["package_path"] == str(package)


# ---------------------------------------------------------------------------
# systemd
# ---------------------------------------------------------------------------

@pytest.fixture()
def unit(svc, monkeypatch):  # noqa: F811
    """服务由(假的)systemd 管: 定义走一个启动脚本, 运行中的进程带着脚本给不出的两个「开」。"""
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    fake = svc.tmp / "fakebin" / "systemctl"
    fake.write_text(sr.FAKE_SYSTEMCTL.replace("@PYTHON@", sys.executable).replace("@STORE@", str(svc.tmp / "systemd.json")), encoding="utf-8")
    fake.chmod(0o755)
    svc.units = Path(os.environ["HOME"]) / ".config" / "systemd" / "user"
    svc.units.mkdir(parents=True)
    tag = fixture_procs.spawn(["sleep", "0"])  # 借一个登记标签, 收尾时按它清掉本单元起过的进程
    svc.procs.append(tag)
    svc.env_file = svc.tmp / "srv" / "api.env"
    svc.env_file.write_text(f'DB_TOKEN="{sr.SECRETS["env"]}"\nODD="a \\"q\\" \\$x %h \\\\ end\nsecond line"\n', encoding="utf-8")
    svc.long_ago(svc.env_file)
    command = " ".join('"%s"' % t for t in svc.argv())
    (svc.units / UNIT).write_text(f"[Service]\nType=simple\nExecStart={command}\nWorkingDirectory={svc.old_dir}\nEnvironmentFile={svc.env_file}\n"
                                  f'Environment=SCAN_MODE=on "NOTE=two words" {fixture_procs.FIXTURE_TAG_ENV}={tag.fixture_tag}\n', encoding="utf-8")
    svc.dropin = svc.units / f"{UNIT}.d" / "zz-lybra-release.conf"
    os.system("systemctl --user start " + UNIT)
    svc.wait_up()
    return svc


RUN = {"manager": "systemd", "unit": UNIT, "scope": "user"}


def _params(pid: int) -> tuple[bytes, set[bytes]]:
    return sr.raw(pid, "cmdline"), {e for e in sr.raw(pid, "environ").split(b"\0") if not e.startswith(b"INVOCATION_ID=")}


def test_systemd_service_update_and_rollback(unit):
    pid = unit.pid()
    before = _params(pid)
    assert unit.declare(run=RUN)[0] == 0
    # 定义事后被改成「关」, 也少了一个变量: 正在运行的仍是「开」
    text = (unit.units / UNIT).read_text()
    (unit.units / UNIT).write_text(text.replace("SCAN_MODE=on", "SCAN_MODE=off").replace("--plan.execute=true", "--plan.execute=false"))
    unit.env_file.write_text("", encoding="utf-8")
    os.system("systemctl --user daemon-reload")
    rc, out = unit.plan("--package", unit.package("2"))
    _show(f"[systemd 预演]\n{out}")
    assert rc == 0 and "定义的启动命令与正在运行的不同" in out and "DB_TOKEN" in out and "SCAN_MODE" in out and not unit.dropin.exists()
    rc, out = unit.apply(out.split("plan_hash=")[1].strip())
    _show(f"[systemd 执行]\n{out}")
    assert rc == 0, out
    new = unit.pid()
    assert new != pid and _params(new) == (before[0].replace(str(unit.old_package).encode(), unit.record()["package_path"].encode()), before[1])
    assert sr.SECRETS["env"] not in unit.dropin.read_text() and unit.dropin.stat().st_mode & 0o777 == 0o600
    assert unit.verify()[0] == 0
    # 接着再改一项: 上次固定的值不丢
    rc, out = unit.plan("--set", "arg:--plan.execute=false", "--reason", "暂停计划")
    assert rc == 0, out
    assert unit.apply(out.split("plan_hash=")[1].strip())[0] == 0
    assert _params(unit.pid())[1] == before[1] and b"--plan.execute=false" in _params(unit.pid())[0]
    assert unit.rollback()[0] == 0
    assert b"--plan.execute=true" in _params(unit.pid())[0] and _params(unit.pid())[1] == before[1]
    assert unit.started() == ["1", "2", "2", "2"]


def test_systemd_override_that_wins_is_caught_before_stopping(unit):
    pid = unit.pid()
    assert unit.declare(run=RUN)[0] == 0
    digest = unit.planned("--package", unit.package("2"))
    unit.dropin.parent.mkdir()
    (unit.dropin.parent / "zzz-local.conf").write_text(f"[Service]\nExecStart=\nExecStart={sys.executable} {unit.old_package} --plan.execute=false\n")
    rc, out = unit.apply(digest)
    _show(f"[别的附加配置盖过] exit {rc}\n{out}")
    assert rc == 1 and "RELEASE_PARAMS_CHANGED" in out and "别的附加配置" in out
    assert unit.pid() == pid and unit.started() == ["1"] and not unit.dropin.exists()


def test_systemd_auto_rollback_and_dependents(unit):
    before = _params(unit.pid())
    assert unit.declare(run=RUN, ready_seconds=8)[0] == 0
    rc, out = unit.apply(unit.planned("--package", unit.package("2", "sick"), "--auto-rollback"))
    assert rc == 1 and "已退回更新前的版本和参数" in out and _params(unit.pid()) == before
    with (unit.units / UNIT).open("a") as handle:
        handle.write("X-RequiredBy=other.service\n")
    os.system("systemctl --user daemon-reload")
    assert unit.declare(run=RUN, keep_running=[{"id": "other", "manager": "systemd", "unit": "other.service", "scope": "user"}])[0] == 0
    rc, out = unit.plan("--package", unit.package("3"))
    assert rc == 1 and "会一起停下" in out


# ---------------------------------------------------------------------------
# 文案与声明
# ---------------------------------------------------------------------------

def test_every_problem_has_a_sentence_in_both_languages():
    from tools.aipos_cli import release_target as rt
    from tools.aipos_cli.i18n import block_problems, has_cjk, placeholder_problems

    texts = rt.verb_declaration()["texts"]
    assert not block_problems(texts) and not placeholder_problems(texts)
    source = (REPO_ROOT / "tools/aipos_cli/service_release_helper.py").read_text(encoding="utf-8")
    used = set(re.findall(r'_p\("([a-z0-9_]*[a-z0-9])"', source)) | {"param_changed", "param_missing", "param_extra", "param_repeated"}
    used |= {f"{side}_package_{what}" for side in ("old", "new", "running") for what in ("missing", "altered")}
    used |= {"config_changed_rollback", "package_ambiguous", "package_not_found"}
    declared = set(texts["zh"]["problems"])
    assert used == declared, (used ^ declared)

    def leaves(table):
        for value in table.values():
            yield from leaves(value) if isinstance(value, dict) else [value]

    assert not [t for t in leaves(texts["en"]) if has_cjk(t)]
