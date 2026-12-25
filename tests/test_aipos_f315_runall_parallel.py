"""AIPOS-F315: run-all 文件级并发执行器(tools/aipos_cli/runall_discovery.py --jobs)的行为契约。

覆盖卡面 件③ (a)–(e):
  (a) 并发度解析: --jobs > LYBRA_RUNALL_JOBS > CPU 自适应缺省; run-all.sh 透传参数并打印「并发度:」行
  (b) 并行真的并行: jobs=3 时间线重叠, jobs=1 不重叠; 两轮判定(failure_set: 文件 / 节点 / known-failure / exclude / 退出码)完全一致
  (c) 多行输出整段原子: 并发轮里每个文件段内的行与串行轮逐段相同, 段内永不夹杂进度行 / 他文件的行
  (d) 非法并发度: 退出码 1, 一个测试都不跑(哨兵文件不存在), 来源标注(--jobs / LYBRA_RUNALL_JOBS)
  (e) 每文件 HOME 与孤儿进程守卫标记互不相同, run 级标记全轮共享, 旁观进程不被误杀;
      并发下真实治理根守卫: 沙箱生效 → 仅信息不判红, 无沙箱 → 红 + 提示 --jobs 1
  外加: SIGTERM 停机路径收尸(线程池取消 + 按轮级标记清掉全部在跑测试进程)。
所有嵌套执行器运行都在 tmp_path 下的假产品仓 / 假「真实」HOME(同 F116 夹具形), 不碰真实治理根。
嵌套执行器在 run-all 全量里跑在外层沙箱内: auto 在此落到 Landlock(bwrap 不可嵌套), 直接跑时落到 bwrap, 两者都是沙箱生效。"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools.aipos_cli import runall_discovery  # noqa: E402
from tools.aipos_cli.runall_home import RUNALL_HOME_PREFIX  # noqa: E402  (AIPOS-F331: 临时 HOME 前缀唯一声明)
from tools.aipos_cli.workspace_config import default_test_contract  # noqa: E402

RUNALL = "tests/run-all.sh"
JOBS_ENV = runall_discovery.JOBS_ENV
MAX_JOBS = runall_discovery.MAX_JOBS
_SECTION_RE = re.compile(r"^── (\S+)")
_SANDBOX_RE = re.compile(r"\[runall_discovery\] 隔离:(bwrap|landlock)\(只读: ")
_INVALID_BAD = ["0", "-1", "abc", "1.5", "", " ", "2x", "x2", "２", "+2", "2.0", "0x2", "1e0", str(MAX_JOBS + 1), "99", "1,2"]
_GIT_ID = ["-c", "user.name=f315", "-c", "user.email=f315@example.invalid"]


# ---------------------------------------------------------------------------
# 夹具(同 tests/test_aipos_f116_test_hygiene.py 形: 假产品仓 + 假「真实」HOME 指向一个 git 治理仓)
# ---------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def _fake_real_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "real-home"
    root = tmp_path / "real-home-root"
    for project in ("alpha", "beta"):
        (root / project / "governance").mkdir(parents=True)
        (root / project / "5_tasks" / "queue" / "pending").mkdir(parents=True)
        (root / project / "governance" / "enrollment_log.md").write_text("# enrollment log\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, *_GIT_ID, "add", "-A")
    _git(root, *_GIT_ID, "commit", "-q", "-m", "governance truth")
    (home / ".lybra").mkdir(parents=True)
    (home / ".lybra" / "config.json").write_text(json.dumps({"config_version": 2, "home_root": str(root)}), encoding="utf-8")
    return home, root


def _product_repo(tmp_path: Path, tests: dict[str, str], directives: str = "") -> Path:
    repo = tmp_path / "product"
    (repo / "tests").mkdir(parents=True)
    (repo / RUNALL).write_text("#!/usr/bin/env bash\n# lybra-runall: discover\n" + directives, encoding="utf-8")
    for name, body in tests.items():
        (repo / "tests" / name).write_text(body, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    return repo


def _run(repo: Path, home: Path, *, jobs: int | None = None, mode: str | None = None) -> tuple[int, str]:
    """嵌套跑一次执行器(mode=None = 声明缺省 auto; 串行回退路径 = jobs=None / 1)。"""
    out = io.StringIO()
    contract = {**default_test_contract(), "runall_path": RUNALL}
    if mode is not None:
        contract["isolation"] = {**contract["isolation"], "mode": mode, "source": "夹具钉(验证守卫判定路径)"}
    rc = runall_discovery.run(repo, RUNALL, contract, out=out, guard_env={"HOME": str(home)}, jobs=jobs)
    return rc, out.getvalue()


def _timeline_test(name: str, tl: Path, seconds: float, extra: str = "") -> str:
    """一个 pytest 文件: 落时间线(start/HOME/标记 → 睡 seconds 秒 → end)。时间线目录由本用例进程先建好。"""
    tl.mkdir(parents=True, exist_ok=True)
    return (
        "import os, time\n"
        "from pathlib import Path\n"
        f"TL = Path({str(tl)!r})\n"
        f"NAME = {name!r}\n\n"
        "def test_timeline():\n"
        "    (TL / f'{NAME}.start').write_text(str(time.time()))\n"
        "    (TL / f'{NAME}.home').write_text(os.environ['HOME'] + '|' + os.environ.get('RUNALL_ISOLATED_HOME', ''))\n"
        "    (TL / f'{NAME}.marks').write_text('\\n'.join(sorted(k for k in os.environ if k.startswith('RUNALL_'))))\n"
        f"    time.sleep({seconds!r})\n"
        "    (TL / f'{NAME}.end').write_text(str(time.time()))\n"
        + extra
    )


def _echo_test(name: str, lines: int) -> str:
    """一个 bash 文件: 逐行输出(每行间隔 10ms)——用来验证并发轮里多行输出整段不交错。"""
    return f"for i in $(seq 1 {lines}); do echo '{name} line '$i; sleep 0.01; done\n"


def _span(tl: Path, name: str) -> tuple[float, float]:
    start = float((tl / f"{name}.start").read_text())
    end = float((tl / f"{name}.end").read_text())
    return start, end


def _verdict(text: str, path: str) -> str:
    match = re.search(rf"^([✓✗]) {re.escape(path)} (PASS|FAIL)$", text, re.M)
    assert match, f"无 {path} 判定行"
    return match.group(2)


def _sections(text: str) -> dict[str, list[str]]:
    """── <path> 段(段头之后, 止于 ✓/✗ 判定行)→ 段内行。"""
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = _SECTION_RE.match(line)
        if match:
            current = match.group(1)
            out[current] = []
            continue
        if current is not None:
            if line.startswith(("✓ ", "✗ ")):
                current = None
                continue
            out[current].append(line)
    return out


def _section_order(text: str) -> list[str]:
    return [m.group(1) for m in map(_SECTION_RE.match, text.splitlines()) if m]


def _sandbox_backend(text: str) -> str | None:
    match = _SANDBOX_RE.search(text)
    return match.group(1) if match else None


def _sandbox_or_skip(text: str) -> str:
    backend = _sandbox_backend(text)
    if backend is None:
        pytest.skip("本机无可用沙箱(bwrap / Landlock 都不可用), 并发沙箱守卫路径无法验证")
    return backend


# ===========================================================================
# (a) 并发度解析: --jobs > LYBRA_RUNALL_JOBS > CPU 自适应; 非法 fail-closed
# ===========================================================================
def test_a_parse_jobs_accepts_1_to_max_only():
    for raw in ("1", "2", f"{MAX_JOBS}", " 3 ", "\t4\n"):
        assert runall_discovery.parse_jobs(raw, source="--jobs") == int(raw), raw
    for raw in _INVALID_BAD:
        with pytest.raises(ValueError) as info:
            runall_discovery.parse_jobs(raw, source="--jobs")
        assert f"--jobs={raw!r}" in str(info.value) and f"1..{MAX_JOBS}" in str(info.value), raw


def test_a_resolve_jobs_precedence_cli_then_env_then_cpu_default(monkeypatch):
    monkeypatch.delenv(JOBS_ENV, raising=False)
    assert runall_discovery.resolve_jobs("3", {JOBS_ENV: "2"}, cpu_count=12) == (3, "--jobs")
    assert runall_discovery.resolve_jobs(None, {JOBS_ENV: "2"}, cpu_count=12) == (2, JOBS_ENV)
    assert runall_discovery.resolve_jobs(None, {}, cpu_count=12) == (runall_discovery.default_jobs(12), f"缺省 min({MAX_JOBS}, max(1, cpu_count 12 // 2))")
    # 缺省公式 = min(MAX_JOBS, max(1, cpu // 2)); 无 CLI 无环境变量时才读 os.cpu_count()
    assert [runall_discovery.default_jobs(c) for c in (1, 2, 3, 4, 11, 12, 13, 64, None)] == [1, 1, 1, 2, 5, 6, 6, 6, 6]
    monkeypatch.setattr(runall_discovery.os, "cpu_count", lambda: 10)
    assert runall_discovery.resolve_jobs(None, {}) == (5, f"缺省 min({MAX_JOBS}, max(1, cpu_count 10 // 2))")
    monkeypatch.setattr(runall_discovery.os, "cpu_count", lambda: None)  # cpu_count() 可能返回 None → 当 1
    assert runall_discovery.resolve_jobs(None, {}) == (1, f"缺省 min({MAX_JOBS}, max(1, cpu_count 1 // 2))")
    for raw in _INVALID_BAD:
        with pytest.raises(ValueError) as info:
            runall_discovery.resolve_jobs(None, {JOBS_ENV: raw}, cpu_count=12)
        assert f"{JOBS_ENV}={raw!r}" in str(info.value), raw


def test_a_invalid_jobs_fail_closed_nothing_runs(tmp_path, monkeypatch, capsys):
    home, _root = _fake_real_home(tmp_path)
    sentinel = tmp_path / "sentinel.txt"
    repo = _product_repo(tmp_path, {"test_a.py": f"from pathlib import Path\n\ndef test_x():\n    Path({str(sentinel)!r}).write_text('ran')\n"})
    monkeypatch.delenv(JOBS_ENV, raising=False)
    base = ["--runall", RUNALL, "--repo-root", str(repo)]
    for argv, env_value, needle in (
        ([*base, "--jobs", "0"], None, "--jobs='0'"),
        ([*base, "--jobs=7"], None, "--jobs='7'"),
        ([*base, "--jobs", "abc"], None, "--jobs='abc'"),
        ([*base], "0", f"{JOBS_ENV}='0'"),
        ([*base, "--list"], "x", f"{JOBS_ENV}='x'"),  # --list 同样 fail-closed
    ):
        if env_value is None:
            monkeypatch.delenv(JOBS_ENV, raising=False)
        else:
            monkeypatch.setenv(JOBS_ENV, env_value)
        capsys.readouterr()
        rc = runall_discovery.main(argv)
        out = capsys.readouterr().out
        assert rc == 1 and "✗ 并发度取值非法: " + needle in out, (argv, env_value, out)
        assert "不跑测试" in out and "── " not in out, out
        assert not sentinel.exists(), "非法并发度下仍有测试被执行(fail-closed 破口)"
    # 合法 CLI + 非法环境变量: 以 CLI 为准, 照常执行(CLI 优先级最高, 环境变量根本不读)
    monkeypatch.setenv(JOBS_ENV, "0")
    capsys.readouterr()
    rc = runall_discovery.main([*base, "--jobs", "1"])
    out = capsys.readouterr().out
    assert rc == 0 and "并发度: jobs=1(来源 --jobs)" in out and _verdict(out, "tests/test_a.py") == "PASS", out
    assert sentinel.exists()


def test_a_main_header_prints_jobs_and_source(tmp_path, monkeypatch, capsys):
    home, _root = _fake_real_home(tmp_path)
    repo = _product_repo(tmp_path, {"test_a.py": "def test_x():\n    pass\n"})
    base = ["--runall", RUNALL, "--repo-root", str(repo)]
    monkeypatch.delenv(JOBS_ENV, raising=False)
    rc = runall_discovery.main([*base, "--jobs", "2"])
    out = capsys.readouterr().out
    assert rc == 0 and "并发度: jobs=2(来源 --jobs)" in out, out
    monkeypatch.setenv(JOBS_ENV, "3")
    rc = runall_discovery.main(base)
    out = capsys.readouterr().out
    assert rc == 0 and f"并发度: jobs=3(来源 {JOBS_ENV})" in out, out
    monkeypatch.delenv(JOBS_ENV, raising=False)
    rc = runall_discovery.main(base)
    out = capsys.readouterr().out
    expected = runall_discovery.default_jobs()
    assert rc == 0 and re.search(rf"并发度: jobs={expected}\(来源 缺省 min\({MAX_JOBS}, max\(1, cpu_count \d+ // 2\)\)\)", out), out
    # 执行器头部「并发度:」行每轮都有且只有一行(串行 / 并发两种变体)
    assert len(re.findall(r"^\[runall_discovery\] 并发度: jobs=\d+\(来源 .+\)", out, re.M)) == 1, out


def test_a_runall_sh_passes_args_through_and_prints_jobs(tmp_path):
    """真实 tests/run-all.sh: 透传 --jobs / --list, 打印「并发度:」预告行; 非法并发度经执行器 fail-closed(退出码 1, SOME TESTS FAILED)。"""
    env = {k: v for k, v in os.environ.items() if k != JOBS_ENV}
    for argv, needle in ((["--list"], "并发度: jobs=auto("), (["--jobs", "2", "--list"], "并发度: jobs=2("),
                         (["--jobs=4", "--list"], "并发度: jobs=4("), (["--list", "--jobs", "3"], "并发度: jobs=3(")):
        proc = subprocess.run(["bash", RUNALL, *argv], cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert needle in proc.stdout and "run\tpytest\ttests/" in proc.stdout, (argv, proc.stdout)
    proc = subprocess.run(["bash", RUNALL, "--list"], cwd=_REPO_ROOT, env={**env, JOBS_ENV: "5"}, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0 and "并发度: jobs=5(" in proc.stdout, proc.stdout
    for argv, env_value, needle in ((["--jobs", "0"], None, "--jobs='0'"), ([], "0", f"{JOBS_ENV}='0'")):
        proc = subprocess.run(["bash", RUNALL, *argv], cwd=_REPO_ROOT, env=env if env_value is None else {**env, JOBS_ENV: env_value},
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "✗ 并发度取值非法: " + needle in proc.stdout and "SOME TESTS FAILED" in proc.stdout, proc.stdout
        assert "── " not in proc.stdout.split("SOME TESTS FAILED")[0].split("✗ 并发度取值非法")[1], proc.stdout  # 一个文件段都没有


def test_a_schema_declares_jobs_env_single_source():
    """F106 门: 产品代码用到的环境变量须在 config.schema environment_variables 声明(同一读法: 直接读 schema 文件)。"""
    cfg = json.loads((Path(_REPO_ROOT) / "schema" / "config.schema.json").read_text(encoding="utf-8"))
    variables = cfg["environment_variables"]["variables"]
    assert JOBS_ENV in variables and variables[JOBS_ENV].get("type") == "string" and "runall_discovery" in variables[JOBS_ENV]["description"]
    assert variables[JOBS_ENV]["description"].count("runall_discovery.resolve_jobs") == 1


# ===========================================================================
# (b) 并行真的并行; 判定 / 失败集合与串行一致
# ===========================================================================
_TIMELINE_NAMES = ["test_a.py", "test_b.py", "test_c.py", "test_d.py"]


def test_b_parallel_files_overlap_in_time_and_sections_keep_plan_order(tmp_path):
    home, _root = _fake_real_home(tmp_path)
    tl = tmp_path / "tl"
    repo = _product_repo(tmp_path, {n: _timeline_test(n, tl, 0.8) for n in _TIMELINE_NAMES})
    t0 = time.monotonic()
    rc, text = _run(repo, home, jobs=3)
    wall = time.monotonic() - t0
    assert rc == 0, text
    assert "并发度: jobs=3(来源 参数 jobs); 文件级并发执行" in text, text
    assert _section_order(text) == [f"tests/{n}" for n in _TIMELINE_NAMES], text  # 段按计划顺序整段写出
    for n in _TIMELINE_NAMES:
        assert _verdict(text, f"tests/{n}") == "PASS", text
    assert len(re.findall(r"^\[runall_discovery\] ▶ 开始 tests/", text, re.M)) == 4, text
    assert len(re.findall(r"^\[runall_discovery\] ✔ 完成 tests/", text, re.M)) == 4, text
    spans = [_span(tl, n) for n in _TIMELINE_NAMES]
    assert max(s for s, _ in spans[:3]) < min(e for _, e in spans[:3]), spans  # 前 3 个文件同时在跑
    assert spans[3][0] >= min(e for _, e in spans[:3]) - 0.05, spans  # 第 4 个等首个 worker 空出才开始
    assert max(e for _, e in spans) - min(s for s, _ in spans) < 3 * 0.8, spans  # 串行至少 3.2s
    assert re.search(r"^\[runall_discovery\] 用时 \d+s\(并发度 jobs=3, 来源 参数 jobs; 执行 4 个文件\)$", text, re.M), text
    assert wall < 30, wall


def test_b_jobs1_is_the_exact_serial_fallback_with_identical_verdicts(tmp_path):
    home, _root = _fake_real_home(tmp_path)
    tl = tmp_path / "tl"
    repo = _product_repo(tmp_path, {n: _timeline_test(n, tl, 0.4) for n in _TIMELINE_NAMES})
    rc, text = _run(repo, home, jobs=1)
    assert rc == 0, text
    assert "并发度: jobs=1(来源 参数 jobs); 串行执行(精确回退路径)" in text, text
    assert "▶" not in text and "✔" not in text, text
    assert _section_order(text) == [f"tests/{n}" for n in _TIMELINE_NAMES], text
    spans = [_span(tl, n) for n in _TIMELINE_NAMES]
    for (_, end), (start, _) in zip(spans, spans[1:]):
        assert end <= start, spans  # 一个结束后下一个才开始
    assert runall_discovery.failure_set(text, rc, RUNALL) == []
    # jobs=None(程序化缺省)与 jobs=1 同一条串行路径: 不读环境变量
    tl2 = tmp_path / "tl2"
    repo2 = _product_repo(tmp_path / "again", {n: _timeline_test(n, tl2, 0.01) for n in _TIMELINE_NAMES})
    rc2, text2 = _run(repo2, home)
    assert rc2 == 0 and "并发度: jobs=1(来源 程序化调用缺省(串行)); 串行执行(精确回退路径)" in text2, text2


def test_b_parallel_verdicts_match_serial_with_known_failure_exclude_and_new_failure(tmp_path):
    home, _root = _fake_real_home(tmp_path)
    tests = {
        "test_a.py": "def test_ok():\n    pass\n",
        "test_b.py": "def test_known_red():\n    assert False, 'known'\n",
        "test_c.py": "def test_excluded():\n    assert False, 'excluded'\n",
        "test_d.py": "def test_new_red():\n    assert False, 'new'\n",
        "test_e.py": (
            "import pytest\n\n"
            "@pytest.mark.parametrize('n', [1, 2])\n"
            "def test_node(n):\n"
            "    assert n == 2, f'node {n}'\n"
        ),
    }
    directives = (
        "# lybra-runall: known-failure tests/test_b.py 存量红\n"
        "# lybra-runall: exclude tests/test_c.py 并发演示: 声明排除\n"
        "# lybra-runall: known-failure tests/test_e.py::test_node[1] 节点级存量红\n"
    )
    repo_p = _product_repo(tmp_path / "par", tests, directives)
    repo_s = _product_repo(tmp_path / "ser", tests, directives)
    rc_p, text_p = _run(repo_p, home, jobs=3)
    rc_s, text_s = _run(repo_s, home, jobs=1)
    assert rc_p == rc_s == 1, (rc_p, rc_s, text_p, text_s)
    expected = ["tests/test_d.py", "tests/test_d.py::test_new_red"]  # 文件 + 其新增失败节点
    assert runall_discovery.failure_set(text_p, rc_p, RUNALL) == runall_discovery.failure_set(text_s, rc_s, RUNALL) == expected
    for text in (text_p, text_s):
        assert _verdict(text, "tests/test_a.py") == "PASS"
        assert _verdict(text, "tests/test_b.py") == "PASS"  # known-failure 整文件被容忍
        assert "已知存量失败(整文件, 声明 known-failure tests/test_b.py): 退出码 1 被容忍" in text, text
        assert _verdict(text, "tests/test_d.py") == "FAIL" and re.search(r"^\[runall_discovery\] 退出码 1$", text, re.M), text
        assert _verdict(text, "tests/test_e.py") == "PASS" and "已知存量失败 1 条被容忍(声明 known-failure)" in text, text
        assert "⊘ 未执行(声明 exclude): tests/test_c.py —— " in text, text
        assert "tests/test_c.py" not in _section_order(text), text
        assert "孤儿进程守卫汇总: 泄漏进程 0 个" in text, text
    # 残留夹具报告是输出最后两行(f265 口径), 其前是用时行
    for text in (text_p, text_s):
        lines = text.rstrip("\n").splitlines()
        assert lines[-2].startswith("[runall_discovery] 残留夹具进程报告") or lines[-1].startswith("[runall_discovery] 残留夹具进程"), lines[-2:]
        assert any(ln.startswith("[runall_discovery] 用时 ") for ln in lines[-4:]), lines[-4:]


# ===========================================================================
# (c) 多行输出整段原子
# ===========================================================================
_ECHO_NAMES = ["test_a.sh", "test_b.sh", "test_c.sh", "test_d.sh"]


def test_c_multiline_output_sections_are_atomic_and_identical_to_serial(tmp_path):
    home, _root = _fake_real_home(tmp_path)
    files = {n: _echo_test(n[:-3], 40) for n in _ECHO_NAMES}
    repo_p = _product_repo(tmp_path / "par", files)
    repo_s = _product_repo(tmp_path / "ser", files)
    rc_p, text_p = _run(repo_p, home, jobs=4)
    rc_s, text_s = _run(repo_s, home, jobs=1)
    assert rc_p == rc_s == 0, (text_p, text_s)
    sections_p, sections_s = _sections(text_p), _sections(text_s)
    assert list(sections_p) == list(sections_s) == [f"tests/{n}" for n in _ECHO_NAMES], (text_p, text_s)
    for n in _ECHO_NAMES:
        expected = [f"{n[:-3]} line {i}" for i in range(1, 41)]
        assert sections_s[f"tests/{n}"] == expected, sections_s[f"tests/{n}"][:6]
        assert sections_p[f"tests/{n}"] == expected, sections_p[f"tests/{n}"][:6]  # 并发轮逐段与串行相同 = 无交错
    for lines in sections_p.values():
        assert not any(ln.startswith(("[runall_discovery] ▶", "[runall_discovery] ✔")) for ln in lines)  # 进度行永不夹在段内
    assert len(re.findall(r"^\[runall_discovery\] ▶ 开始 tests/", text_p, re.M)) == 4, text_p
    assert len(re.findall(r"^\[runall_discovery\] ▶ 开始 tests/", text_s, re.M)) == 0, text_s


# ===========================================================================
# (e) 每文件 HOME / 标记互异; 文件级泄漏归因收尸, 旁观进程不误杀; 并发治理根守卫两种模式
# ===========================================================================
_MARK_NAMES = ["test_a.py", "test_b.py", "test_c.py"]


@pytest.mark.parametrize("jobs", [1, 3])
def test_e_each_file_gets_its_own_home_and_marks_while_run_mark_is_shared(tmp_path, jobs):
    home, _root = _fake_real_home(tmp_path)
    tl = tmp_path / "tl"
    repo = _product_repo(tmp_path, {n: _timeline_test(n, tl, 0.01) for n in _MARK_NAMES})
    rc, text = _run(repo, home, jobs=jobs)
    assert rc == 0, text
    homes, file_marks, run_marks, fixture_runs = [], [], [], []
    for n in _MARK_NAMES:
        isolated_home, isolated_marker = (tl / f"{n}.home").read_text().split("|")
        assert isolated_home == isolated_marker and f"/{RUNALL_HOME_PREFIX}" in isolated_home, (n, isolated_home)
        homes.append(isolated_home)
        marks = (tl / f"{n}.marks").read_text().split("\n")
        mine = [m for m in marks if m.startswith(runall_discovery.FILE_LEAK_MARK_PREFIX)]
        assert len(mine) == 1 and re.fullmatch(rf"{re.escape(runall_discovery.FILE_LEAK_MARK_PREFIX)}[0-9a-f]{{16}}_\d{{4}}", mine[0]), marks
        file_marks += mine
        run_marks.append([m for m in marks if m.startswith(runall_discovery.LEAK_MARK_PREFIX)])
        fixture_runs.append(marks.count("RUNALL_FIXTURE_RUN"))
    assert len(set(homes)) == 3 and all(Path(h).parent == Path(homes[0]).parent for h in homes), homes  # 同一轮 home 根下各自子目录
    assert not any(Path(h).exists() for h in homes), "轮结束后每文件 HOME 目录应已清理"
    assert len(set(file_marks)) == 3 and len({m.rsplit("_", 1)[0] for m in file_marks}) == 1, file_marks  # 同一 run_id, 序号互异
    assert len(run_marks[0]) == 1 and run_marks[0] == run_marks[1] == run_marks[2], run_marks  # run 级标记全轮共享
    assert run_marks[0][0] not in file_marks and file_marks[0].startswith(runall_discovery.FILE_LEAK_MARK_PREFIX), (run_marks, file_marks)
    assert fixture_runs == [1, 1, 1]
    assert "孤儿进程守卫汇总: 泄漏进程 0 个" in text, text


def test_e_file_level_leak_is_reaped_and_attributed_while_bystander_survives(tmp_path):
    home, _root = _fake_real_home(tmp_path)
    token = runall_discovery.secrets.token_hex(8)
    bystander_env = {"PATH": os.environ["PATH"], f"{runall_discovery.LEAK_MARK_PREFIX}f315bystander{token}": "1",
                     f"{runall_discovery.FILE_LEAK_MARK_PREFIX}f315bystander{token}_0001": "1"}
    bystander = subprocess.Popen(["sleep", "300"], env=bystander_env, start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        tl = tmp_path / "tl"
        leak_code = "import time; s=__import__('socket').socket(); s.bind(('127.0.0.1', 0)); s.listen(8); time.sleep(600)"
        tests = {
            "test_a.py": _timeline_test("test_a.py", tl, 0.05),
            "test_b.py": _timeline_test("test_b.py", tl, 0.05, extra=(
                "    import subprocess, sys\n"
                f"    subprocess.Popen([sys.executable, '-c', {leak_code!r}], start_new_session=True,"
                " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n")),
            "test_c.py": _timeline_test("test_c.py", tl, 0.05),
        }
        repo = _product_repo(tmp_path, tests)
        rc, text = _run(repo, home, jobs=2, mode="none")  # 无沙箱: 泄漏进程能逃到宿主, 守卫才有东西可收
        assert rc == 1, text
        assert _verdict(text, "tests/test_a.py") == "PASS" and _verdict(text, "tests/test_c.py") == "PASS", text
        assert _verdict(text, "tests/test_b.py") == "FAIL", text
        killed = [ln for ln in text.splitlines() if "已 SIGKILL" in ln]
        assert len(killed) == 1 and "孤儿进程守卫: 测试结束后仍存活" in killed[0], killed
        assert "[runall_discovery] 孤儿进程守卫汇总: 泄漏进程 1 个" in text, text
        marks_b = (tl / "test_b.py.marks").read_text().split("\n")
        file_mark_b = next(m for m in marks_b if m.startswith(runall_discovery.FILE_LEAK_MARK_PREFIX))
        run_mark = next(m for m in marks_b if m.startswith(runall_discovery.LEAK_MARK_PREFIX))
        for _ in range(50):  # SIGKILL 后内核收尾有宽限
            if not runall_discovery.processes_with_env(f"{file_mark_b}=1"):
                break
            time.sleep(0.1)
        assert runall_discovery.processes_with_env(f"{file_mark_b}=1") == []  # 泄漏进程带的是本文件标记, 已随本文件收尸
        assert runall_discovery.processes_with_env(f"{run_mark}=1") == []
        assert bystander.poll() is None, "旁观进程(带别轮标记)被误杀"
        assert runall_discovery.processes_with_env(f"{runall_discovery.LEAK_MARK_PREFIX}f315bystander{token}=1") != []
    finally:
        bystander.kill()
        bystander.wait()


def _spawn_external_writer(ledger: Path, start_events: list[Path], *, poll_s: float = 0.05, max_polls: int = 600) -> subprocess.Popen:
    """他方在整轮执行期间写「真实」治理根(AIPOS-F329 事件驱动)。

    先等任一测试文件已开始执行(时间线 `*.start` 落盘 = 执行器「整轮前」快照已拍完、文件已派发)再落笔: 固定延时的旧写法在执行器起步慢时
    会写到「整轮前」快照里, 变动被统计成 0 处。有界等待(≤ poll_s × max_polls); 超时 = 非零退出且零写入, 由用例判红, 不退回盲写。
    落笔时刻另记到 ledger 同目录的 writer.at(用例据此断言写入落在「整轮前」之后、各文件 end 之前)。"""
    import shlex

    cond = "[ " + " -o ".join(f"-e {shlex.quote(str(p))}" for p in start_events) + " ]"
    at = ledger.with_name("writer.at")
    script = (
        f"hit=1\n"
        f"for _ in $(seq 1 {int(max_polls)}); do\n"
        f"  if {cond}; then hit=0; break; fi\n"
        f"  sleep {poll_s!r}\n"
        f"done\n"
        f"if [ $hit -ne 0 ]; then echo 'WRITER_EVENT_TIMEOUT: no test file started within the bounded wait' >&2; exit 3; fi\n"
        f"date +%s.%N > {shlex.quote(str(at))}\n"
        f"printf '%s\\n' '- 2026-01-01T00:00:00Z  create  instance=test.f315.concurrent' >> {shlex.quote(str(ledger))}\n"
    )
    return subprocess.Popen(["bash", "-c", script], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def _wait_writer(writer: subprocess.Popen, ledger: Path) -> float:
    """等他方落笔: 事件已到且已写入(退出码 0)才放行, 返回落笔时刻(ledger 同目录 writer.at)。"""
    _, err = writer.communicate(timeout=30)
    assert writer.returncode == 0, f"外部写入者未在界内等到测试开始事件: rc={writer.returncode} {err.strip()}"
    return float(ledger.with_name("writer.at").read_text(encoding="utf-8").strip())


def _assert_write_inside_round(tl: Path, wrote_at: float) -> None:
    """落笔时刻须晚于「整轮前」快照(执行器在任何文件派发前拍: ≥ 最早的 start)且早于「整轮后」快照(全部文件结束后拍: < 最晚的 end)。"""
    starts = [float(p.read_text(encoding="utf-8")) for p in sorted(tl.glob("*.start"))]
    ends = [float(p.read_text(encoding="utf-8")) for p in sorted(tl.glob("*.end"))]
    assert len(starts) == len(ends) >= 1, (starts, ends)
    assert min(starts) <= wrote_at < max(ends), {"wrote_at": wrote_at, "starts": starts, "ends": ends}


def _assert_sandbox_guard_is_informational(tmp_path, *, runner_start_delay: float) -> None:
    """沙箱生效 + 并发: 整轮期间他方写「真实」治理根 = 只列不判红。runner_start_delay > 0 = 人为延后运行器启动(验证不靠固定延时)。"""
    home, root = _fake_real_home(tmp_path)
    tl = tmp_path / "tl"
    repo = _product_repo(tmp_path, {n: _timeline_test(n, tl, 1.2) for n in ("test_a.py", "test_b.py")})
    ledger = root / "alpha" / "governance" / "enrollment_log.md"
    writer = _spawn_external_writer(ledger, [tl / f"{n}.start" for n in ("test_a.py", "test_b.py")])  # 他方: 等测试开跑后再写
    try:
        if runner_start_delay:
            time.sleep(runner_start_delay)
        rc, text = _run(repo, home, jobs=2)
    finally:
        wrote_at = _wait_writer(writer, ledger)
    _assert_write_inside_round(tl, wrote_at)
    backend = _sandbox_or_skip(text)
    assert rc == 0, text
    assert ledger.read_text(encoding="utf-8").count("test.f315.concurrent") == 1
    assert re.search(f"^\\[runall_discovery\\] 真实治理根守卫汇总\\(沙箱 {backend} 生效, 仅信息; 并发 jobs=2, 整轮前后各一次快照\\): "
                     r"同时段他方写入 [1-9]\d* 处\(不判红\); 测试直接写只读路径已在沙箱内当场失败并归各文件$", text, re.M), text
    assert "✗" not in text and "ALL TEST FILES PASS" not in text, text
    assert runall_discovery.failure_set(text, rc, RUNALL) == []


def test_e_parallel_guard_with_sandbox_is_informational_even_when_real_root_changes(tmp_path):
    _assert_sandbox_guard_is_informational(tmp_path, runner_start_delay=0.0)


def test_e_parallel_guard_with_sandbox_survives_delayed_runner_start(tmp_path):
    """反证(AIPOS-F329): 运行器晚 2s 才启动(> 旧的 0.6s 固定延时), 他方写入仍落在整轮内 → 仍为「[1-9] 处(不判红)」。"""
    _assert_sandbox_guard_is_informational(tmp_path, runner_start_delay=2.0)


def test_e_parallel_guard_without_sandbox_goes_red_and_points_to_jobs1(tmp_path):
    home, root = _fake_real_home(tmp_path)
    tl = tmp_path / "tl"
    files = {n: _timeline_test(n, tl, 1.2) for n in ("test_a.py", "test_b.py")}
    ledger = root / "alpha" / "governance" / "enrollment_log.md"
    repo = _product_repo(tmp_path / "dirty", files)
    writer = _spawn_external_writer(ledger, [tl / f"{n}.start" for n in ("test_a.py", "test_b.py")])
    try:
        rc, text = _run(repo, home, jobs=2, mode="none")
    finally:
        wrote_at = _wait_writer(writer, ledger)
    _assert_write_inside_round(tl, wrote_at)
    assert rc == 1, text
    assert re.search(r"^\[runall_discovery\] 真实治理根守卫汇总\(无沙箱, 并发 jobs=2, 整轮前后各一次快照\): 整轮前后变动 [1-9]\d* 处 → 红: "
                     r"并发下无法归因到单文件\(--jobs 1 串行 = 每文件快照 \+ 单独重跑归因\)$", text, re.M), text
    assert re.search(r"^✗ 真实治理根守卫: 并发轮前后真实治理根变动 [1-9]\d* 处\(无沙箱, 并发下无法归因到单文件; 定位请用 --jobs 1\) FAIL$", text, re.M), text
    assert runall_discovery.failure_set(text, rc, RUNALL) and _verdict(text, "tests/test_a.py") == "PASS", text  # 红来自守卫而非文件
    # 对照: 同样并发、同样无沙箱, 但真实治理根整轮无变动 → 绿(变动计数 0)
    repo2 = _product_repo(tmp_path / "clean", files)
    rc2, text2 = _run(repo2, home, jobs=2, mode="none")
    assert rc2 == 0 and "整轮前后变动 0 处(无变动)" in text2 and "✗ 真实治理根守卫" not in text2, text2


# ===========================================================================
# 停机路径: SIGTERM → 取消未开始文件 + 清掉全部在跑 worker 的测试进程, 不留孤儿
# ===========================================================================
def test_f_sigterm_stops_pool_and_reaps_every_marked_child(tmp_path):
    home, _root = _fake_real_home(tmp_path)
    tl = tmp_path / "tl"
    names = ["test_a.py", "test_b.py", "test_c.py"]
    repo = _product_repo(tmp_path, {n: _timeline_test(n, tl, 60) for n in names})  # 每个文件睡 60s, 等停机
    code = (
        "import sys\n"
        f"sys.path.insert(0, {_REPO_ROOT!r})\n"
        "from pathlib import Path\n"
        "from tools.aipos_cli import runall_discovery\n"
        "from tools.aipos_cli.workspace_config import default_test_contract\n"
        "repo, home = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "contract = {**default_test_contract(), 'runall_path': 'tests/run-all.sh'}\n"
        "contract['isolation'] = {**contract['isolation'], 'mode': 'none', 'source': 'sigterm fixture'}\n"
        "rc = runall_discovery.run(repo, 'tests/run-all.sh', contract, guard_env={'HOME': str(home)}, jobs=2)\n"
        "print('EXECUTOR_RC', rc, flush=True)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != JOBS_ENV}
    proc = subprocess.Popen([sys.executable, "-c", code, str(repo), str(home)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all((tl / f"{n}.marks").exists() for n in names[:2]):
            time.sleep(0.05)
        assert (tl / "test_a.py.marks").exists() and (tl / "test_b.py.marks").exists(), "两个 worker 没按时起跑(未见标记文件)"
        assert not (tl / "test_c.py.marks").exists()  # 第 3 个文件在排队(池只有 2 个 worker)
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)  # 只发执行器本体: 验证 handler 路径
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, out)
    marks_a = (tl / "test_a.py.marks").read_text().split("\n")
    run_mark = next(m for m in marks_a if m.startswith(runall_discovery.LEAK_MARK_PREFIX))
    file_marks = [m for n in names[:2] for m in (tl / f"{n}.marks").read_text().split("\n") if m.startswith(runall_discovery.FILE_LEAK_MARK_PREFIX)]
    assert len(file_marks) == 2 and len(set(file_marks)) == 2, file_marks
    for _ in range(50):  # SIGKILL 后内核收尾有宽限
        if not runall_discovery.processes_with_env(f"{run_mark}=1"):
            break
        time.sleep(0.1)
    assert runall_discovery.processes_with_env(f"{run_mark}=1") == [], "停机后在跑 worker 的测试进程仍在(轮级标记未清)"
    for mark in file_marks:
        assert runall_discovery.processes_with_env(f"{mark}=1") == [], mark
    assert "▶ 开始 tests/test_a.py" in out and "▶ 开始 tests/test_b.py" in out and "EXECUTOR_RC" not in out, out
    assert "── " not in out and "✔ 完成" not in out, out  # 停机路径不写段, 不报完成
