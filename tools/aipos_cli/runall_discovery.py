"""AIPOS-F109 件④(gap #40): run-all 自动发现执行器——测试清单不再逐卡登记。

原状: 每张卡往 tests/run-all.sh 末尾追加登记块, 并行卡合并必冲突(F95–F99 每次合并都撞; F111 以 git union 合并驱动止血)。
现: 测试清单文件(项目声明 test_contract.runall_path)写一行 `# lybra-runall: discover`, 本执行器按项目 test_file_globs
(与门「本卡测试文件」判据同一判定 workspace_config.is_test_file)发现产品仓内全部测试文件并逐个执行; 新测试文件零登记。
清单内声明行(唯一解析 workspace_config.runall_directives, 门交回检查共用):
  exclude <目标> <理由>   不执行, 逐条打印(不静默); 文件级排除 = 门视为未登记(TEST_NOT_IN_RUNALL)
  known-failure <目标>     执行, 已知存量失败被容忍; 目标转绿 / 节点已不存在 = 报红, 须删该行(只减不增)
输出格式与原清单一致: 每文件「── <文件> ──」段 + 子进程输出 + `✓ <文件> PASS` / `✗ <文件> FAIL` 行(各卡基线 grep 不失效)。

夹具隔离: 子进程 HOME = 每次执行新建的临时目录, TMPDIR / TMP / TEMP = 其下专用目录(AIPOS-F331 件①, 随本轮删; 生命周期唯一实现
runall_home)(PYTHONUSERBASE 钉回原用户 site, 已装工具照用), 清掉 LYBRA_*/AIPOS_* 环境变量——
自动发现会纳入未经逐个审看的存量测试, 不得借真实 ~/.lybra 解析到真实治理根/工位/门凭据(执行体禁写真实治理根)。
环境构造唯一实现 isolated_test_env; 各测试目录 conftest.py 经 isolate_test_session 复用(直接跑 pytest 同样隔离, AIPOS-F116 件②)。

AIPOS-F116 防护夹具(执行器内建, 每个测试文件前后各取一次, 变则该文件判红并出声):
  真实治理根守卫(件①, gap #34/#70): 监视「执行器自身环境」(测试子进程隔离之前的真实 HOME / LYBRA_HOME_ROOT)按
    workspace_config.resolve_home_root_with_source 同一梯解析出的 home 根下各项目 governance/ 与 5_tasks/——git status 脏项
    (状态码 + 文件 size/mtime)与关键日志(governance/*_log.md)md5。只读: git 一律 --no-optional-locks(不刷新/不写 index)。
    时间窗归因复核: 某文件期间出现变动 → 单独重跑该文件一次(结果不计)再快照; 复现 = 该文件所致 → 判红; 不复现 = 同时段
    门/顾问的正常写入(他卡认领/交回、治理文档提交)→ 照列不判红。代价: 真污染的测试在复核时再写一次(已知污染源须 exclude)。
    AIPOS-F124 件④(F121/F122 合并后异步回归 f107 持续红的真因): 「复现」须落在首轮变动的同一落点(同一检查类 + 同一父目录,
    attribute_rerun)——测试的污染位置是确定的(同一文件, 或同一目录下新时间戳文件); 复核窗口里落在别处的变动(F122 实例: 首轮
    governance/FOUNDATION-BACKLOG.md, 重跑窗口 queue/claimed→completed 移卡 + closures/ 结案记录 = loop 在合并后异步回归运行期间
    继续推进的结案写入)= 同时段他方写入, 照列不判红。已知局限: 他方恰在重跑窗口写入首轮同一目录 → 仍判红(偏保守, 不放过污染)。
  AIPOS-F126(gap #90/#102: 快照只看得到「变了」看不到「谁写的」, 他方持续写入时重跑归因仍误判): 事前隔离为主机制——每个测试文件在
    操作系统级沙箱里启动(tools/aipos_cli/runall_isolation: bwrap 只读绑定 + 独立网络命名空间 / Landlock), 守卫解析出的 home 根与被守卫
    git 仓根只读, 测试直接写入当场失败、归本文件。沙箱生效时上面的快照只作信息输出(列同时段他方写入, 永不判红, 不重跑); 沙箱未生效
    (声明 none / 无可用后端)时保持上述判定, 输出头部明示「隔离:无, 降级为快照守卫」。隔离声明 config.schema test_contract.isolation。
  孤儿进程守卫(件③, gap #12/#25/#55): 测试子进程环境带本轮唯一标记变量(不带 LYBRA_/AIPOS_ 前缀, 嵌套执行器不剥);
    文件结束后仍带标记的存活进程(含另起会话逃出进程组收尸的 web.board.app / serve 子进程)= 泄漏 → SIGKILL 并判红。
  AIPOS-F265 夹具回收 + 残留报告: 测试起看板 / 门 / serve 子进程一律经共享夹具助手 tools/aipos_cli/tests/fixture_procs
    (新建进程组; teardown / 超时 / 异常路径对整组 SIGTERM → 限时等待 → SIGKILL, 同一实现 terminate_group); 助手给每个夹具进程环境
    打登记标签 RUNALL_FIXTURE_TAG=<本轮运行号>:<随机串>(本轮运行号 = 执行器下传的 RUNALL_FIXTURE_RUN; 子孙进程继承)。
    run-all 结束时按本轮运行号查仍存活的登记夹具进程(fixture_residuals), 有 = 总结末尾逐个列 pid / 命令 / cwd 并标 ⚠,
    本轮登记的回收(terminate_pids); 无 = 明示「无」。不带本轮登记标签的进程一概不碰(他方 / 生产门 / 别的 run-all)。

  AIPOS-F315 受控并发: 文件级并发度 --jobs N > 环境变量 LYBRA_RUNALL_JOBS > 缺省 min(6, max(1, cpu_count // 2))(parse_jobs /
    resolve_jobs 唯一实现; 非法值 = 不跑测试, 退出码 1)。jobs=1 = 精确串行回退路径; jobs>1 = 线程池, 每个测试文件独立 HOME(临时根下
    <序号>)与文件级孤儿进程守卫标记(前缀 RUNALL_FILE_MARK_, 值 "1"; 轮级标记 LEAK_MARK_PREFIX 仍打在每个子进程上), 文件结束只回收带
    本文件标记的存活进程(别的 worker / 别的全量一概不碰); 文件输出段整段缓冲、主线程按计划顺序写出(段内永不交错, 段间顺序 = 串行),
    进度行(▶ 开始 / ✔ 完成)只在并发模式出现。真实治理根快照: 串行 = 每文件前后各一次 + 归因复核(原判定不变); 并发 = 整轮前后各一次
    全局快照——沙箱生效 = 仅信息; 无沙箱 = 变动即红并提示 --jobs 1 定位单文件(并发下无法归因)。程序化 / 嵌套调用 run(jobs=None)
    一律串行(测试子进程环境本就剥掉 LYBRA_*, 外层并发度不漏进嵌套执行)。

用法(由 tests/run-all.sh 调用, cwd = 产品仓根):
  python3 -m tools.aipos_cli.runall_discovery --runall tests/run-all.sh [--governance-root <治理根>] [--list] [--isolation <mode>] [--jobs N]
"""
from __future__ import annotations

import argparse
import atexit
import fnmatch
import hashlib
import os
import re
import secrets
import signal
import site
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Mapping

#: 执行器表(文件名式样 → 执行方式)。命中 test_file_globs 却无执行器的文件 = 红(须补执行器或 exclude 并写理由), 不静默跳过。
RUNNERS: tuple[tuple[str, str], ...] = (
    ("*.py", "pytest"),
    ("*.sh", "bash"),
    ("*.test.ts", "node"),
    ("*.test.js", "node"),
)
#: 单文件超时(秒); 超时 = 红。
FILE_TIMEOUT_SECONDS = 900
#: pytest 退出码 5 = 未收集到用例 → 脚本式夹具, 以 python3 直跑。
PYTEST_NO_TESTS_COLLECTED = 5
_SUMMARY_RE = re.compile(r"^(FAILED|ERROR) (.+?)(?: - .*)?$")
_RULE = "─" * 42
#: 测试进程「已隔离」标记(值 = 隔离 HOME): conftest 会话层见标记 == HOME 即不再二次隔离(不用 LYBRA_ 前缀: 非产品环境变量, 不入 F106 声明集)。
ISOLATED_HOME_ENV = "RUNALL_ISOLATED_HOME"
#: 孤儿进程守卫标记变量名前缀(后接本轮随机串, 值 "1"); 故意不用 LYBRA_/AIPOS_ 前缀——嵌套执行器只剥这两类, 外层标记一路下传。
LEAK_MARK_PREFIX = "RUNALL_LEAK_MARK_"
#: AIPOS-F265: 本轮运行号环境变量(执行器下传给测试子进程; 共享夹具助手据此给夹具进程打登记标签)。同样不用 LYBRA_/AIPOS_ 前缀。
FIXTURE_RUN_ENV = "RUNALL_FIXTURE_RUN"
#: AIPOS-F265: 夹具进程登记标签环境变量(值 = <本轮运行号>:<随机串>; 由 tools/aipos_cli/tests/fixture_procs 写入夹具进程环境)。
FIXTURE_TAG_ENV = "RUNALL_FIXTURE_TAG"
#: AIPOS-F265: 夹具进程组收尾宽限(秒): SIGTERM 后等这么久仍有存活成员 = SIGKILL。
FIXTURE_GRACE_SECONDS = 5.0
#: 真实治理根守卫监视的项目子目录与关键日志式样(卡面: home 根下各项目 governance/ 与 5_tasks/; 关键日志 = 只追加的治理日志)。
GUARD_SUBDIRS = ("governance", "5_tasks")
GUARD_KEY_LOG_GLOB = "*_log.md"
#: AIPOS-F126: 沙箱拒写的错误文本(bwrap 只读绑定 = EROFS; Landlock = EACCES); 失败输出同时含只读路径与其一 → 出声提示写真实根被拦。
WRITE_DENIED_ERRORS = ("Read-only file system", "Permission denied")


def runner_for(path: str) -> str | None:
    name = path.rsplit("/", 1)[-1]
    for pattern, runner in RUNNERS:
        if fnmatch.fnmatchcase(name, pattern):
            return runner
    return None


def repo_files(repo_root: Path) -> list[str]:
    """产品仓文件清单: git 跟踪 + 未跟踪但未被忽略(本地新写未提交的测试也执行)。git 失败 = 抛(fail-closed)。"""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=repo_root, capture_output=True, text=True, check=True,
    ).stdout
    return sorted({p for p in out.split("\0") if p and (repo_root / p).is_file()})


def build_plan(repo_root: Path, runall_rel: str, contract: dict[str, Any]) -> dict[str, Any]:
    """发现 + 声明行 → 执行计划。声明目标不存在 / 不是发现集里的测试文件 = problems(执行器报红)。"""
    from tools.aipos_cli.workspace_config import discover_test_files, runall_directives

    runall_path = repo_root / runall_rel
    directives = runall_directives(runall_path.read_text(encoding="utf-8"))
    contract = {**contract, "runall_path": runall_rel}
    discovered = discover_test_files(repo_files(repo_root), contract)
    discovered_set = set(discovered)
    problems: list[str] = []
    for bucket, word in (("exclude", "exclude"), ("known_failures", "known-failure")):
        for target in directives[bucket]:
            file_part = target.split("::", 1)[0]
            if file_part not in discovered_set:
                problems.append(
                    f"{runall_rel} 声明 `{word} {target}`: 文件 {file_part} 不在自动发现集(不存在或不命中 test_file_globs)——已删/改名的测试须同步删此行"
                )
    file_excluded = {t: r for t, r in directives["exclude"].items() if "::" not in t}
    to_run = [p for p in discovered if p not in file_excluded]
    return {
        "discover": directives["discover"],
        "discovered": discovered,
        "to_run": to_run,
        "file_excluded": file_excluded,
        "node_excluded": {t: r for t, r in directives["exclude"].items() if "::" in t},
        "known_failures": directives["known_failures"],
        "problems": problems,
        "globs": list(contract["test_file_globs"]),
        "globs_source": contract.get("test_file_globs_source"),
    }


def isolated_test_env(home: str, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """测试进程环境的唯一构造(run-all 子进程与 conftest 会话层共用): 清 LYBRA_*/AIPOS_*(含 LYBRA_HOME_ROOT), HOME = 给定临时目录,
    PYTHONUSERBASE 钉回原用户 site(已装工具照用), 打已隔离标记。AIPOS-F331 件①: TMPDIR / TMP / TEMP 同指该临时 HOME 下的专用目录
    (runall_home.home_vars; 目录由 runall_home.prepare_home 建), 随 HOME 一起删。"""
    from tools.aipos_cli.runall_home import home_vars

    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if not (k.startswith("LYBRA_") or k.startswith("AIPOS_"))}
    env["PYTHONUSERBASE"] = source.get("PYTHONUSERBASE") or site.getuserbase()
    env.update(home_vars(home))
    env[ISOLATED_HOME_ENV] = home
    return env


#: 本进程会话层隔离新建的临时 HOME(isolate_test_session 写); None = 未隔离或已由外层隔离。
_SESSION_HOME: str | None = None


def pytest_configure(config: Any) -> None:
    """AIPOS-F331 件①: 各测试目录 conftest.py 引入的 pytest 钩子——会话层自己建了临时 HOME 时 tmp_path 直接落其专用临时目录
    (路径不长于 pytest 缺省落点); 命令行已给 --basetemp / 外层已隔离(目录归外层, 清空会伤及外层)= 不动。"""
    from tools.aipos_cli.runall_home import pytest_basetemp

    if _SESSION_HOME is not None and not config.option.basetemp:
        config.option.basetemp = pytest_basetemp(_SESSION_HOME)


def isolate_test_session() -> str | None:
    """AIPOS-F116 件②(gap #56): pytest 会话层 HOME 隔离, 由各测试目录 conftest.py 在导入时调用(早于测试模块导入——
    模块级 Path.home() 也拿到临时 HOME)。已由 run-all 执行器隔离(标记 == HOME)→ 不动, 返回 None; 否则新建临时 HOME 原地改写
    os.environ(isolated_test_env 同一构造), 进程退出时删除, 返回该目录。直接跑 pytest 也不借真实 ~/.lybra 解析到真实治理根。
    AIPOS-F257 件④: 先钉宿主运行身份(deploy_runtime.hermetic_host_identity, 无论 HOME 是否已隔离)。
    AIPOS-F331 件①: 临时 HOME 含专用 TMPDIR(已缓存的 tempfile.tempdir 复位); 正常退出与 SIGTERM 都回收, 被 SIGKILL 的由下一次会话 /
    下一轮执行器开跑时回收(runall_home.reclaim_dead_homes)。"""
    from tools.aipos_cli import runall_home
    from tools.aipos_cli.deploy_runtime import hermetic_host_identity

    hermetic_host_identity()  # AIPOS-F257 件④: 从部署快照目录跑测试时宿主部署状态不泄漏进用例(run-all 已隔离 HOME 时也要钉)
    marked = os.environ.get(ISOLATED_HOME_ENV)
    if marked and marked == os.environ.get("HOME"):
        return None
    runall_home.reclaim_dead_homes()
    home = runall_home.create_home(runall_home.SESSION_HOME_PREFIX)
    env = isolated_test_env(home)
    os.environ.clear()
    os.environ.update(env)
    tempfile.tempdir = None  # 导入前可能已有人调过 gettempdir(): 缓存值仍指系统临时目录, 复位后按新 TMPDIR 重算
    owner = os.getpid()

    def _remove() -> None:
        if os.getpid() != owner:  # fork 出的子进程继承了本回调: 目录归会话进程, 子进程不删
            return
        error = runall_home.remove_home(home)
        if error:
            print(f"[runall_discovery] 警告: 临时 HOME 未能清理: {error}", file=sys.stderr)

    def _on_sigterm(signum: int, _frame: Any) -> None:  # atexit 在 SIGTERM 缺省处置下不跑: 先回收, 再按缺省处置结束(退出状态不变)
        _remove()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    global _SESSION_HOME
    _SESSION_HOME = home
    atexit.register(_remove)
    if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
        signal.signal(signal.SIGTERM, _on_sigterm)
    return home


def _child_env(home: str, leak_mark: str) -> dict[str, str]:
    env = isolated_test_env(home)
    env[leak_mark] = "1"
    return env


# ---------------------------------------------------------------------------
# AIPOS-F116 件①: 真实治理根守卫(只读)
# ---------------------------------------------------------------------------
def _git_readonly(cwd: Path, *args: str) -> str:
    """只读 git: --no-optional-locks(status 不刷新/不写 index)。失败 = 抛(fail-closed)。"""
    return subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _git_common_dir(repo_root: Path) -> Path:
    """产品仓的 git 公共目录(工作树的 .git 可能是指向主仓 .git/worktrees/<名> 的文件); 隔离放行可写用。失败 = 抛(fail-closed)。"""
    return Path(_git_readonly(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())


def governance_guard_targets(env: Mapping[str, str]) -> dict[str, Any]:
    """监视对象: env(= 执行器自身环境, 测试子进程隔离之前)按 workspace_config.resolve_home_root_with_source 同一梯解析 home 根,
    其下各项目的 governance/ 与 5_tasks/; 按所在 git 仓分组(非 git 目录单列, 退回逐文件 size/mtime)。"""
    from tools.aipos_cli.workspace_config import resolve_home_root_with_source

    home_root, source = resolve_home_root_with_source(env=dict(env))
    dirs = []
    if home_root.is_dir():
        for child in sorted(home_root.iterdir()):
            if child.is_dir():
                dirs += [child / sub for sub in GUARD_SUBDIRS if (child / sub).is_dir()]
    repos: dict[Path, list[str]] = {}
    plain: list[Path] = []
    for d in dirs:
        inside = subprocess.run(["git", "--no-optional-locks", "rev-parse", "--is-inside-work-tree"], cwd=d,
                                capture_output=True, text=True)
        if inside.returncode == 0 and inside.stdout.strip() == "true":
            top = Path(_git_readonly(d, "rev-parse", "--show-toplevel").strip())
            repos.setdefault(top, []).append(d.relative_to(top).as_posix())
        else:
            plain.append(d)
    key_logs = sorted(p for d in dirs if d.name == "governance" for p in d.glob(GUARD_KEY_LOG_GLOB) if p.is_file())
    return {"home_root": home_root, "source": source, "dirs": dirs, "repos": repos, "plain": plain, "key_logs": key_logs}


def _stat_fp(path: Path) -> str:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return "<missing>"
    return f"{st.st_size}:{st.st_mtime_ns}"


def governance_snapshot(targets: dict[str, Any]) -> dict[str, str]:
    """只读快照 {键: 指纹}: git 仓内 status 脏项(状态码 + size/mtime); 非 git 目录逐文件 size/mtime; 关键日志 md5。"""
    snap: dict[str, str] = {}
    for top, rels in targets["repos"].items():
        raw = _git_readonly(top, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *rels)
        entries = raw.split("\0")
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if not entry:
                continue
            code, rel = entry[:2], entry[3:]
            if "R" in code or "C" in code:  # -z 格式: 重命名/复制后跟原路径一项
                i += 1
            path = top / rel
            snap[f"status {path}"] = f"{code} {_stat_fp(path)}"
    for d in targets["plain"]:
        for path in sorted(p for p in d.rglob("*") if p.is_file()):
            snap[f"file {path}"] = _stat_fp(path)
    for log in targets["key_logs"]:
        snap[f"md5 {log}"] = hashlib.md5(log.read_bytes()).hexdigest() if log.is_file() else "<missing>"
    return snap


def changed_keys(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """两次快照之差的键(任一键出现/消失/指纹变 = 一处变动), 按键排序。"""
    return [key for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]


def snapshot_changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """两次快照之差(任一键出现/消失/指纹变 = 一处变动), 按键排序。"""
    return [f"{key}: {before.get(key, '(无)')} → {after.get(key, '(无)')}" for key in changed_keys(before, after)]


def _change_site(key: str) -> tuple[str, str]:
    """快照键(`<检查类> <绝对路径>`)→ 落点 (检查类, 父目录)。"""
    kind, _sep, path = key.partition(" ")
    return kind, str(Path(path).parent)


def attribute_rerun(first_keys: list[str], rerun_keys: list[str]) -> tuple[list[str], list[str]]:
    """AIPOS-F124 件④: 时间窗归因复核的判定(唯一实现)。first_keys = 本文件首轮期间的变动键, rerun_keys = 单独重跑期间的变动键。
    重跑变动落在首轮任一变动的同一落点(同检查类 + 同父目录)= 复现 → 归本文件; 落在别处 = 同时段他方写入。返回 (归本文件, 他方)。"""
    sites = {_change_site(k) for k in first_keys}
    mine = [k for k in rerun_keys if _change_site(k) in sites]
    return mine, [k for k in rerun_keys if _change_site(k) not in sites]


# ---------------------------------------------------------------------------
# AIPOS-F116 件③: 孤儿进程守卫
# ---------------------------------------------------------------------------
def processes_with_env(entry: str, *, prefix: bool = False) -> list[tuple[int, str]]:
    """环境里带某一项的存活进程 [(pid, 命令行)]: prefix=False 整项相等(`名=值`), True 按项前缀匹配(AIPOS-F265 登记标签按本轮运行号认)。
    Linux 读 /proc/<pid>/environ; 无 /proc 退回 `ps eww`(BSD/macOS)。孤儿进程守卫与夹具残留报告同一实现。"""
    needle = entry.encode()
    found: list[tuple[int, str]] = []
    me = os.getpid()
    proc = Path("/proc")
    if proc.is_dir():
        for item in proc.iterdir():
            if not item.name.isdigit() or int(item.name) == me:
                continue
            try:
                environ = (item / "environ").read_bytes().split(b"\0")
                cmdline = (item / "cmdline").read_bytes()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue  # 已退出 / 他用户进程(不可能带本轮标记)
            if any(var.startswith(needle) for var in environ) if prefix else needle in environ:
                found.append((int(item.name), cmdline.replace(b"\0", b" ").decode("utf-8", "replace").strip()))
        return sorted(found)
    listing = subprocess.run(["ps", "-axeww", "-o", "pid=,command="], capture_output=True, text=True, check=True).stdout
    for line in listing.splitlines():
        pid_text, _sep, rest = line.strip().partition(" ")
        if not pid_text.isdigit() or int(pid_text) == me:
            continue
        hit = next((tok for tok in rest.split() if (tok.startswith(entry) if prefix else tok == entry)), None)
        if hit is not None:
            found.append((int(pid_text), rest.split(f" {hit}", 1)[0]))
    return sorted(found)


def marked_processes(leak_mark: str) -> list[tuple[int, str]]:
    """环境里带标记变量的存活进程 [(pid, 命令行)](processes_with_env 整项匹配 `<标记>=1`)。"""
    return processes_with_env(f"{leak_mark}=1")


def reap_marked(leak_mark: str) -> list[tuple[int, str]]:
    """SIGKILL 所有带标记的存活进程, 返回被清的 [(pid, 命令行)](调用方出声并判红)。"""
    leaked = marked_processes(leak_mark)
    for pid, _cmd in leaked:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue  # 取快照与清理之间自行退出
    return leaked


def process_cwd(pid: int) -> str:
    """进程当前目录(AIPOS-F265 残留报告用): Linux 读 /proc/<pid>/cwd; 无 /proc 或读不到 = 写明原因的占位串(只用于出声, 不作判据)。"""
    link = Path("/proc") / str(pid) / "cwd"
    if not Path("/proc").is_dir():
        return "(本平台无 /proc, cwd 未知)"
    try:
        return os.readlink(link)
    except FileNotFoundError:
        return "(进程已退出)"
    except PermissionError:
        return "(无权读取)"


def _group_alive(pgid: int, leader: subprocess.Popen | None) -> bool:
    if leader is not None:
        leader.poll()  # 收掉已退出的组长(僵尸仍算组成员, 不收会把整段宽限白等完)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def terminate_group(pgid: int, *, grace: float = FIXTURE_GRACE_SECONDS, leader: subprocess.Popen | None = None) -> str:
    """AIPOS-F265: 夹具进程组收尾唯一实现——整组 SIGTERM → 限时等待(grace 秒)→ 仍有存活成员 = 整组 SIGKILL。
    leader = 本进程拉起的组长 Popen(给了就顺手收尸)。返回 "gone"(本来就没有存活成员) / "terminated"(SIGTERM 内退净) / "killed"。"""
    if not _group_alive(pgid, leader):
        return "gone"
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return "gone"
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not _group_alive(pgid, leader):
            return "terminated"
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return "terminated"
    if leader is not None:
        leader.wait()
    return "killed"


def terminate_pids(pids: list[int], *, grace: float = FIXTURE_GRACE_SECONDS) -> list[int]:
    """逐个 SIGTERM → 限时等待 → 仍存活的 SIGKILL; 返回被 SIGKILL 的 pid。只给调用方按登记标签精确认出的进程用(不按命令行全机匹配)。"""
    alive = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            alive.append(pid)
        except ProcessLookupError:
            continue
    deadline = time.monotonic() + grace
    while alive and time.monotonic() < deadline:
        alive = [pid for pid in alive if _pid_alive(pid)]
        if alive:
            time.sleep(0.05)
    killed = []
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except ProcessLookupError:
            continue
    return killed


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path("/proc") / str(pid) / "stat"
    try:
        return stat.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()[0] != "Z"  # 僵尸 = 已退出待收尸
    except (FileNotFoundError, IndexError):
        return not Path("/proc").is_dir()


def fixture_residuals(run_id: str) -> list[dict[str, Any]]:
    """AIPOS-F265 件②: 本轮(run_id)登记的夹具进程里仍存活者 [{pid, cmd, cwd}](环境带 RUNALL_FIXTURE_TAG=<run_id>:…; 僵尸不算)。"""
    return [{"pid": pid, "cmd": cmd, "cwd": process_cwd(pid)}
            for pid, cmd in processes_with_env(f"{FIXTURE_TAG_ENV}={run_id}:", prefix=True) if _pid_alive(pid)]


def fixture_residual_report(run_id: str, *, reclaim: bool = True) -> list[str]:
    """run-all 结束时的残留夹具进程报告行(有 = 每个一行 ⚠ pid / 命令 / cwd, 本轮登记的回收; 无 = 明示一行)。"""
    residuals = fixture_residuals(run_id)
    if not residuals:
        return [f"[runall_discovery] 残留夹具进程: 无(本轮运行号 {run_id} 登记的夹具进程均已收尾)"]
    lines = [f"[runall_discovery] ⚠ 残留夹具进程 {len(residuals)} 个(本轮运行号 {run_id} 登记, 测试结束后仍存活)"
             + (", 已回收(SIGTERM → 限时 → SIGKILL)" if reclaim else "")]
    lines += [f"[runall_discovery] ⚠ 残留夹具进程: pid {r['pid']} 命令 {r['cmd']} cwd {r['cwd']}" for r in residuals]
    if reclaim:
        killed = terminate_pids([r["pid"] for r in residuals])
        if killed:
            lines.append(f"[runall_discovery] ⚠ 残留夹具进程: SIGTERM 宽限内未退出, 已 SIGKILL: {killed}")
    return lines


def _command(path: str, runner: str, node_excludes: list[str]) -> list[str]:
    if runner == "pytest":
        cmd = [sys.executable, "-m", "pytest", path, "-v", "--tb=short", "-rfE", "-p", "no:cacheprovider"]
        for node in node_excludes:
            cmd += ["--deselect", node]
        return cmd
    if runner == "bash":
        return ["bash", path]
    if runner == "node":
        return ["node", path]
    raise ValueError(f"未知执行器 {runner!r}")


def _reap_group(pgid: int) -> bool:
    """测试子进程组收尾: 组内仍有存活进程(测试拉起的后台服务未收尾)= 整组清掉并返回 True(调用方出声)。
    AIPOS-F265: 与夹具收尾同一实现 terminate_group(宽限 0 = SIGTERM 后立即 SIGKILL)。"""
    return terminate_group(pgid, grace=0) != "gone"


def _run(cmd: list[str], repo_root: Path, env: dict[str, str], isolation: Any = None) -> tuple[int | None, str]:
    """独立进程组执行一个测试文件; 结束(或超时)后清掉组内残留进程——夹具环境不留孤儿(测试泄漏的后台进程照实出声)。
    AIPOS-F126: isolation(runall_isolation.Isolation)生效时测试命令在沙箱里启动(真实 home 根只读); 沙箱进程与测试同在本进程组。"""
    extra: dict[str, Any] = {}
    if isolation is not None:
        cmd, env, extra = isolation.command(cmd), isolation.env(env), isolation.popen_kwargs()
    proc = subprocess.Popen(cmd, cwd=repo_root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True, **extra)
    try:
        stdout, stderr = proc.communicate(timeout=FILE_TIMEOUT_SECONDS)
        rc: int | None = proc.returncode
        tail = ""
    except subprocess.TimeoutExpired:
        _reap_group(proc.pid)
        stdout, stderr = proc.communicate()
        rc, tail = None, f"\n[runall_discovery] 超时 {FILE_TIMEOUT_SECONDS}s, 判红\n"
    if _reap_group(proc.pid):
        tail += "\n[runall_discovery] 测试结束后其进程组仍有存活进程(未收尾的后台服务), 已整组 SIGKILL 清理\n"
    return rc, (stdout or "") + (stderr or "") + tail


def judge(path: str, runner: str, rc: int | None, output: str, known: dict[str, str]) -> tuple[bool, list[str]]:
    """一个文件的执行结果 + 已知存量失败声明 → (通过?, 说明行)。known-failure 严格: 未声明的失败 = 红; 声明了却没失败 = 红(转绿须删条)。"""
    notes: list[str] = []
    if rc is None:
        return False, ["超时"]
    file_known = path in known
    node_known = {t for t in known if t.startswith(path + "::")}
    if file_known:
        if rc == 0:
            return False, [f"声明 `known-failure {path}`(整文件)但本次通过 → 已转绿, 须从清单删此行(只减不增)"]
        notes.append(f"已知存量失败(整文件, 声明 known-failure {path}): 退出码 {rc} 被容忍")
        return True, notes
    if runner != "pytest" or not node_known:
        if rc != 0:
            return False, [f"退出码 {rc}"]
        return True, notes
    failed = {m.group(2).strip() for line in output.splitlines() if (m := _SUMMARY_RE.match(line.strip()))}
    unexpected = sorted(failed - node_known)
    stale = sorted(node_known - failed)
    ok = True
    if unexpected:
        ok = False
        notes += [f"新增失败(不在 known-failure 声明): {node}" for node in unexpected]
    if stale:
        ok = False
        notes += [f"声明 `known-failure {node}` 本次未失败(已转绿或节点已不存在)→ 须从清单删此行(只减不增)" for node in stale]
    if rc != 0 and not failed:
        ok = False
        notes.append(f"退出码 {rc} 但未解析到失败节点(收集/内部错误)")
    if ok and node_known:
        notes.append(f"已知存量失败 {len(node_known)} 条被容忍(声明 known-failure)")
    return ok, notes


_SECTION_RE = re.compile(r"^── (\S+)")
_RESULT_RE = re.compile(r"^([✓✗]) (\S+) (PASS|FAIL)$")


def failure_set(output: str, exit_code: int | None, runall_rel: str) -> list[str]:
    """AIPOS-F118 件①: 测试清单一次运行的失败集合——唯一解析(finalize 合并后回归比对用; 口径与 run-all 基线 `grep "^✗"` 同一)。

    条目: 每条 `✗ <文件> FAIL` 行 → <文件>; 其余 `✗` 行(声明行失效等)→ 该行去 `✗ ` 的原文; 失败文件段(`── <文件>` 起至其 ✗ 行)内
    pytest 摘要 `FAILED|ERROR <节点>` → <节点>(同一文件已红时新增失败节点仍可见)。known-failure 被容忍的文件段以 ✓ 收尾, 其节点不计。
    退出码非 0 却无任何 `✗` 行(非本格式的项目清单 / 中途崩溃)→ 一条「<清单> 退出码 N(未解析到 ✗ 行)」, 不当作通过(fail-closed)。
    返回去重排序列表。"""
    failures: set[str] = set()
    section_nodes: list[str] = []
    saw_cross = False
    for raw in output.splitlines():
        line = raw.rstrip()
        if _SECTION_RE.match(line):
            section_nodes = []
            continue
        summary = _SUMMARY_RE.match(line.strip())
        if summary:
            section_nodes.append(summary.group(2).strip())
            continue
        result = _RESULT_RE.match(line)
        if result:
            if result.group(1) == "✗":
                saw_cross = True
                failures.add(result.group(2))
                failures.update(section_nodes)
            section_nodes = []
            continue
        if line.startswith("✗"):
            saw_cross = True
            failures.add(line[1:].strip())
    if exit_code != 0 and not saw_cross:
        failures.add(f"{runall_rel} 退出码 {exit_code}(未解析到 ✗ 行)")
    return sorted(failures)


# ---------------------------------------------------------------------------
# AIPOS-F315: 受控并发(并发度决议唯一实现; 执行轮 _Round)
# ---------------------------------------------------------------------------
#: 并发度环境变量名(--jobs 未给时读; config.schema environment_variables 声明同名, F106 件③)。
JOBS_ENV = "LYBRA_RUNALL_JOBS"
#: 并发度取值上限: 缺省 min(MAX_JOBS, max(1, cpu_count // 2)); 显式给的 --jobs / LYBRA_RUNALL_JOBS 超出 1..MAX_JOBS = 非法, fail-closed。
MAX_JOBS = 6
#: 文件级孤儿进程守卫标记前缀(后接 <本轮运行号>_<文件序号>, 值 "1"): 每个测试文件各自唯一, 文件结束只回收带本文件标记的存活进程,
#: 不碰其他并行 worker 的子进程。与轮级标记 LEAK_MARK_PREFIX 分属两个命名空间——post_merge_regression.concurrent_full_runs 按
#: 轮级标记计「本机在跑的全量数」, 文件级标记不得混入; 轮级标记仍打在每个测试子进程上(SIGTERM 整轮收尸 / 上游计数用)。
FILE_LEAK_MARK_PREFIX = "RUNALL_FILE_MARK_"
_JOBS_RE = re.compile(r"[1-9][0-9]*")


def parse_jobs(raw: str, *, source: str) -> int:
    """AIPOS-F315: 并发度取值解析(唯一实现): 正则 [1-9][0-9]* 且 ≤ MAX_JOBS; 空 / 带符号 / 小数 / 0 / 超界 = ValueError(调用方 fail-closed)。"""
    text = raw.strip()
    if not _JOBS_RE.fullmatch(text) or int(text) > MAX_JOBS:
        raise ValueError(f"并发度取值非法: {source}={raw!r}(须为 1..{MAX_JOBS} 的整数), 不跑测试")
    return int(text)


def default_jobs(cpu_count: int | None = None) -> int:
    """卡面缺省并发度: min(MAX_JOBS, max(1, cpu_count // 2))(cpu_count 缺 = os.cpu_count(); 低配 1–2 核机器自动落 1 = 串行)。"""
    cpus = (os.cpu_count() if cpu_count is None else cpu_count) or 1
    return min(MAX_JOBS, max(1, cpus // 2))


def resolve_jobs(cli_value: str | None = None, env: Mapping[str, str] | None = None,
                 cpu_count: int | None = None) -> tuple[int, str]:
    """AIPOS-F315: 并发度决议(唯一实现): --jobs N > LYBRA_RUNALL_JOBS > CPU 自适应缺省。返回 (jobs, 来源); 非法值 = ValueError。"""
    source_env = os.environ if env is None else env
    if cli_value is not None:
        return parse_jobs(cli_value, source="--jobs"), "--jobs"
    if JOBS_ENV in source_env:
        return parse_jobs(source_env[JOBS_ENV], source=JOBS_ENV), JOBS_ENV
    cpus = (os.cpu_count() if cpu_count is None else cpu_count) or 1
    return default_jobs(cpus), f"缺省 min({MAX_JOBS}, max(1, cpu_count {cpus} // 2))"


def _file_mark(run_id: str, seq: int) -> str:
    """第 seq 个测试文件的孤儿进程守卫标记(本轮运行号 + 文件序号; 一轮内唯一, 跨轮不撞)。"""
    return f"{FILE_LEAK_MARK_PREFIX}{run_id}_{seq:04d}"


class _Round:
    """一轮执行(AIPOS-F315)。
    串行 jobs=1(精确回退路径): 主线程逐个执行, 每文件前后快照 + 时间窗归因复核(F116 / F124 原判定不变)。
    并发 jobs>1: 线程池执行; 每个测试文件独立 HOME(临时根下 <序号>)与文件级孤儿进程守卫标记, 文件结束只回收带本文件标记的存活进程;
      文件输出段由执行线程整段缓冲返回, 主线程按计划顺序一次性写出(emit 加锁 → 段内永不交错, 段间顺序 = 串行输出顺序, 基线 grep 不变);
      真实治理根快照改为整轮前后各一次(沙箱生效 = 仅信息; 无沙箱 = 变动即红并提示 --jobs 1 定位单文件)。
    只在主线程读写的状态: snapshot(串行判定用)/ 三个计数; 工作线程只读 plan / env_base / isolation, 经 emit(加锁)写进度行。"""

    def __init__(self, repo_root: Path, plan: dict[str, Any], env_base: Mapping[str, str], home_root: Path, *, leak_mark: str,
                 run_id: str, isolation: Any, targets: dict[str, Any], out: Any, jobs: int, jobs_source: str) -> None:
        self.repo_root = repo_root
        self.plan = plan
        self.env_base = dict(env_base)
        self.home_root = home_root
        self.leak_mark = leak_mark
        self.run_id = run_id
        self.isolation = isolation
        self.targets = targets
        self.out = out
        self.jobs = jobs
        self.jobs_source = jobs_source
        self.parallel = jobs > 1
        self.stopping = False
        self._lock = threading.Lock()
        self.snapshot = governance_snapshot(targets)
        self.started = time.monotonic()
        self.guard_changes = 0
        self.guard_concurrent = 0
        self.leaks_total = 0

    def emit(self, text: str = "") -> None:
        with self._lock:
            print(text, file=self.out, flush=True)

    def stop(self) -> None:
        """被上游 SIGTERM(finalize 合并后回归超时整组终止): 带轮级标记的测试进程(独立会话, 上游 killpg 够不着)与本轮登记夹具一律清掉;
        并发 worker 见 stopping 不再起新文件。判定与文件结束后的孤儿收尸同一实现 reap_marked, 不另设进程组登记。"""
        self.stopping = True
        reap_marked(self.leak_mark)
        terminate_pids([pid for pid, _cmd in processes_with_env(f"{FIXTURE_TAG_ENV}={self.run_id}:", prefix=True)])

    def _per_file_guard(self, seq: int, path: str, cmd: list[str], env: Mapping[str, str], ok: bool,
                        notes: list[str]) -> tuple[bool, list[str]]:
        """串行模式每文件快照守卫(主线程): 文件执行前后各一次快照; 沙箱生效 = 变动只作信息; 无沙箱 = 时间窗归因复核(单独重跑本文件一次,
        AIPOS-F124 件④ attribute_rerun 判定)。返回 (通过?, 说明行)。"""
        file_mark = _file_mark(self.run_id, seq)
        after = governance_snapshot(self.targets)
        before_file = self.snapshot
        changed = snapshot_changes(self.snapshot, after)
        self.snapshot = after
        if changed and self.isolation.active:
            # AIPOS-F126 件③: 沙箱内测试写不进只读路径 → 期间变动只可能来自沙箱外的他方(门/顾问/别的项目), 只列不判红, 不重跑。
            self.guard_concurrent += len(changed)
            notes += [f"真实治理根守卫(信息): 沙箱({self.isolation.backend})生效, 本文件执行期间的变动来自沙箱外他方写入, 不判红: {c}"
                      for c in changed]
        elif changed:
            _rc_again, _out_again = _run(cmd, self.repo_root, env, self.isolation)
            leaked_again = reap_marked(file_mark)
            if leaked_again:
                ok = False
                self.leaks_total += len(leaked_again)
                notes += [f"孤儿进程守卫(复核重跑): 已 SIGKILL: pid {pid} {line}" for pid, line in leaked_again]
            again = governance_snapshot(self.targets)
            rerun_keys = changed_keys(self.snapshot, again)
            rerun_line = dict(zip(rerun_keys, snapshot_changes(self.snapshot, again)))
            mine, elsewhere = attribute_rerun(changed_keys(before_file, after), rerun_keys)
            self.snapshot = again
            if mine:
                ok = False
                self.guard_changes += len(mine)
                notes += [f"真实治理根守卫: 本文件执行期间真实治理根变动: {c}" for c in changed]
                notes += [f"真实治理根守卫: 单独重跑本文件复现变动(判为本文件所致): {rerun_line[k]}" for k in mine]
                self.guard_concurrent += len(elsewhere)
                notes += [f"真实治理根守卫: 单独重跑期间他处变动(落点与本文件首轮变动不重合) → 判为同时段他方写入, 不计本文件: "
                          f"{rerun_line[k]}" for k in elsewhere]
            elif elsewhere:
                self.guard_concurrent += len(changed) + len(elsewhere)
                notes += [f"真实治理根守卫: 本文件执行期间有变动, 单独重跑未在同一落点复现 → 判为同时段他方写入(门/顾问), 不计本文件: {c}"
                          for c in changed]
                notes += [f"真实治理根守卫: 单独重跑期间他处变动(落点与本文件首轮变动不重合) → 判为同时段他方写入, 不计本文件: "
                          f"{rerun_line[k]}" for k in elsewhere]
            else:
                self.guard_concurrent += len(changed)
                notes += [f"真实治理根守卫: 本文件执行期间有变动, 单独重跑未复现 → 判为同时段他方写入(门/顾问), 不计本文件: {c}"
                          for c in changed]
        return ok, notes

    def execute(self, seq: int, path: str) -> tuple[bool, list[str], int]:
        """执行计划里第 seq 个测试文件 → (通过?, 本文件输出段各行(段头起, 不含前导空行), 判红的孤儿进程数)。
        每文件独立 HOME(临时根下 <序号>)与文件级标记; 结束后只回收带本文件标记的存活进程(其他 worker 的子进程一概不碰)。
        串行模式顺带做每文件快照守卫(主线程)。"""
        from tools.aipos_cli import runall_home

        file_home = self.home_root / f"{seq:04d}"
        runall_home.prepare_home(file_home)
        file_mark = _file_mark(self.run_id, seq)
        # 外层(本执行器自己是被某个 run-all 跑出来的测试, 嵌套)的标记不往下传: 每个测试进程只带本轮 1 个 run 级标记 + 本文件 1 个文件级标记
        env = {k: v for k, v in self.env_base.items() if not k.startswith((LEAK_MARK_PREFIX, FILE_LEAK_MARK_PREFIX))}
        env.update({**runall_home.home_vars(str(file_home)), ISOLATED_HOME_ENV: str(file_home), self.leak_mark: "1", file_mark: "1"})
        lines = [f"── {path} {_RULE}"]
        runner = runner_for(path)
        if runner is None:
            lines += [f"无执行器(文件名不命中 {[p for p, _r in RUNNERS]}); 补执行器或在清单 exclude 并写理由", f"✗ {path} FAIL"]
            return False, lines, 0
        node_excludes = [t for t in self.plan["node_excluded"] if t.startswith(path + "::")]
        cmd = _command(path, runner, node_excludes)
        if runner == "pytest":
            cmd += ["--basetemp", runall_home.pytest_basetemp(file_home)]
        rc, output = _run(cmd, self.repo_root, env, self.isolation)
        if runner == "pytest" and rc == PYTEST_NO_TESTS_COLLECTED:
            lines.append("[runall_discovery] pytest 未收集到用例 → 脚本式夹具, 以 python3 直跑")
            runner, cmd = "script", [sys.executable, path]
            rc, output = _run(cmd, self.repo_root, env, self.isolation)
        lines.append(output.rstrip("\n"))
        ok, notes = judge(path, runner, rc, output, self.plan["known_failures"])
        if self.isolation.active and rc != 0:
            hits = [str(p) for p in self.isolation.protected if str(p) in output]
            denied = [err for err in WRITE_DENIED_ERRORS if err in output]
            if hits and denied:
                notes.append(f"隔离: 本文件失败输出含只读路径 {hits} 与写拒错误 {denied}(沙箱当场拦下写真实根, 归本文件)")
        leaked = reap_marked(file_mark)
        leaks = len(leaked)
        if leaked:
            ok = False
            notes += [f"孤儿进程守卫: 测试结束后仍存活(逃出进程组收尸), 已 SIGKILL: pid {pid} {line}" for pid, line in leaked]
        if not self.parallel:
            ok, notes = self._per_file_guard(seq, path, cmd, env, ok, notes)
        lines += [f"[runall_discovery] {note}" for note in notes]
        lines.append(f"✓ {path} PASS" if ok else f"✗ {path} FAIL")
        return ok, lines, leaks

    def _execute_announced(self, seq: int, path: str) -> tuple[bool, list[str], int]:
        """并发 worker 入口: 进度行(▶ 开始 / ✔ 完成)只在自己的段之外出现(主线程整段写出同样经 emit 加锁), 段内永不夹杂。"""
        if self.stopping:
            return False, [f"── {path} {_RULE}", "[runall_discovery] 执行器已被终止, 本文件未执行", f"✗ {path} FAIL"], 0
        self.emit(f"[runall_discovery] ▶ 开始 {path}")
        result = self.execute(seq, path)
        if not self.stopping:
            self.emit(f"[runall_discovery] ✔ 完成 {path}")
        return result

    def _take(self, ok: bool, lines: list[str], leaks: int) -> int:
        """主线程: 一个文件的结果整段写出(一次 print, 加锁)并累计。返回该文件对 overall 的贡献(0 / 1)。"""
        self.leaks_total += leaks
        self.emit()
        self.emit("\n".join(lines))
        return 0 if ok else 1

    def run_all(self, initial: int = 0) -> int:
        """按计划执行全部待跑文件。串行 = 主线程逐个; 并发 = 线程池, 结果按计划顺序消费(先完成的后出也不乱序)。
        中途被终止(SIGTERM / Ctrl-C / worker 异常): 取消未开始的文件, 再按轮级标记清掉在跑 worker 的测试子进程, 等 worker 收尾后再抛。"""
        overall = initial  # 声明行失效等进入执行前已判红的项(plan.problems)保留到最终退出码
        if not self.parallel:
            for seq, path in enumerate(self.plan["to_run"]):
                overall |= self._take(*self.execute(seq, path))  # |= 不短路: 每个文件都要消费 / 写出(or 会在首个红后跳过后面的文件)
            return overall
        pool = ThreadPoolExecutor(max_workers=self.jobs, thread_name_prefix="runall")
        try:
            futures = [pool.submit(self._execute_announced, seq, path) for seq, path in enumerate(self.plan["to_run"])]
            for future in futures:
                overall |= self._take(*future.result())
        except BaseException:
            self.stopping = True
            pool.shutdown(wait=False, cancel_futures=True)
            reap_marked(self.leak_mark)
            pool.shutdown(wait=True)
            raise
        pool.shutdown(wait=True)
        return overall

    def finish(self, overall: int) -> int:
        """收尾: 真实治理根守卫汇总(并发 = 整轮前后各一次全局快照, 此处拍后者) → 孤儿进程守卫汇总 → 用时 → 残留夹具报告(末尾)。"""
        self.emit()
        if self.parallel:
            after = governance_snapshot(self.targets)
            changed = snapshot_changes(self.snapshot, after)
            self.snapshot = after
            if self.isolation.active:
                # 沙箱内测试写不进只读路径 → 整轮期间的变动只可能来自沙箱外的他方(门/顾问/别的项目): 只列不判红(F126 件③ info-only 语义)。
                self.guard_concurrent += len(changed)
                for c in changed:
                    self.emit(f"[runall_discovery] 真实治理根守卫(信息): 沙箱({self.isolation.backend})生效, 整轮执行期间的变动来自沙箱外他方写入, 不判红: {c}")
                self.emit(f"[runall_discovery] 真实治理根守卫汇总(沙箱 {self.isolation.backend} 生效, 仅信息; 并发 jobs={self.jobs}, 整轮前后各一次快照): "
                         f"同时段他方写入 {self.guard_concurrent} 处(不判红); 测试直接写只读路径已在沙箱内当场失败并归各文件")
            else:
                if changed:
                    overall = 1
                    self.guard_changes = len(changed)
                    for c in changed:
                        self.emit(f"[runall_discovery] 真实治理根守卫: 整轮(并发 jobs={self.jobs}, 无沙箱)前后真实治理根变动: {c}")
                    self.emit(f"✗ 真实治理根守卫: 并发轮前后真实治理根变动 {len(changed)} 处(无沙箱, 并发下无法归因到单文件; 定位请用 --jobs 1) FAIL")
                self.emit(f"[runall_discovery] 真实治理根守卫汇总(无沙箱, 并发 jobs={self.jobs}, 整轮前后各一次快照): 整轮前后变动 {self.guard_changes} 处"
                          + ("(无变动)" if not self.guard_changes else " → 红: 并发下无法归因到单文件(--jobs 1 串行 = 每文件快照 + 单独重跑归因)"))
        else:
            if self.isolation.active:
                self.emit(f"[runall_discovery] 真实治理根守卫汇总(沙箱 {self.isolation.backend} 生效, 仅信息): 同时段他方写入 {self.guard_concurrent} 处(不判红); "
                          "测试直接写只读路径已在沙箱内当场失败并归各文件")
            else:
                self.emit(f"[runall_discovery] 真实治理根守卫汇总: 测试所致变动 {self.guard_changes} 处"
                          + ("" if self.guard_changes else "(无测试写入真实治理根)")
                          + f"; 同时段他方写入(重跑未复现, 不计) {self.guard_concurrent} 处")
        self.emit(f"[runall_discovery] 孤儿进程守卫汇总: 泄漏进程 {self.leaks_total} 个" + ("" if self.leaks_total else "(无带本轮标记的存活进程)"))
        self.emit(f"[runall_discovery] 用时 {time.monotonic() - self.started:.0f}s(并发度 jobs={self.jobs}, 来源 {self.jobs_source}; "
                  f"执行 {len(self.plan['to_run'])} 个文件)")
        for line in fixture_residual_report(self.run_id):  # AIPOS-F265 件②: 总结末尾报残留夹具进程(有 / 无)
            self.emit(line)
        return overall


def run(repo_root: Path, runall_rel: str, contract: dict[str, Any], *, out=None, guard_env: Mapping[str, str] | None = None,
        jobs: int | None = None, jobs_source: str | None = None) -> int:
    """guard_env: 真实治理根守卫解析 home 根所用环境(缺省 = 执行器自身 os.environ, 即测试子进程隔离之前的真实环境)。
    AIPOS-F126: 隔离声明取 contract["isolation"](workspace_config.project_test_contract / default_test_contract 的结果键;
    缺 = config.schema 缺省)。只读路径 = 守卫同一梯解析的 home 根 + 被守卫 git 仓根(runall_isolation.protected_paths)。
    AIPOS-F315: jobs = 文件级并发度。None = 1(串行: 程序化 / 嵌套调用一律串行, 不读环境变量——测试子进程的隔离环境本就剥掉 LYBRA_*,
    外层并发度不该漏进嵌套执行); 命令行入口 main 传 resolve_jobs 决议值(--jobs N > LYBRA_RUNALL_JOBS > CPU 自适应)。
    1 = 精确串行回退路径; >1 = 线程池并发(每文件独立 HOME + 文件级孤儿进程守卫标记, 输出按计划顺序整段写出, 见 _Round)。"""
    from tools.aipos_cli import runall_home, runall_isolation
    from tools.aipos_cli.workspace_config import default_test_contract

    out = out or sys.stdout
    given = jobs is not None
    jobs = parse_jobs(str(jobs), source="jobs") if given else 1
    if jobs_source is None:
        jobs_source = "参数 jobs" if given else "程序化调用缺省(串行)"
    parallel = jobs > 1
    plan = build_plan(repo_root, runall_rel, contract)

    def emit(text: str = "") -> None:
        print(text, file=out, flush=True)

    if not plan["discover"]:
        emit(f"✗ {runall_rel} 无 `discover` 声明行, 自动发现未启用 FAIL")
        return 1
    emit(f"[runall_discovery] 式样 {plan['globs']}(来源 {plan['globs_source']}); 发现 {len(plan['discovered'])} 个测试文件, "
         f"执行 {len(plan['to_run'])}, 声明排除 {len(plan['file_excluded'])} 个文件 + {len(plan['node_excluded'])} 个节点, "
         f"已知存量失败声明 {len(plan['known_failures'])} 条")
    for problem in plan["problems"]:
        emit(f"✗ 声明行失效: {problem}")
    for target, reason in sorted({**plan["file_excluded"], **plan["node_excluded"]}.items()):
        emit(f"⊘ 未执行(声明 exclude): {target} —— {reason}")
    targets = governance_guard_targets(os.environ if guard_env is None else guard_env)
    emit(f"[runall_discovery] 真实治理根守卫: home 根 {targets['home_root']}(来源 {targets['source']}); 监视 {len(targets['dirs'])} 个目录"
         f"(各项目 {'/'.join(GUARD_SUBDIRS)}/; git 仓 {len(targets['repos'])} 个, 非 git 目录 {len(targets['plain'])} 个), "
         f"关键日志 {len(targets['key_logs'])} 个(md5); 只读")
    leak_mark = LEAK_MARK_PREFIX + secrets.token_hex(8)
    run_id = secrets.token_hex(8)  # AIPOS-F265: 本轮运行号(夹具登记标签前缀)
    reclaimed = runall_home.reclaim_dead_homes(emit)
    if reclaimed:
        emit(f"[runall_discovery] 回收上一轮被强制终止留下的临时 HOME {len(reclaimed)} 个: {', '.join(reclaimed)}")
    home = runall_home.create_home(runall_home.RUNALL_HOME_PREFIX)
    protected = runall_isolation.protected_paths(targets)
    try:
        isolation = runall_isolation.resolve(
            contract.get("isolation") or default_test_contract()["isolation"], protected,
            runall_isolation.writable_holes(protected, [repo_root, _git_common_dir(repo_root), Path(tempfile.gettempdir()), Path(home)]),
        )
    except BaseException:
        runall_home.remove_home(home)
        raise
    emit(f"[runall_discovery] {isolation.header()}")
    if isolation.required_unavailable:
        isolation.close()
        runall_home.remove_home(home)
        emit(f"✗ 隔离声明 mode={isolation.declared.get('mode')} 不可用, 不跑测试(改声明 auto / none 或补齐该后端) FAIL")
        return 1
    if isolation.active:
        if parallel:
            emit(f"[runall_discovery] 真实治理根守卫: 沙箱({isolation.backend})生效 → 快照只作信息输出(并发 jobs={jobs}: 整轮前后各一次全局快照, "
                 "列同时段他方写入, 永不判红, 不重跑归因); 测试直接写只读路径在沙箱内当场失败, 归本文件")
        else:
            emit(f"[runall_discovery] 真实治理根守卫: 沙箱({isolation.backend})生效 → 快照只作信息输出(列同时段他方写入, 永不判红, 不重跑归因); "
                 "测试直接写只读路径在沙箱内当场失败, 归本文件")
    elif parallel:
        emit(f"[runall_discovery] 真实治理根守卫: 无沙箱 + 并发 jobs={jobs} → 整轮前后各拍一次全局快照, 有变动即红(并发下无法归因到单文件; "
             "定位单文件用 --jobs 1 = 每文件快照 + 单独重跑归因)")
    emit(f"[runall_discovery] 并发度: jobs={jobs}(来源 {jobs_source}); "
         + ("文件级并发执行: 每文件独立 HOME 与孤儿进程守卫标记, 输出按计划顺序整段写出" if parallel else "串行执行(精确回退路径)"))
    env_base = _child_env(home, leak_mark)
    env_base[FIXTURE_RUN_ENV] = run_id  # AIPOS-F265: 夹具助手据此打本轮登记标签
    round_ = _Round(repo_root, plan, env_base, Path(home), leak_mark=leak_mark, run_id=run_id, isolation=isolation,
                    targets=targets, out=out, jobs=jobs, jobs_source=jobs_source)

    def _on_sigterm(signum: int, _frame: Any) -> None:
        # AIPOS-F118: 被上游终止(finalize 合并后回归超时先 SIGTERM 整组)时, 在跑的测试子进程在独立会话里、上游 killpg 够不着——
        # 清理与文件结束后的孤儿收尸同一实现(reap_marked: 带本轮标记的存活进程一律 SIGKILL), 不另设进程组登记。
        round_.stop()
        raise SystemExit(128 + signum)

    previous_handler = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        return round_.finish(round_.run_all(initial=1 if plan["problems"] else 0))
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        isolation.close()
        error = runall_home.remove_home(home)
        if error:  # 清理失败出声, 不吞
            print(f"[runall_discovery] 警告: 临时 HOME 未能清理: {error}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIPOS-F109: run-all 自动发现执行器(AIPOS-F315: --jobs 文件级并发)")
    parser.add_argument("--runall", required=True, help="测试清单文件(相对产品仓根; = 项目 test_contract.runall_path)")
    parser.add_argument("--repo-root", default=".", help="产品仓根(缺省 cwd)")
    parser.add_argument("--governance-root", help="治理根: 给了按项目 project.json test_contract 取式样, 否则取 config.schema 缺省")
    parser.add_argument("--list", action="store_true", help="只打印执行计划(发现集/排除/已知失败), 不执行")
    parser.add_argument("--isolation", help="AIPOS-F126: 本次指定隔离 mode(值域 = config.schema test_contract.isolation.mode), 覆盖声明")
    parser.add_argument("--jobs", help="AIPOS-F315: 文件级并发度(1..6 的整数; 1 = 串行回退路径)。缺省读环境变量 LYBRA_RUNALL_JOBS, "
                        "再缺省按 CPU 数自适应 min(6, max(1, cpu_count // 2)); 非法值 = 不跑测试, 退出码 1")
    args = parser.parse_args(argv)
    try:
        jobs, jobs_source = resolve_jobs(args.jobs)
    except ValueError as exc:  # fail-closed: 并发度非法 = 一个测试都不跑, 不猜不退化为缺省
        print(f"✗ {exc} FAIL", flush=True)
        return 1
    from tools.aipos_cli.workspace_config import apply_isolation_override, default_test_contract, project_test_contract

    repo_root = Path(args.repo_root).resolve()
    contract = project_test_contract(args.governance_root, repo_root) if args.governance_root else default_test_contract()
    if args.isolation is not None:
        contract = {**contract, "isolation": apply_isolation_override(contract["isolation"], {"mode": args.isolation}, "命令行")}
    if args.list:
        plan = build_plan(repo_root, args.runall, contract)
        for path in plan["to_run"]:
            print(f"run\t{runner_for(path) or '-'}\t{path}")
        for target, reason in sorted({**plan["file_excluded"], **plan["node_excluded"]}.items()):
            print(f"exclude\t{target}\t{reason}")
        for target in sorted(plan["known_failures"]):
            print(f"known-failure\t{target}")
        for problem in plan["problems"]:
            print(f"problem\t{problem}")
        return 1 if plan["problems"] or not plan["discover"] else 0
    return run(repo_root, args.runall, contract, jobs=jobs, jobs_source=jobs_source)


if __name__ == "__main__":
    sys.exit(main())
